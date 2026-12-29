"""Lifecycle, baseline gate, pipeline, watchdog and orchestration tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from behavior.kinematics import KinematicsRecorder
from core import AgentConfig, AgentKernel, send_ipc_request
from core.pipeline import KeyframePipeline, KinematicsWorker
from core.watchdog import evaluate_state, force_recover
from ocr import KeyframeExtractor, run_ocr
from rag import RAGIndex
from security import collect_fingerprint, load_baseline, make_password_config, save_baseline, verify_baseline_file


def _write_baseline_with_changes(path: Path, changes: int) -> None:
    fp = collect_fingerprint()
    save_baseline(path, fp)
    data = load_baseline(path)
    keys = sorted(fp.component_hashes)
    for i in range(changes):
        data["componentHashes"][keys[i]] = f"{i}" * 64
    path.write_text(json.dumps(data), encoding="utf-8")


class TestBaselineGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cfg(self, **overrides) -> AgentConfig:
        base = dict(
            socket_path=str(self.tmp / "vinput.sock"),
            token_dir=str(self.tmp / "tokens"),
            baseline_path=str(self.tmp / "baseline.json"),
            dry_run=True,
            watchdog_enabled=False,
        )
        base.update(overrides)
        return AgentConfig(**base)

    def test_verify_baseline_file_states(self) -> None:
        missing = verify_baseline_file(self.tmp / "nope.json")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["status"], "baseline_missing")

        corrupt = self.tmp / "corrupt.json"
        corrupt.write_text("not-json", encoding="utf-8")
        bad = verify_baseline_file(corrupt)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["status"], "baseline_invalid")

        one = self.tmp / "one.json"
        _write_baseline_with_changes(one, 1)
        self.assertTrue(verify_baseline_file(one)["ok"])

        two = self.tmp / "two.json"
        _write_baseline_with_changes(two, 2)
        rejected = verify_baseline_file(two)
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["changed_count"], 2)

    def test_startup_refuses_without_or_with_changed_baseline(self) -> None:
        # Missing baseline → refused at step 1, logged.
        k = AgentKernel(self._cfg())
        res = k.start()
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "startup_refused")
        self.assertEqual(res["failed_step"], 1)
        self.assertEqual(k.state, "refused")
        log_path = Path(f"{self.tmp / 'vinput.sock'}.log")
        self.assertTrue(log_path.is_file())
        self.assertIn("startup_refused", log_path.read_text(encoding="utf-8"))

        # Two changed components → refused.
        _write_baseline_with_changes(self.tmp / "baseline.json", 2)
        k2 = AgentKernel(self._cfg())
        res2 = k2.start()
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["status"], "startup_refused")
        self.assertEqual(res2["steps"][0]["status"], "rejected")
        self.assertEqual(k2.state, "refused")

    def test_startup_allows_one_component_change_in_dry_run(self) -> None:
        _write_baseline_with_changes(self.tmp / "baseline.json", 1)
        k = AgentKernel(self._cfg())
        res = k.start()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "started_dry_run")
        self.assertTrue(res["dry_run"])
        self.assertEqual(k.state, "running")
        self.assertTrue(k.fingerprint_ok)
        statuses = {s["step"]: s["status"] for s in res["steps"]}
        self.assertEqual(statuses[1], "ok")
        self.assertEqual(statuses[2], "loaded")
        self.assertEqual(statuses[3], "dry_run")
        self.assertEqual(statuses[4], "dry_run")
        self.assertEqual(statuses[5], "dry_run")
        self.assertEqual(statuses[6], "dry_run")
        self.assertEqual(statuses[7], "dry_run")
        self.assertEqual(statuses[8], "dry_run")
        self.assertEqual(statuses[9], "pending_caller")
        # No fake hardware state after dry-run startup.
        self.assertFalse(k.virtual_display_ready)
        self.assertFalse(k.intercept_active)
        self.assertIsNone(k.virtual_display_id)
        sec = k.dispatch("security.status", {}, role="gui")
        self.assertEqual(sec["state"], "running")
        self.assertTrue(sec["fingerprint_ok"])
        self.assertFalse(sec["intercept_active"])

        stop = k.stop()
        self.assertTrue(stop["ok"])
        self.assertEqual(k.state, "stopped")
        self.assertIn("shutdown_ok", Path(f"{self.tmp / 'vinput.sock'}.log").read_text(encoding="utf-8"))

    def test_dry_run_never_fabricates_results(self) -> None:
        _write_baseline_with_changes(self.tmp / "baseline.json", 0)
        k = AgentKernel(self._cfg())
        out_file = self.tmp / "shot.png"
        shot = k.dispatch("screen.screenshot", {"out": str(out_file)}, role="gui")
        self.assertFalse(shot["ok"])
        self.assertEqual(shot["status"], "dry_run")
        self.assertIsNone(shot["png_base64"])
        self.assertEqual(shot["bytes"], 0)
        self.assertFalse(out_file.exists())

        kd = k.dispatch("display.create", {"width": 1280, "height": 720}, role="gui")
        self.assertFalse(kd["ok"])
        self.assertEqual(kd["status"], "dry_run")
        self.assertIsNone(kd["display_id"])
        self.assertFalse(k.virtual_display_ready)

        km = k.dispatch("mouse.move", {"x": 10, "y": 20}, role="gui")
        self.assertFalse(km["ok"])
        self.assertEqual(km["status"], "dry_run")
        self.assertEqual(k.cursor, (0, 0))

        kc = k.dispatch("key.combo", {"keys": ["Ctrl", "C"]}, role="gui")
        self.assertFalse(kc["ok"])
        self.assertEqual(kc["status"], "dry_run")

        kt = k.dispatch("key.type_text", {"text": "你好world"}, role="gui")
        self.assertFalse(kt["ok"])
        self.assertEqual(kt["injected_len"], 0)
        self.assertEqual(kt["planned_len"], 7)

        ki = k.dispatch("ime.switch", {"target": "wubi"}, role="gui")
        self.assertFalse(ki["ok"])
        self.assertEqual(ki["status"], "dry_run")
        self.assertEqual(k.current_ime, "english")


    def test_rate_limit_and_dry_run_password_change(self) -> None:
        _write_baseline_with_changes(self.tmp / "baseline.json", 0)
        cfg = self._cfg(rate_limit_qps=2)
        k = AgentKernel(cfg)
        # GUI role is never rate limited.
        for _ in range(5):
            self.assertTrue(k.dispatch("system.status", {}, role="gui")["ok"])
        # Script role: 2 requests per second allowed, third is rate_limited.
        self.assertTrue(k.dispatch("mouse.position", {}, role="script").get("x") == 0)
        self.assertTrue(k.dispatch("mouse.position", {}, role="script").get("x") == 0)
        limited = k.dispatch("mouse.position", {}, role="script")
        self.assertFalse(limited["ok"])
        self.assertEqual(limited["status"], "rate_limited")

        # Dry-run password change verifies the old PIN but never writes auth.json.
        auth = self.tmp / "auth.json"
        self.assertFalse(auth.exists())
        res = k.dispatch(
            "security.change_password", {"old_password": "0000", "new_password": "1234"}, role="gui"
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "dry_run")
        self.assertFalse(auth.exists())
        wrong = k.dispatch(
            "security.change_password", {"old_password": "9999", "new_password": "1234"}, role="gui"
        )
        self.assertEqual(wrong["status"], "wrong_password")


class TestBridgeHelpers(unittest.TestCase):
    def test_parse_hotkey_spec(self) -> None:
        from platform_iface.bridge import parse_hotkey_spec

        hk = parse_hotkey_spec("Shift+Delete")
        self.assertEqual(hk["key"], "delete")
        self.assertEqual(hk["key_code"], 51)
        self.assertTrue(hk["shift"])
        self.assertEqual(hk["normalized"], "shift+delete")

        hk2 = parse_hotkey_spec("Ctrl+Alt+Shift+Q")
        self.assertEqual(hk2["modifiers"], ["ctrl", "alt", "shift"])
        self.assertEqual(hk2["key_code"], 12)
        self.assertEqual(hk2["normalized"], "ctrl+alt+shift+q")

        hk3 = parse_hotkey_spec("option+f1")
        self.assertEqual(hk3["modifiers"], ["alt"])
        self.assertEqual(hk3["key_code"], 122)
        self.assertFalse(hk3["shift"])

        for bad in ("", "Shift+NotAKey", "Hyper+A", "Ctrl+"):
            with self.assertRaises(ValueError):
                parse_hotkey_spec(bad)

    def test_non_darwin_bridge_reports_unsupported(self) -> None:
        from platform_iface.bridge import PlatformBridge

        b = PlatformBridge(platform_name="linux")
        caps = b.probe_capabilities()
        self.assertEqual(caps["display"]["status"], "unsupported")
        self.assertEqual(caps["input"]["status"], "unsupported")
        self.assertEqual(caps["ime"]["status"], "unsupported")
        self.assertEqual(b.display_create()["status"], "unsupported")
        self.assertEqual(b.display_set_primary(1)["status"], "unsupported")
        self.assertEqual(b.capture_frame_png()["status"], "unsupported")
        self.assertEqual(b.intercept_start("both")["status"], "unsupported")
        self.assertEqual(b.ime_status()["status"], "unsupported")
        self.assertEqual(b.inject_move_path([(0, 0, 0.0)])["status"], "unsupported")
        self.assertEqual(b.inject_type_ascii("abc")["status"], "unsupported")
        self.assertEqual(b.prepare_auth_file("/tmp/x.json", "0000")["status"], "unsupported")
        self.assertEqual(b.hotkey_start("/tmp/x.json", "Shift+Delete")["status"], "unsupported")
        # Nothing to stop on a platform without helpers: honest no-op.
        self.assertEqual(b.intercept_stop()["status"], "not_running")
        self.assertEqual(b.hotkey_stop()["status"], "not_running")
        self.assertIsNone(b.intercept_pid())
        self.assertIsNone(b.hotkey_pid())
        self.assertIsNone(b.display_daemon_pid())
        b.shutdown()


class TestGuiAndPackaging(unittest.TestCase):
    def test_gui_panel_contains_required_areas(self) -> None:
        from entrypoints.gui.panel import PANEL_HTML

        for marker in (
            "顶部状态栏",
            "录制区",
            "开始录制",
            "停止录制",
            "speed-curve",
            "AI 控制区",
            "紧急停止",
            "安全区",
            "机器码指纹",
            "强制退出热键",
            "修改密码",
            "摄像头校验",
            "设置区",
            "白名单域名",
            "限流",
            "OCR 语言包",
            "微模型开关",
            "security.exit_request",
            "security.change_password",
            "config.update",
            "recording.start",
        ):
            self.assertIn(marker, PANEL_HTML, f"GUI panel missing: {marker}")

    def test_packaging_manifests_and_build_scripts_present(self) -> None:
        expected = [
            "pyproject.toml",
            "sdk/node/package.json",
            "scripts/build.sh",
            "scripts/build_windows.ps1",
        ]
        for rel in expected:
            self.assertTrue((REPO_ROOT / rel).is_file(), f"missing packaging file: {rel}")
        self.assertFalse((REPO_ROOT / "installer").exists(), "legacy installer directory should be removed")

        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('name = "vinput-agent"', pyproject)
        self.assertIn("wubi_map.json", pyproject)
        self.assertIn("ocr_win.ps1", pyproject)
        self.assertIn("entrypoints.cli.main:main", pyproject)

        node_pkg = json.loads((REPO_ROOT / "sdk/node/package.json").read_text(encoding="utf-8"))
        self.assertEqual(node_pkg["name"], "vinput-agent")
        self.assertEqual(node_pkg["main"], "index.js")
        self.assertEqual(node_pkg["version"], "0.2.0")

        build_sh = (REPO_ROOT / "scripts/build.sh").read_text(encoding="utf-8")
        self.assertIn("build_windows.ps1", build_sh)
        self.assertNotIn("Native Windows adapters are not included", build_sh)


class TestPipelineAndWorkers(unittest.TestCase):
    def test_keyframe_pipeline_real_ocr_and_rag(self) -> None:
        sample_img = REPO_ROOT / "tests" / "fixtures" / "login_sample.png"
        if not sample_img.is_file():
            self.skipTest("OCR fixture image missing")
        probe = run_ocr(sample_img)
        if not probe.ok and probe.status in ("unsupported", "blocked"):
            self.skipTest(f"OCR runtime unavailable: {probe.error}")
        self.assertTrue(probe.ok, f"OCR failed: {probe.error}")
        raw = sample_img.read_bytes()
        calls = {"n": 0}

        def capture_fn():
            calls["n"] += 1
            return {"ok": True, "png_bytes": raw, "thumb_bytes": b"\x10" * 64}

        kf = KeyframeExtractor(frame_diff_threshold=0.05, max_interval_ms=5000)
        rag = RAGIndex(ocr_confidence_threshold=0.6)
        pipe = KeyframePipeline(capture_fn, kf, rag, sample_rate_hz=2, max_interval_ms=5000)
        first = pipe.sample_once()
        self.assertTrue(first["ok"], first)
        self.assertTrue(first["is_keyframe"])
        self.assertIsNotNone(first["frame_id"])
        second = pipe.sample_once()
        self.assertTrue(second["ok"])
        self.assertFalse(second["is_keyframe"])
        self.assertEqual(second["status"], "skip")
        hits = rag.search("登录")
        self.assertGreaterEqual(len(hits), 1)
        self.assertIn("登录", hits[0]["record"]["ocr_text"])
        st = pipe.status_dict()
        self.assertEqual(st["samples"], 2)
        self.assertEqual(st["ocr_runs"], 1)
        self.assertEqual(st["keyframes"], 1)

    def test_keyframe_pipeline_capture_failure_is_honest(self) -> None:
        def capture_fn():
            return {"ok": False, "status": "permission_required", "error": "Screen Recording TCC missing"}

        pipe = KeyframePipeline(capture_fn, KeyframeExtractor(), RAGIndex(), sample_rate_hz=2)
        res = pipe.sample_once()
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "permission_required")
        st = pipe.status_dict()
        self.assertEqual(st["capture_failures"], 1)
        self.assertEqual(st["keyframes"], 0)
        self.assertIn("permission_required", st["last_error"])

    def test_kinematics_worker_consumes_intercept_events(self) -> None:
        rec = KinematicsRecorder(buffer_size=30)
        worker = KinematicsWorker(rec)
        worker.start()
        try:
            worker.submit({"kind": "heartbeat", "ts": 900.0})
            worker.submit({"kind": "mouse_move", "ts": 1000.0, "x": 10.0, "y": 20.0})
            worker.submit({"kind": "mouse_click", "ts": 1100.0, "x": 10.0, "y": 20.0, "down": True})
            worker.submit({"kind": "key_down", "ts": 1200.0, "code": 0})
            worker.submit({"kind": "key_up", "ts": 1300.0, "code": 0})
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and worker.consumed < 4:
                time.sleep(0.02)
            st = worker.status_dict()
            self.assertEqual(st["consumed"], 4)
            self.assertEqual(st["dropped"], 0)
            self.assertEqual(len(rec.event_buffer), 4)
        finally:
            worker.stop()


class TestWatchdog(unittest.TestCase):
    def test_evaluate_state_decisions(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            now = time.time()
            state = {
                "daemon_pid": os.getpid(),
                "intercept_active": True,
                "hook_pid": proc.pid,
                "hotkey_pid": None,
                "display_pid": None,
                "hook_heartbeat": now - 20,
                "hotkey_heartbeat": 0,
                "updated_at": now - 20,
            }
            d = evaluate_state(state, now=now, timeout=8.0)
            self.assertTrue(d["force"])
            self.assertEqual(d["reason"], "hook_and_hotkey_unresponsive")

            fresh = dict(state, hook_heartbeat=now - 1)
            self.assertFalse(evaluate_state(fresh, now=now, timeout=8.0)["force"])

            both = dict(state, hotkey_pid=proc.pid, hotkey_heartbeat=now - 1)
            self.assertFalse(evaluate_state(both, now=now, timeout=8.0)["force"])

            dead_daemon = dict(state, daemon_pid=99999999)
            dd = evaluate_state(dead_daemon, now=now, timeout=8.0)
            self.assertTrue(dd["force"])
            self.assertEqual(dd["reason"], "daemon_dead")

            inactive = dict(state, intercept_active=False)
            self.assertFalse(evaluate_state(inactive, now=now, timeout=8.0)["force"])
        finally:
            proc.kill()
            proc.wait()

    def test_force_recover_kills_stuck_processes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            hook = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            hotkey = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=(sys.platform != "win32"),
            )
            display = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            state_path = tmp / "state.json"
            log_path = tmp / "watchdog.log"
            now = time.time()
            state = {
                "daemon_pid": os.getpid(),
                "intercept_active": True,
                "hook_pid": hook.pid,
                "hotkey_pid": hotkey.pid,
                "display_pid": display.pid,
                "hook_heartbeat": now - 30,
                "hotkey_heartbeat": now - 30,
                "updated_at": now - 30,
            }
            state_path.write_text(json.dumps(state), encoding="utf-8")
            decision = evaluate_state(state, now=now, timeout=8.0)
            self.assertTrue(decision["force"])
            try:
                event = force_recover(state_path, log_path, decision, state=state)
                self.assertEqual(event["kind"], "watchdog_forced")
                hook.wait(timeout=3)
                hotkey.wait(timeout=3)
                display.wait(timeout=3)
                self.assertIsNotNone(hook.poll())
                self.assertIsNotNone(hotkey.poll())
                self.assertIsNotNone(display.poll())
                self.assertTrue((tmp / "state.json.forced").is_file())
                updated = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertFalse(updated["intercept_active"])
                self.assertIsNone(updated["hook_pid"])
                self.assertIn("watchdog_forced", log_path.read_text(encoding="utf-8"))
            finally:
                for p in (hook, hotkey, display):
                    if p.poll() is None:
                        p.kill()
                        p.wait()

    def test_watchdog_process_recovers_within_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            hook = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            state_path = tmp / "state.json"
            log_path = tmp / "watchdog.log"
            now = time.time()
            state = {
                "daemon_pid": os.getpid(),
                "intercept_active": True,
                "hook_pid": hook.pid,
                "hotkey_pid": None,
                "display_pid": None,
                "hook_heartbeat": now - 30,
                "hotkey_heartbeat": 0,
                "updated_at": now - 30,
            }
            state_path.write_text(json.dumps(state), encoding="utf-8")
            wd = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "core.watchdog",
                    "--state",
                    str(state_path),
                    "--log",
                    str(log_path),
                    "--interval",
                    "0.2",
                    "--timeout",
                    "0.5",
                ],
                cwd=str(REPO_ROOT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline:
                    if hook.poll() is not None and (tmp / "state.json.forced").is_file():
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(hook.poll(), "watchdog did not kill the stuck hook within deadline")
                self.assertTrue((tmp / "state.json.forced").is_file())
                self.assertIn("watchdog_forced", log_path.read_text(encoding="utf-8"))
            finally:
                if wd.poll() is None:
                    wd.terminate()
                    try:
                        wd.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        wd.kill()
                        wd.wait()
                if hook.poll() is None:
                    hook.kill()
                    hook.wait()


class FakeBridge:
    """Unit-test double recording orchestration calls; it does not touch real hardware."""

    WUBI = "com.apple.inputmethod.SCIM.WBX"
    EN = "com.apple.inputmethod.SCIM.ITABC"

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.ime_current = self.EN
        self.intercept_active = False
        self.hotkey_active = False
        self.on_event = None
        self.on_exit = None
        self.on_hotkey_line = None
        self.intercept_stop_count = 0
        self.display_restore_count = 0
        self.shutdown_count = 0

    def probe_capabilities(self):
        return {
            "platform": "darwin",
            "display": {"ok": True, "status": "available"},
            "input": {"ok": True, "status": "available", "secure_input_enabled": False},
            "ime": {"ok": True, "status": "available"},
        }

    def display_create(self, width=1920, height=1080, refresh=60, name="VirtualScreen"):
        self.calls.append(("display_create", width, height))
        return {
            "ok": True,
            "status": "ok",
            "display_id": 77,
            "width": width,
            "height": height,
            "is_primary": False,
            "mode": "mirror",
            "is_virtual": True,
        }

    def display_set_primary(self, display_id=None):
        self.calls.append(("display_set_primary", display_id))
        return {"ok": False, "status": "forbidden", "display_id": display_id, "is_primary": False}

    def display_restore_primary(self):
        self.calls.append(("display_restore_primary",))
        self.display_restore_count += 1
        return {"ok": True, "status": "ok", "is_primary": False, "baseline_restored": True}

    def display_status(self):
        return {
            "ok": True,
            "status": "ok",
            "virtual_display_active": True,
            "virtual_display_id": 77,
            "is_primary": False,
            "is_virtual": True,
            "mode": "mirror",
            "resolution": "1920x1080",
            "active_displays": [],
        }

    def display_release(self):
        self.calls.append(("display_release",))
        return {
            "ok": True,
            "status": "ok",
            "released": True,
            "baseline_restored": True,
            "vdd_removed": True,
        }

    def display_daemon_pid(self):
        return 99999

    def create_video_capture(self):
        return None

    def foreground_window_info(self):
        return {
            "ok": True,
            "title": "Fake Window",
            "process": "fake.exe",
            "pid": 1,
            "hwnd": 1,
            "process_path": "C:\\fake.exe",
        }

    def capture_frame_png(self, use_virtual=False, out_path=None, with_thumb=False, timeout=30.0):
        return {"ok": False, "status": "permission_required", "error": "test double: capture unavailable"}

    def intercept_start(self, mode, on_event=None, on_exit=None, hotkey_code=51, hotkey_shift=True, hotkey_spec=None):
        self.calls.append(("intercept_start", mode, hotkey_code, hotkey_shift))
        self.intercept_active = True
        self.on_event = on_event
        self.on_exit = on_exit
        return {"ok": True, "status": "ok", "pid": 4242, "mode": mode}

    def intercept_stop(self):
        was = self.intercept_active
        self.intercept_active = False
        self.intercept_stop_count += 1
        self.calls.append(("intercept_stop",))
        return {"ok": True, "status": "ok", "was_active": was}

    def intercept_alive(self):
        return self.intercept_active

    def intercept_pid(self):
        return 4242 if self.intercept_active else None

    def prepare_auth_file(self, auth_file, pin, *, hotkey=None, overwrite=False):
        path = Path(auth_file)
        if path.is_file() and not overwrite:
            return {"ok": True, "status": "ok", "created": False, "auth_file": str(path)}
        make_password_config(
            pin,
            iterations=1000,
            fail_limit=5,
            lock_seconds=60.0,
            hotkey=(hotkey or "shift+delete").lower(),
        ).save(path)
        return {"ok": True, "status": "ok", "created": True, "auth_file": str(path)}

    def hotkey_start(self, auth_file, hotkey, on_line=None, dialog_timeout=15.0):
        self.calls.append(("hotkey_start", hotkey))
        self.hotkey_active = True
        self.on_hotkey_line = on_line
        return {"ok": True, "status": "ok", "pid": 4343, "registered": True}

    def hotkey_stop(self):
        was = self.hotkey_active
        self.hotkey_active = False
        self.calls.append(("hotkey_stop",))
        return {"ok": True, "status": "ok", "was_active": was}

    def hotkey_alive(self):
        return self.hotkey_active

    def hotkey_pid(self):
        return 4343 if self.hotkey_active else None

    def ime_status(self):
        return {"ok": True, "status": "available", "current_source_id": self.ime_current, "wubi_source_id": self.WUBI}

    def switch_ime_wubi(self):
        prev = self.ime_current
        self.ime_current = self.WUBI
        self.calls.append(("switch_ime_wubi",))
        return {"ok": True, "status": "ok", "previous_source_id": prev, "current_source_id": self.WUBI}

    def restore_ime(self, source_id):
        self.ime_current = source_id
        self.calls.append(("restore_ime", source_id))
        return {"ok": True, "status": "ok", "current_source_id": source_id}

    def inject_move_path(self, points, drag=False, target_pid=None, timeout=None):
        self.calls.append(("move_path", len(points), drag))
        return {"ok": True, "status": "ok"}

    def inject_click(self, x, y, target_pid=None, button="left", restore_cursor=False):
        self.calls.append(("click", x, y, button))
        return {"ok": True, "status": "ok"}

    def inject_key_code(self, code, down=None, target_pid=None):
        self.calls.append(("key_code", code, down))
        return {"ok": True, "status": "ok"}

    def inject_type_ascii(self, text, delay_ms=None, target_pid=None):
        self.calls.append(("type_ascii", text))
        return {"ok": True, "status": "ok", "length": len(text)}

    def inject_type_unicode(self, text, target_pid=None):
        self.calls.append(("type_unicode", text))
        return {"ok": True, "status": "ok"}

    def inject_combo(self, keys, target_pid=None):
        self.calls.append(("combo", tuple(keys)))
        return {"ok": True, "status": "ok", "key_code": 8}

    def shutdown(self):
        self.shutdown_count += 1
        self.intercept_active = False
        self.hotkey_active = False


class FakeVideoCapture:
    def __init__(self) -> None:
        self.running = False
        self.frames = 0

    def backend_name(self):
        return "fake-video"

    def available(self):
        return {"ok": True, "status": "available", "backend": "fake-video"}

    def start(self, fps=15):
        self.running = True
        return True, None

    def grab(self):
        if not self.running:
            return {"ok": False, "status": "not_started", "error": "test capture not started"}
        from PIL import Image

        self.frames += 1
        color = (255, 255, 255) if self.frames % 2 else (0, 0, 0)
        return {
            "ok": True,
            "status": "ok",
            "image": Image.new("RGB", (64, 36), color),
            "ts_ms": int(time.time() * 1000),
            "width": 64,
            "height": 36,
        }

    def stop(self):
        self.running = False
        return {"ok": True, "status": "stopped"}


class FakeCloneBridge(FakeBridge):
    """FakeBridge variant where Windows clone mode detected an existing VDD."""

    def __init__(self) -> None:
        super().__init__()
        self.video_capture = FakeVideoCapture()

    def display_create(self, width=1920, height=1080, refresh=60, name="VirtualScreen"):
        self.calls.append(("display_create", width, height))
        return {
            "ok": True,
            "status": "ok",
            "display_id": 77,
            "width": width,
            "height": height,
            "is_primary": False,
            "mode": "mirror",
            "is_virtual": True,
            "clone_mode": True,
            "note": "detected existing VDD clone/full-mirror output",
        }

    def display_status(self):
        result = super().display_status()
        result.update({"clone_mode": True, "ready": True, "status": "ok"})
        return result

    def create_video_capture(self):
        return self.video_capture


class TestLiveOrchestrationWithFakeBridge(unittest.TestCase):
    """Validates live-path kernel orchestration using a recording test double (no real hardware)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.baseline = self.tmp / "baseline.json"
        _write_baseline_with_changes(self.baseline, 0)
        self.cfg = AgentConfig(
            socket_path=str(self.tmp / "vinput.sock"),
            token_dir=str(self.tmp / "tokens"),
            baseline_path=str(self.baseline),
            dry_run=False,
            watchdog_enabled=False,
            sample_rate_hz=2,
            exit_hotkey="Shift+Delete",
        )
        self.bridge = FakeBridge()
        self.kernel = AgentKernel(self.cfg, bridge=self.bridge)

    def tearDown(self) -> None:
        try:
            self.kernel.stop()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_live_startup_sequence_and_wubi_typing(self) -> None:
        res = self.kernel.start(pin="0000")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "started")
        self.assertEqual(self.kernel.state, "running")
        statuses = {s["step"]: s["status"] for s in res["steps"]}
        self.assertEqual(statuses[1], "ok")
        self.assertEqual(statuses[3], "unsupported")
        self.assertEqual(statuses[4], "ok")
        self.assertEqual(statuses[5], "started")
        self.assertEqual(statuses[6], "started")
        self.assertEqual(statuses[7], "ok")
        self.assertEqual(statuses[8], "ok")
        self.assertFalse(any(call[0] == "display_create" for call in self.bridge.calls))
        self.assertTrue(self.kernel.virtual_display_ready)
        self.assertFalse(self.kernel.virtual_is_primary)
        self.assertTrue(self.kernel.display_is_virtual)
        self.assertEqual(self.kernel.display_mode, "mirror")
        self.assertNotIn(
            ("display_set_primary", 77),
            self.bridge.calls,
        )
        self.assertTrue(self.kernel.intercept_active)
        self.assertTrue(self.kernel.hotkey_registered)
        self.assertTrue((self.tmp / "auth.json").is_file())
        self.assertTrue((self.tmp / "baseline.json").is_file())
        self.assertIn(("intercept_start", "both", 51, True), self.bridge.calls)

        # Intercept events reach the kernel and kinematics worker.
        assert self.bridge.on_event is not None
        self.bridge.on_event({"kind": "heartbeat", "ts": int(time.time() * 1000)})
        self.bridge.on_event({"kind": "mouse_move", "ts": 1000.0, "x": 11.0, "y": 22.0})
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and self.kernel.kinematics_worker.consumed < 1:
            time.sleep(0.02)
        ist = self.kernel.dispatch("input.status", {}, role="gui")
        self.assertEqual(ist["events_observed"], 1)
        self.assertEqual(ist["recent_events"][-1]["kind"], "mouse_move")
        self.assertGreaterEqual(self.kernel.kinematics_worker.consumed, 1)

        # Wubi path: Chinese via Wubi key codes, English via ASCII keys, IME restored.
        self.bridge.calls.clear()
        typed = self.kernel.dispatch("key.type_text", {"text": "你好world", "ime": "auto"}, role="gui")
        self.assertTrue(typed["ok"], typed)
        self.assertEqual(typed["injected_len"], 7)
        self.assertTrue(typed["ime_restored"])
        self.assertEqual(self.bridge.ime_current, FakeBridge.EN)
        calls = list(self.bridge.calls)
        self.assertEqual(calls[0], ("switch_ime_wubi",))
        ascii_texts = [c[1] for c in calls if c[0] == "type_ascii"]
        self.assertEqual(ascii_texts[0], "wqiy ")
        self.assertEqual(ascii_texts[1], "vbg ")
        self.assertEqual(ascii_texts[2], "world")
        self.assertIn(("restore_ime", FakeBridge.EN), calls)
        # No Unicode fallback used for mapped Chinese characters.
        self.assertNotIn("type_unicode", [c[0] for c in calls])

        # Mouse drag/click/combo route through real bridge calls.
        self.bridge.calls.clear()
        drag = self.kernel.dispatch("mouse.drag", {"from_x": 10, "from_y": 10, "to_x": 100, "to_y": 80}, role="gui")
        self.assertTrue(drag["ok"])
        self.assertIn(("move_path", len(drag) if False else drag["path_len"], True), self.bridge.calls)
        combo = self.kernel.dispatch("key.combo", {"keys": ["Ctrl", "C"]}, role="gui")
        self.assertTrue(combo["ok"])
        self.assertIn(("combo", ("Ctrl", "C")), self.bridge.calls)
        click = self.kernel.dispatch("mouse.click", {"x": 50, "y": 60, "button": "right"}, role="gui")
        self.assertTrue(click["ok"])
        self.assertIn(("click", 50, 60, "right"), self.bridge.calls)
        self.assertEqual(self.kernel.cursor, (50, 60))

        # Exit request unloads hook, restores primary display, stops hotkey, enters idle.
        exits = self.kernel.dispatch("security.exit_request", {"password": "0000"}, role="gui")
        self.assertTrue(exits["ok"], exits)
        self.assertFalse(self.kernel.intercept_active)
        self.assertEqual(self.kernel.state, "idle")
        self.assertTrue(exits["display_primary_restored"])
        self.assertGreaterEqual(self.bridge.intercept_stop_count, 1)
        self.assertGreaterEqual(self.bridge.display_restore_count, 1)
        self.assertFalse(self.bridge.intercept_active)
        self.assertFalse(self.bridge.hotkey_active)

        stop = self.kernel.stop()
        self.assertTrue(stop["ok"])
        self.assertGreaterEqual(self.bridge.shutdown_count, 1)
        self.assertEqual(self.kernel.state, "stopped")

    def test_mirror_startup_rejects_primary_virtual_display(self) -> None:
        self.bridge.display_status = lambda: {
            "ok": True,
            "status": "ok",
            "virtual_display_active": True,
            "virtual_display_id": 77,
            "is_primary": True,
            "is_virtual": True,
            "mode": "mirror",
            "resolution": "1920x1080",
            "active_displays": [],
        }
        res = self.kernel.start(pin="0000")
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["status"], "startup_failed")
        self.assertEqual(res["failed_step"], 4)
        step4 = next(s for s in res["steps"] if s["step"] == 4)
        self.assertEqual(step4["name"], "display.verify_mirror")
        self.assertFalse(step4["ok"])
        self.assertIn("virtual display", step4["error"])
        self.assertIn("secondary", step4["error"])
        self.assertNotIn(("display_set_primary", 77), self.bridge.calls)

    def test_mirror_virtual_display_can_be_released(self) -> None:
        res = self.kernel.start(pin="0000")
        self.assertTrue(res["ok"], res)
        self.assertTrue(self.kernel.virtual_display_ready)
        released = self.kernel.dispatch("display.release", {}, role="gui")
        self.assertTrue(released["ok"], released)
        self.assertTrue(released["released"])
        self.assertIn(("display_release",), self.bridge.calls)
        self.assertFalse(self.kernel.virtual_display_ready)
        self.assertFalse(self.kernel.virtual_is_primary)
        self.assertFalse(self.kernel.display_is_virtual)
        self.assertEqual(self.kernel.display_mode, "primary_fallback")

    def test_config_update_recording_and_password_change(self) -> None:
        res = self.kernel.start(pin="0000")
        self.assertTrue(res["ok"], res)
        # auth.json hotkey is aligned with the configured exit hotkey.
        auth = json.loads((self.tmp / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(auth["hotkey"], "shift+delete")

        # Recording toggle stops feeding the kinematics worker.
        stop_rec = self.kernel.dispatch("recording.stop", {}, role="gui")
        self.assertTrue(stop_rec["ok"])
        self.assertFalse(stop_rec["recording"])
        assert self.bridge.on_event is not None
        self.bridge.on_event({"kind": "mouse_move", "ts": 1000.0, "x": 1.0, "y": 2.0})
        time.sleep(0.15)
        self.assertEqual(self.kernel.kinematics_worker.consumed, 0)
        start_rec = self.kernel.dispatch("recording.start", {}, role="gui")
        self.assertTrue(start_rec["recording"])
        self.bridge.on_event({"kind": "mouse_move", "ts": 1100.0, "x": 3.0, "y": 4.0})
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and self.kernel.kinematics_worker.consumed < 1:
            time.sleep(0.02)
        self.assertEqual(self.kernel.kinematics_worker.consumed, 1)

        # Config update applies at runtime and persists to the config file.
        cfg_file = self.tmp / "config.yaml"
        self.kernel.config.config_path = str(cfg_file)
        upd = self.kernel.dispatch(
            "config.update",
            {
                "url_whitelist": ["localhost", "internal.example"],
                "rate_limit_qps": 0,
                "ocr_languages": ["chi_sim", "eng"],
                "micro_model_enabled": True,
                "face_verify_enabled": False,
                "sample_rate_hz": 3,
                "frame_diff_threshold": 0.1,
                "max_interval_ms": 4000,
            },
            role="gui",
        )
        self.assertTrue(upd["ok"], upd)
        self.assertTrue(upd["persisted"])
        self.assertTrue(self.kernel.config.micro_model_enabled)
        self.assertTrue(self.kernel.rag.micro_model_enabled)
        self.assertEqual(self.kernel.pipeline.sample_rate_hz, 3)
        self.assertEqual(self.kernel.pipeline.interval_s, 1.0 / 3)
        self.assertEqual(self.kernel.pipeline.frame_diff_threshold, 0.1)
        self.assertEqual(self.kernel.keyframe.max_interval_ms, 4000)
        self.assertTrue(cfg_file.is_file())
        from core.config import load_config

        reloaded = load_config(cfg_file)
        self.assertEqual(reloaded.url_whitelist, ["localhost", "internal.example"])
        self.assertTrue(reloaded.micro_model_enabled)
        self.assertEqual(reloaded.sample_rate_hz, 3)
        self.assertEqual(reloaded.max_interval_ms, 4000)
        self.assertEqual(reloaded.exit_hotkey, "Shift+Delete")
        with self.assertRaises(ValueError):
            self.kernel.dispatch("config.update", {"bogus_key": 1}, role="gui")
        with self.assertRaises(ValueError):
            self.kernel.dispatch("config.update", {"exit_hotkey": "not-a-key"}, role="gui")
        with self.assertRaises(ValueError):
            self.kernel.dispatch("config.update", {"rate_limit_qps": -1}, role="gui")

        # Password change: wrong old password rejected, correct old password replaces auth.json.
        bad = self.kernel.dispatch(
            "security.change_password", {"old_password": "9999", "new_password": "4321"}, role="gui"
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["status"], "wrong_password")
        self.assertFalse(self.kernel.dispatch("security.exit_request", {"password": "4321"}, role="gui")["ok"])
        self.kernel.failure_tracker.reset()
        changed = self.kernel.dispatch(
            "security.change_password", {"old_password": "0000", "new_password": "4321"}, role="gui"
        )
        self.assertTrue(changed["ok"], changed)
        self.assertTrue(changed["password_changed"])
        # Old PIN no longer works; new PIN exits and unloads the hook.
        old_try = self.kernel.dispatch("security.exit_request", {"password": "0000"}, role="gui")
        self.assertFalse(old_try["ok"])
        self.kernel.failure_tracker.reset()
        new_try = self.kernel.dispatch("security.exit_request", {"password": "4321"}, role="gui")
        self.assertTrue(new_try["ok"], new_try)
        self.assertEqual(self.kernel.state, "idle")
        with self.assertRaises(ValueError):
            self.kernel.dispatch(
                "security.change_password", {"old_password": "4321", "new_password": "12"}, role="gui"
            )

    def test_config_update_extended_panel_keys(self) -> None:
        res = self.kernel.start(pin="0000")
        self.assertTrue(res["ok"], res)
        cfg_file = self.tmp / "panel.yaml"
        self.kernel.config.config_path = str(cfg_file)

        upd = self.kernel.dispatch(
            "config.update",
            {
                "virtual_width": 2560,
                "virtual_height": 1440,
                "refresh": 60,
                "buffer_frames": 16,
                "buffer_width": 1600,
                "buffer_height": 900,
                "stream_fps": 20,
                "ocr_confidence_threshold": 0.75,
                "mouse_motion_mode": "instant",
                "mouse_speed_px_per_sec": 1200,
                "mouse_min_duration_ms": 80,
                "mouse_max_duration_ms": 400,
                "mouse_steps_per_second": 80,
                "intercept_on_start": False,
                "inject_backend": "stealth",
                "stealth_fallback": True,
                "exit_hotkey": "shift+delete",
            },
            role="gui",
        )
        self.assertTrue(upd["ok"], upd)
        self.assertTrue(upd["persisted"])
        self.assertEqual(
            set(upd["restart_required"]),
            {
                "exit_hotkey",
                "buffer_frames",
                "buffer_width",
                "buffer_height",
                "stream_fps",
                "intercept_on_start",
                "inject_backend",
                "stealth_fallback",
            },
        )
        self.assertEqual(set(upd["redisplay_required"]), {"virtual_width", "virtual_height", "refresh"})
        self.assertIn("restart daemon", upd["note"])
        self.assertIn("recreate virtual display", upd["note"])
        self.assertEqual(self.kernel.config.virtual_width, 2560)
        self.assertEqual(self.kernel.config.virtual_height, 1440)
        self.assertEqual(self.kernel.config.refresh, 60)
        self.assertEqual(self.kernel.config.buffer_frames, 16)
        self.assertEqual(self.kernel.config.stream_fps, 20)
        self.assertAlmostEqual(self.kernel.config.ocr_confidence_threshold, 0.75)
        self.assertAlmostEqual(self.kernel.rag.ocr_confidence_threshold, 0.75)
        self.assertEqual(self.kernel.config.mouse_motion_mode, "instant")
        self.assertAlmostEqual(self.kernel.config.mouse_speed_px_per_sec, 1200)
        self.assertAlmostEqual(self.kernel.config.mouse_min_duration_ms, 80)
        self.assertAlmostEqual(self.kernel.config.mouse_max_duration_ms, 400)
        self.assertAlmostEqual(self.kernel.config.mouse_steps_per_second, 80)
        self.assertEqual(self.kernel.config.inject_backend, "interception")
        self.assertTrue(self.kernel.config.stealth_fallback)
        self.assertTrue(cfg_file.is_file())

        from core.config import load_config

        reloaded = load_config(cfg_file)
        self.assertEqual(reloaded.virtual_width, 2560)
        self.assertEqual(reloaded.buffer_frames, 16)
        self.assertEqual(reloaded.inject_backend, "interception")

        for bad in (
            {"virtual_width": 10},
            {"buffer_frames": 0},
            {"mouse_min_duration_ms": 1000, "mouse_max_duration_ms": 500},
            {"inject_backend": "bogus"},
        ):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.kernel.dispatch("config.update", bad, role="gui")

    def test_mouse_click_drag_are_smooth_and_instant_skips_approach(self) -> None:
        res = self.kernel.start(pin="0000")
        self.assertTrue(res["ok"], res)
        self.kernel.cursor = (10, 10)
        self.bridge.calls.clear()

        click = self.kernel.dispatch("mouse.click", {"x": 200, "y": 100, "button": "left"}, role="gui")
        self.assertTrue(click["ok"], click)
        self.assertEqual(click["motion_mode"], "human")
        self.assertGreater(click["path_len"], 1)
        self.assertIn(("move_path", click["path_len"], False), self.bridge.calls)
        self.assertIn(("click", 200, 100, "left"), self.bridge.calls)
        self.assertEqual(self.kernel.cursor, (200, 100))

        self.bridge.calls.clear()
        drag = self.kernel.dispatch(
            "mouse.drag",
            {"from_x": 300, "from_y": 200, "to_x": 500, "to_y": 350},
            role="gui",
        )
        self.assertTrue(drag["ok"], drag)
        self.assertEqual(drag["motion_mode"], "human")
        self.assertGreater(drag["approach_len"], 1)
        self.assertGreater(drag["path_len"], 1)
        self.assertIn(("move_path", drag["approach_len"], False), self.bridge.calls)
        self.assertIn(("move_path", drag["path_len"], True), self.bridge.calls)
        self.assertEqual(self.kernel.cursor, (500, 350))

        self.bridge.calls.clear()
        instant_click = self.kernel.dispatch(
            "mouse.click",
            {"x": 700, "y": 600, "button": "right", "motion_mode": "instant"},
            role="gui",
        )
        self.assertTrue(instant_click["ok"], instant_click)
        self.assertEqual(instant_click["path_len"], 0)
        self.assertNotIn("move_path", [call[0] for call in self.bridge.calls])
        self.assertIn(("click", 700, 600, "right"), self.bridge.calls)
        self.assertEqual(self.kernel.cursor, (700, 600))

        instant_drag = self.kernel.dispatch(
            "mouse.drag",
            {
                "from_x": 20,
                "from_y": 30,
                "to_x": 60,
                "to_y": 70,
                "motion_mode": "instant",
            },
            role="gui",
        )
        self.assertTrue(instant_drag["ok"], instant_drag)
        self.assertEqual(instant_drag["path_len"], 2)
        self.assertEqual(instant_drag["approach_len"], 0)
        self.assertIn(("move_path", 2, True), self.bridge.calls)
        self.assertEqual(self.kernel.cursor, (60, 70))

    def test_ascii_typing_while_wubi_active_restores_english_then_wubi(self) -> None:
        res = self.kernel.start(pin="0000")
        self.assertTrue(res["ok"], res)
        # Simulate the user currently typing with Wubi active.
        self.bridge.ime_current = FakeBridge.WUBI
        self.kernel.ime_restore_source = FakeBridge.EN
        self.bridge.calls.clear()
        typed = self.kernel.dispatch("key.type_text", {"text": "hello", "ime": "auto"}, role="gui")
        self.assertTrue(typed["ok"], typed)
        self.assertEqual(typed["injected_len"], 5)
        self.assertTrue(typed["ime_restored"])
        calls = list(self.bridge.calls)
        # Must leave Wubi before ASCII injection, then return to Wubi afterwards.
        self.assertIn(("restore_ime", FakeBridge.EN), calls)
        self.assertIn(("type_ascii", "hello"), calls)
        self.assertEqual(calls[-1], ("restore_ime", FakeBridge.WUBI))
        self.assertEqual(self.bridge.ime_current, FakeBridge.WUBI)
        self.assertNotIn("switch_ime_wubi", [c[0] for c in calls])

    def test_hotkey_password_ok_triggers_exit_cleanup(self) -> None:
        res = self.kernel.start(pin="0000")
        self.assertTrue(res["ok"], res)
        assert self.bridge.on_hotkey_line is not None
        self.bridge.on_hotkey_line("HOTKEY_TRIGGERED trigger=carbon-hotkey hotkey=shift+delete")
        self.assertEqual(self.kernel.hotkey_triggers, 1)
        self.bridge.on_hotkey_line("PASSWORD_OK pin_verified_uninstalling_handlers_and_restoring_input")
        self.assertFalse(self.kernel.intercept_active)
        self.assertEqual(self.kernel.state, "idle")
        self.assertFalse(self.kernel.hotkey_registered)
        self.assertGreaterEqual(self.bridge.display_restore_count, 1)
        self.assertEqual(self.bridge.ime_current, FakeBridge.EN)


class TestDaemonCLI(unittest.TestCase):
    def test_daemon_start_refuses_without_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_path = tmp / "cfg.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "dry_run": True,
                        "ipc": {"socket_path": str(tmp / "v.sock"), "token_dir": str(tmp / "tokens")},
                        "security": {"baseline_path": str(tmp / "missing-baseline.json"), "fingerprint_tolerance": 1},
                    }
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "vinput-agent"), "--config", str(cfg_path), "daemon"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 2)
            payload = json.loads(proc.stdout.strip().splitlines()[0])
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["status"], "startup_refused")
            self.assertIn("startup refused", proc.stderr)

    def test_daemon_dry_run_lifecycle_over_ipc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            baseline = tmp / "baseline.json"
            save_baseline(baseline)
            cfg_path = tmp / "cfg.json"
            sock = tmp / "v.sock"
            tokens = tmp / "tokens"
            cfg_path.write_text(
                json.dumps(
                    {
                        "dry_run": True,
                        "ipc": {"socket_path": str(sock), "token_dir": str(tokens)},
                        "security": {"baseline_path": str(baseline), "fingerprint_tolerance": 1},
                        "input": {"intercept_on_start": True},
                        "watchdog": {"enabled": False},
                    }
                ),
                encoding="utf-8",
            )
            popen_kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            proc = subprocess.Popen(
                [sys.executable, str(REPO_ROOT / "vinput-agent"), "--config", str(cfg_path), "daemon"],
                cwd=str(REPO_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                **popen_kwargs,
            )
            try:
                assert proc.stdout is not None
                if sys.platform == "win32":
                    line = proc.stdout.readline()
                else:
                    ready, _, _ = select.select([proc.stdout], [], [], 20.0)
                    self.assertTrue(ready, "daemon did not print readiness line")
                    line = proc.stdout.readline()
                ready_payload = json.loads(line)
                self.assertTrue(ready_payload["ok"], ready_payload)
                self.assertEqual(ready_payload["event"], "daemon_ready")
                self.assertTrue(ready_payload["dry_run"])
                self.assertEqual(ready_payload["state"], "running")
                steps = {s["step"]: s["status"] for s in ready_payload["steps"]}
                self.assertEqual(steps[1], "ok")
                self.assertEqual(steps[3], "dry_run")
                self.assertEqual(steps[9], "listening")

                status = send_ipc_request("system.status", role="gui", socket_path=str(sock), token_dir=str(tokens))
                self.assertTrue(status["ok"], status)
                self.assertEqual(status["result"]["state"], "running")
                self.assertTrue(status["result"]["dry_run"])

                shot = send_ipc_request("screen.screenshot", {}, role="gui", socket_path=str(sock), token_dir=str(tokens))
                self.assertFalse(shot["ok"])
                self.assertEqual(shot["status"], "dry_run")
            finally:
                if proc.poll() is None:
                    if sys.platform == "win32":
                        proc.send_signal(signal.CTRL_BREAK_EVENT)
                    else:
                        proc.send_signal(signal.SIGTERM)
                try:
                    out_rest, err = proc.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    out_rest, err = proc.communicate()
            self.assertEqual(proc.returncode, 0, err)
            events = [json.loads(l) for l in out_rest.splitlines() if l.strip()]
            self.assertTrue(any(e.get("event") == "daemon_stopped" and e.get("ok") for e in events), out_rest)


class FakeGpuOnlyBridge(FakeBridge):
    """No virtual display and no clone mode: only the GPU capture is available."""

    def __init__(self) -> None:
        super().__init__()
        self.video_capture = FakeVideoCapture()

    def display_status(self):
        return {
            "ok": True,
            "status": "ok",
            "ready": False,
            "virtual_display_active": False,
            "is_primary": False,
            "is_virtual": False,
            "mode": "primary_fallback",
            "resolution": "2560x1440",
            "active_displays": [],
        }

    def create_video_capture(self):
        return self.video_capture


class TestCloneStreamOrchestration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.baseline = self.tmp / "baseline.json"
        _write_baseline_with_changes(self.baseline, 0)
        self.cfg = AgentConfig(
            socket_path=str(self.tmp / "vinput.sock"),
            token_dir=str(self.tmp / "tokens"),
            baseline_path=str(self.baseline),
            dry_run=False,
            watchdog_enabled=False,
            sample_rate_hz=2,
            stream_fps=20,
            exit_hotkey="Shift+Delete",
        )
        self.bridge = FakeCloneBridge()
        self.kernel = AgentKernel(self.cfg, bridge=self.bridge)

    def tearDown(self) -> None:
        try:
            self.kernel.stop()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_clone_mode_starts_stream_and_release_keeps_capture(self) -> None:
        with patch("core.kernel.run_ocr", return_value={"ok": True, "text": "测试OCR", "confidence": 0.9}):
            result = self.kernel.start(pin="0000")
            self.assertTrue(result["ok"], result)
            self.assertTrue(self.kernel.display_clone_mode)
            self.assertFalse(self.kernel.virtual_is_primary)
            self.assertTrue(self.bridge.video_capture.running)
            self.assertFalse(any(call[0] == "display_create" for call in self.bridge.calls))
            self.assertTrue(
                _wait_until(lambda: self.kernel.video_stream is not None and self.kernel.video_stream.status()["frames_processed"] >= 3),
            )

            status = self.kernel.dispatch("screen.stream_status", {}, role="gui")
            self.assertTrue(status["ok"])
            self.assertEqual(status["status"], "running")
            self.assertTrue(status["running"])
            self.assertGreaterEqual(status["frames_processed"], 3)

            frame = self.kernel.dispatch("screen.stream_frame", {"include_image": False}, role="gui")
            self.assertTrue(frame["ok"])
            self.assertFalse(frame["frame"]["is_keyframe"] is None)
            self.assertIn("window_title", frame["frame"])

            events = self.kernel.dispatch("screen.stream_events", {}, role="gui")
            self.assertTrue(events["ok"])
            self.assertTrue(events["events"])

            activity = self.kernel.dispatch("screen.stream_activity", {}, role="gui")
            self.assertTrue(activity["ok"])
            self.assertTrue(activity["summary"])

            released = self.kernel.dispatch("display.release", {}, role="gui")
            self.assertTrue(released["ok"], released)
            self.assertFalse(self.kernel.display_clone_mode)
            # Direct capture is owned by the main program and must not stop just
            # because an optional virtual display is released.
            self.assertIsNotNone(self.kernel.video_stream)
            self.assertTrue(self.bridge.video_capture.running)
            after = self.kernel.dispatch("screen.stream_status", {}, role="gui")
            self.assertTrue(after["running"])

            stopped = self.kernel.dispatch("screen.stream_stop", {}, role="gui")
            self.assertTrue(stopped["ok"], stopped)
            self.assertIsNone(self.kernel.video_stream)
            self.assertFalse(self.bridge.video_capture.running)
            after_stop = self.kernel.dispatch("screen.stream_status", {}, role="gui")
            self.assertFalse(after_stop["running"])

    def test_gpu_capture_starts_without_vdd_and_replaces_gdi_pipeline(self) -> None:
        bridge = FakeGpuOnlyBridge()
        kernel = AgentKernel(self.cfg, bridge=bridge)
        try:
            with patch("core.kernel.run_ocr", return_value={"ok": True, "text": "", "confidence": 0.0}):
                result = kernel.start(pin="0000")
            self.assertTrue(result["ok"], result)
            statuses = {s["step"]: s["status"] for s in result["steps"]}
            self.assertIn(statuses[3], ("started", "running"))
            self.assertEqual(statuses[4], "ok")
            self.assertEqual(statuses[5], "delegated_to_video_stream")
            self.assertTrue(bridge.video_capture.running)
            self.assertIsNotNone(kernel.video_stream)
            self.assertIsNone(kernel.pipeline)
            self.assertFalse(kernel.display_clone_mode)
            self.assertFalse(any(call[0] == "display_create" for call in bridge.calls))
            self.assertFalse(any(call[0] == "display_set_primary" for call in bridge.calls))
            self.assertTrue(
                _wait_until(lambda: kernel.video_stream is not None and kernel.video_stream.status()["frames_processed"] >= 1)
            )
        finally:
            kernel.stop()
        self.assertFalse(bridge.video_capture.running)


def _wait_until(predicate, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


if __name__ == "__main__":
    unittest.main()
