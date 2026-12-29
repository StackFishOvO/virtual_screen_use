"""Automated test suite for virtual_screen core modules and safe macOS adapter checks."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from behavior import (
    KinematicsRecorder,
    WubiEncoder,
    generate_motion_path,
    generate_mouse_path,
    register_wubi_override,
    segment_text,
)
from behavior.kinematics import InputSample
from core.config import AgentConfig, config_to_dict, load_config, save_config
from macro import MacroStep, expand_macro, list_macros, register_macro
from ocr import KeyframeExtractor, edit_distance_ratio, run_ocr
from platform_iface.bridge import PlatformBridge
from rag import RAGIndex, analyze_frame, compute_image_embedding
from scheduler import SchedulerAPI
from security import (
    FailureTracker,
    collect_fingerprint,
    make_password_config,
    verify_against_baseline,
    verify_face,
    verify_password,
)


class TestBehavior(unittest.TestCase):
    def test_dual_buffer_kinematics(self) -> None:
        rec = KinematicsRecorder(buffer_size=30, time_sample_interval_ms=33.0)
        for i in range(45):
            rec.record(InputSample(timestamp_ms=i * 20.0, kind="mouse_move", x=i * 5.0, y=i * 2.0))
        self.assertEqual(len(rec.event_buffer), 30)
        self.assertLessEqual(len(rec.time_buffer), 30)
        rec.set_mode("time")
        self.assertEqual(len(rec.active_buffer()), len(rec.time_buffer))

        with tempfile.TemporaryDirectory() as td:
            out = rec.export_kinematics(Path(td) / "kin.json")
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["version"], 1)
            self.assertIn("speed_mean", data["mouse"])
            self.assertNotIn("x", data["mouse"])
            rec.import_kinematics(out)

    def test_bezier_path(self) -> None:
        path = generate_mouse_path((10, 20), (500, 300), steps=40, seed=7)
        self.assertEqual(len(path), 40)
        self.assertEqual(path[-1][0], 500)
        self.assertEqual(path[-1][1], 300)
        self.assertTrue(all(isinstance(p[2], float) for p in path))

    def test_motion_path_duration_and_modes(self) -> None:
        path = generate_motion_path(
            (10, 20),
            (110, 20),
            steps=11,
            motion_mode="human",
            speed_px_per_sec=1000,
            min_duration_ms=80,
            max_duration_ms=4000,
            seed=3,
        )
        self.assertEqual(len(path), 11)
        self.assertEqual(path[0][2], 0.0)
        self.assertEqual(path[-1][:2], (110, 20))
        self.assertAlmostEqual(sum(point[2] for point in path), 100.0, delta=0.2)

        linear = generate_motion_path(
            (0, 0),
            (100, 100),
            style="linear",
            steps=9,
            motion_mode="human",
            speed_px_per_sec=500,
            seed=1,
        )
        self.assertEqual(linear[-1][:2], (100, 100))
        self.assertAlmostEqual(sum(point[2] for point in linear), 282.84, delta=0.5)

        instant = generate_motion_path((0, 0), (500, 400), motion_mode="instant")
        self.assertEqual(instant, [(0, 0, 0.0), (500, 400, 0.0)])
        self.assertEqual(generate_motion_path((5, 5), (5, 5), motion_mode="human"), [(5, 5, 0.0)])
        with self.assertRaises(ValueError):
            generate_motion_path((0, 0), (1, 1), motion_mode="warp")

    def test_motion_path_steps_per_second(self) -> None:
        path = generate_motion_path(
            (0, 0),
            (200, 0),
            motion_mode="human",
            speed_px_per_sec=1000,
            steps_per_second=60,
            seed=2,
        )
        # 200ms at 60Hz -> 12 intervals + starting point, clamped by min/max only.
        self.assertEqual(len(path), 13)
        self.assertAlmostEqual(sum(point[2] for point in path), 200.0, delta=0.2)
        self.assertEqual(path[-1][:2], (200, 0))

    def test_mouse_motion_config_roundtrip(self) -> None:
        cfg = AgentConfig(
            mouse_motion_mode="instant",
            mouse_speed_px_per_sec=900.0,
            mouse_min_duration_ms=50.0,
            mouse_max_duration_ms=2500.0,
            mouse_steps_per_second=120.0,
        )
        with tempfile.TemporaryDirectory() as td:
            path = save_config(cfg, Path(td) / "config.yaml")
            loaded = load_config(path)
        self.assertEqual(loaded.mouse_motion_mode, "instant")
        self.assertEqual(loaded.mouse_speed_px_per_sec, 900.0)
        self.assertEqual(loaded.mouse_min_duration_ms, 50.0)
        self.assertEqual(loaded.mouse_max_duration_ms, 2500.0)
        self.assertEqual(loaded.mouse_steps_per_second, 120.0)
        self.assertEqual(config_to_dict(loaded)["mouse"]["motion_mode"], "instant")

    def test_config_roundtrip_preserves_backslash_paths_across_repeated_saves(self) -> None:
        cfg = AgentConfig(
            socket_path=r"\\.\pipe\vinput-agent",
            token_dir=r"C:\Users\Test User\AppData\Local\Temp\vinput tokens",
            baseline_path=r"C:\Users\Test User\baseline.json",
        )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.yaml"
            save_config(cfg, path)
            first = load_config(path)
            save_config(first, path)
            second = load_config(path)
        for loaded in (first, second):
            self.assertEqual(loaded.socket_path, cfg.socket_path)
            self.assertEqual(loaded.token_dir, cfg.token_dir)
            self.assertEqual(loaded.baseline_path, cfg.baseline_path)

    def test_wubi_segmentation_and_override(self) -> None:
        segs = segment_text("你好World测试")
        self.assertEqual(segs, [("chinese", "你好"), ("english", "World"), ("chinese", "测试")])
        enc = WubiEncoder()
        encoded = enc.encode_segments("你好AB", seed=1)
        self.assertEqual(encoded[0][1][0].keys, "wqiy ")
        self.assertEqual(encoded[0][1][1].keys, "vbg ")
        register_wubi_override("测", "imjh", "2")
        self.assertEqual(enc.lookup("测"), ("imjh", "2"))


class TestKeyframeAndRAG(unittest.TestCase):
    def test_keyframe_state_machine(self) -> None:
        kf = KeyframeExtractor(frame_diff_threshold=0.05, text_diff_threshold=0.10, max_interval_ms=5000)
        d0 = kf.evaluate(0, 0.0, "主页 Home")
        self.assertTrue(d0.is_keyframe)
        self.assertEqual(d0.reason, "forced")

        d1 = kf.evaluate(600, 0.15, "登录按钮Login")
        self.assertTrue(d1.is_keyframe)
        self.assertEqual(d1.reason, "frame_diff")

        d2 = kf.evaluate(1200, 0.0, "登录按钮Login")
        self.assertFalse(d2.is_keyframe)
        self.assertEqual(d2.reason, "skip")

        d3 = kf.evaluate(5800, 0.0, "登录按钮Login")
        self.assertTrue(d3.is_keyframe)
        self.assertEqual(d3.reason, "forced")

    def test_edit_distance(self) -> None:
        self.assertEqual(edit_distance_ratio("abc", "abc"), 0.0)
        self.assertGreater(edit_distance_ratio("主页", "登录按钮"), 0.5)

    def test_rag_and_stubs(self) -> None:
        idx = RAGIndex()
        idx.add_keyframe(0, "主页 Home", 0.94, "forced")
        rec = idx.add_keyframe(1696, "登录按钮Login", 0.915, "frame_diff")
        idx.add_keyframe(2662, "登录按钮", 0.30, "frame_diff")
        self.assertIsNone(rec.image_embedding)
        self.assertIsNone(compute_image_embedding(b""))
        self.assertEqual(analyze_frame(b""), "")
        idx.register_visual_token("icon_login", b"png", "登录按钮")
        hits = idx.search("登录按钮")
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0]["record"]["frame_id"], rec.frame_id)


class TestMacroAndSecurity(unittest.TestCase):
    def test_macro_stub(self) -> None:
        register_macro("login", [MacroStep("click", {"x": 100, "y": 200}, 50)])
        self.assertIn("login", list_macros())
        calls = expand_macro("login")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].name, "click")
        self.assertEqual(expand_macro("nonexistent"), [])

    def test_password_and_lockout(self) -> None:
        cfg = make_password_config("0000", iterations=1000, fail_limit=5, lock_seconds=60.0)
        self.assertTrue(verify_password("0000", cfg))
        self.assertFalse(verify_password("1234", cfg))
        self.assertFalse(verify_password("000", cfg))
        self.assertFalse(verify_face())

        tracker = FailureTracker(fail_limit=5, lock_seconds=60.0)
        for _ in range(4):
            self.assertFalse(tracker.record_failure(now=100.0))
        self.assertTrue(tracker.record_failure(now=100.0))
        self.assertTrue(tracker.is_locked(now=120.0))
        self.assertFalse(tracker.is_locked(now=161.0))

    def test_fingerprint_tolerance(self) -> None:
        fp = collect_fingerprint()
        self.assertTrue(fp.ok)
        self.assertGreaterEqual(len(fp.component_hashes), 2)
        same = verify_against_baseline(fp.component_hashes, fp.component_hashes)
        self.assertTrue(same["allowed"])
        self.assertEqual(same["changed_count"], 0)

        keys = sorted(fp.component_hashes)
        mod1 = dict(fp.component_hashes)
        mod1[keys[0]] = "0" * 64
        self.assertTrue(verify_against_baseline(fp.component_hashes, mod1)["allowed"])

        mod2 = dict(mod1)
        mod2[keys[1]] = "1" * 64
        res2 = verify_against_baseline(fp.component_hashes, mod2)
        self.assertFalse(res2["allowed"])
        self.assertEqual(res2["changed_count"], 2)


class TestSchedulerAndAppleIntegration(unittest.TestCase):
    def test_scheduler_dry_run_api(self) -> None:
        api = SchedulerAPI(dry_run=True, url_whitelist=["localhost", "example.com"])
        self.assertTrue(api.navigate("https://example.com/login")["ok"])
        self.assertFalse(api.navigate("https://evil.invalid/")["ok"])
        self.assertTrue(api.click(300, 200)["ok"])
        typed = api.type_text("你好Login")
        self.assertTrue(typed["ok"])
        self.assertEqual(typed["injected_len"], 7)
        self.assertTrue(api.key_combo([0])["ok"])
        self.assertTrue(api.wait(1)["ok"])
        self.assertIn("mouse", api.get_kinematics())

    def test_apple_native_probes_and_ocr(self) -> None:
        if sys.platform != "darwin":
            self.skipTest("macOS-only integration test")
        caps = PlatformBridge().probe_capabilities()
        self.assertEqual(caps["platform"], "darwin")
        self.assertTrue(caps["display"]["ok"])
        self.assertTrue(caps["input"]["ok"])
        self.assertTrue(caps["ime"]["ok"])

        sample_img = REPO_ROOT / "tests" / "fixtures" / "login_sample.png"
        if not sample_img.is_file():
            self.skipTest("OCR fixture image missing")
        res = run_ocr(sample_img)
        if not res.ok and res.status in ("unsupported", "blocked"):
            self.skipTest(f"OCR runtime unavailable: {res.error}")
        self.assertTrue(res.ok, f"OCR failed: {res.error}")
        self.assertIn("登录", res.text)
        self.assertGreater(res.confidence, 0.60)


if __name__ == "__main__":
    unittest.main()
