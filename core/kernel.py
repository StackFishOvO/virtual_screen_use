"""AgentKernel — orchestrates all modules behind the IPC method table.

Runtime modes:
- ``dry_run`` (default): hardware-facing actions are NOT performed. They return
  ``{"ok": False, "status": "dry_run", ...}`` and never fabricate frames, display
  IDs, injected input, or state changes.
- live (``--live``): real macOS adapters are driven through ``PlatformBridge``:
  virtual display daemon, CGEventTap intercept, key/mouse injection, Carbon TIS
  IME switching, global exit hotkey + password dialog, background keyframe/OCR
  and kinematics workers, and an independent watchdog process.

Startup lifecycle:
  1 fingerprint baseline gate (refuse + log on failure) → 2 config →
  3 direct video capture (GPU/DXGI where the platform adapter provides it) →
  4 verify any existing virtual display is not primary → 5 keyframe/OCR stream
  or legacy screenshot pipeline fallback → 6 kinematics thread →
  7 input.intercept_on → 8 exit hotkey →
  9 IPC (started by caller) → 10 entrypoints (opened by CLI).
"""

from __future__ import annotations

import base64
from collections import deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from behavior import KinematicsRecorder, WubiEncoder, generate_motion_path
from macro import MacroStep, expand_macro, list_macros, register_macro
from ocr import KeyframeExtractor, run_ocr
from platform_iface.bridge import PlatformBridge, REPO_ROOT, parse_hotkey_spec
from platform_iface.video_capture import VideoCaptureBackend
from rag import RAGIndex
from security import (
    FailureTracker,
    PasswordConfig,
    collect_fingerprint,
    make_password_config,
    verify_baseline_file,
    verify_face,
    verify_password,
)

from .config import AgentConfig, config_to_dict, save_config
from .pipeline import KeyframePipeline, KinematicsWorker
from .session import Role, SessionManager
from .video_stream import VideoStreamService

# Built-in English keyboard layout, used only as a fallback when restoring the
# pre-Wubi input source after an explicit IME switch.
DEFAULT_ENGLISH_SOURCE = "com.apple.keylayout.ABC"


class AgentKernel:
    """Central kernel dispatching §6 IPC methods onto real modules/adapters."""

    def __init__(
        self,
        config: AgentConfig | None = None,
        password_config: PasswordConfig | None = None,
        bridge: PlatformBridge | None = None,
    ) -> None:
        self.config = config or AgentConfig()
        self.started_at = time.time()
        self.sessions = SessionManager(
            token_dir=self.config.token_dir,
            script_allowed_methods=self.config.script_allowed_methods,
        )
        self.bridge = bridge or PlatformBridge(
            inject_backend=self.config.inject_backend,
            interception_dll_path=self.config.interception_dll_path,
            stealth_fallback=self.config.stealth_fallback,
        )
        self.recorder = KinematicsRecorder(buffer_size=self.config.buffer_frames)
        self.recorder.set_mode("time" if self.config.recording_mode == "time" else "event")
        self.wubi = WubiEncoder()
        self.keyframe = KeyframeExtractor(
            frame_diff_threshold=self.config.frame_diff_threshold,
            max_interval_ms=self.config.max_interval_ms,
        )
        self.rag = RAGIndex(
            ocr_confidence_threshold=self.config.ocr_confidence_threshold,
            micro_model_enabled=self.config.micro_model_enabled,
        )
        self._rag_lock = threading.RLock()
        self._recorder_lock = threading.RLock()

        # Resolved runtime paths
        self.auth_file_path = (
            Path(self.config.auth_file)
            if self.config.auth_file
            else Path(self.config.baseline_path).resolve().parent / "auth.json"
        )
        sock_str = str(self.config.socket_path)
        if sock_str.startswith("\\\\.\\pipe\\"):
            import tempfile
            pipe_name = sock_str.split("\\")[-1] or "vinput-agent"
            base = Path(tempfile.gettempdir()) / pipe_name
        else:
            base = Path(sock_str)
        self.log_file = (
            Path(self.config.log_path)
            if self.config.log_path
            else Path(f"{base}.log")
        )
        self.state_file = (
            Path(self.config.state_path)
            if self.config.state_path
            else Path(f"{base}.watchdog.json")
        )
        self._log_lock = threading.Lock()

        if password_config is not None:
            self.password_config = password_config
        else:
            self.password_config = self._load_password_config()
        self.failure_tracker = FailureTracker(
            fail_limit=self.password_config.fail_limit,
            lock_seconds=self.password_config.lock_seconds,
        )

        # Runtime state
        self.state: str = "stopped"  # stopped | starting | running | idle | refused
        self.entry: str = "daemon"  # active entrypoint opened in step 10 (set by CLI)
        self.cursor: tuple[int, int] = (0, 0)
        self.intercept_active: bool = False
        self.intercept_mode: str = "both"
        self.virtual_display_ready: bool = False
        self.virtual_display_id: int | None = None
        self.virtual_is_primary: bool = False
        self.display_mode: str = "unknown"
        self.display_is_virtual: bool = False
        self.display_clone_mode: bool = False
        self.current_ime: str = "english"
        self.ime_restore_source: str | None = None
        self.fingerprint = collect_fingerprint()
        # Raw fingerprint availability (baseline gate updates this on start()).
        self.fingerprint_ok: bool = bool(self.fingerprint.ok)
        self.fingerprint_verdict: dict[str, Any] | None = None
        self.command_log: deque[dict[str, Any]] = deque(maxlen=100)
        self.startup_steps: list[dict[str, Any]] = []

        # Background workers / lifecycle primitives
        self.pipeline: KeyframePipeline | None = None
        self.kinematics_worker: KinematicsWorker | None = None
        self.video_stream: VideoStreamService | None = None
        self._video_capture: VideoCaptureBackend | None = None
        self._stream_lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._exit_lock = threading.RLock()
        self._hb_stop = threading.Event()
        self._hb_thread: threading.Thread | None = None
        self._watchdog_proc: subprocess.Popen[Any] | None = None
        self._watchdog_spawn_error: str | None = None
        self._last_marker_mtime: float | None = None
        self.watchdog_forced_events: deque[dict[str, Any]] = deque(maxlen=20)

        # Intercept / hotkey observables
        self.intercept_events: int = 0
        self.last_intercept_event: dict[str, Any] | None = None
        self.intercept_recent: deque[dict[str, Any]] = deque(maxlen=200)
        self._intercept_stop_requested: bool = False
        self._hook_heartbeat: float = 0.0
        self._hotkey_heartbeat: float = 0.0
        self.hotkey_registered: bool = False
        self.hotkey_triggers: int = 0
        self.hotkey_lines: deque[str] = deque(maxlen=100)

        # Recording toggle (GUI recording area) and per-role rate limiting.
        self.recording_enabled: bool = True
        self._rate_windows: dict[str, deque[float]] = {}

    # ------------------------------------------------------------------
    # Logging / config helpers
    # ------------------------------------------------------------------
    def _load_password_config(self) -> PasswordConfig:
        if self.auth_file_path.is_file():
            try:
                return PasswordConfig.load(self.auth_file_path)
            except Exception:
                pass
        return make_password_config("0000", iterations=1000)

    def _log_event(self, event: str, payload: dict[str, Any] | None = None) -> None:
        record = {
            "ts": round(time.time(), 3),
            "iso": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "pid": os.getpid(),
        }
        if payload:
            record.update(payload)
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._log_lock:
            try:
                self.log_file.parent.mkdir(parents=True, exist_ok=True)
                with self.log_file.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass

    def _log_cmd(self, role: Role, method: str, params: dict[str, Any]) -> None:
        safe_params = dict(params)
        if "password" in safe_params:
            safe_params["password"] = "***"
        if "png_base64" in safe_params:
            safe_params["png_base64"] = f"<{len(str(safe_params['png_base64']))} b64 chars>"
        self.command_log.append(
            {
                "ts": round(time.time(), 3),
                "role": role,
                "method": method,
                "params": safe_params,
            }
        )

    def _dry_run_result(self, action: str, **extra: Any) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "status": "dry_run",
            "dry_run": True,
            "error": f"dry_run: {action} (start the daemon with --live)",
        }
        out.update(extra)
        return out

    # ------------------------------------------------------------------
    # Lifecycle (§7.1 / §7.2)
    # ------------------------------------------------------------------
    def start(self, *, pin: str | None = None) -> dict[str, Any]:
        """Execute the startup sequence (steps 1–8; steps 9–10 are done by the caller)."""
        with self._lifecycle_lock:
            if self.state == "running":
                return {
                    "ok": True,
                    "status": "already_running",
                    "state": self.state,
                    "dry_run": self.config.dry_run,
                    "steps": self.startup_steps,
                }
            if self.state == "starting":
                return {"ok": False, "status": "starting", "error": "startup already in progress"}
            steps: list[dict[str, Any]] = []
            self.startup_steps = steps
            dry = bool(self.config.dry_run)
            self.state = "starting"
            self._log_event("startup_begin", {"dry_run": dry, "baseline_path": str(self.config.baseline_path)})

            # Step 1: machine fingerprint baseline gate.
            if getattr(self.config, "skip_fingerprint_check", False):
                verdict = {"ok": True, "status": "skipped", "changed_count": 0, "tolerance": self.config.fingerprint_tolerance}
            else:
                verdict = verify_baseline_file(
                    self.config.baseline_path,
                    tolerance=self.config.fingerprint_tolerance,
                    current=self.fingerprint,
                )
            self.fingerprint_verdict = verdict
            self.fingerprint_ok = bool(verdict.get("ok"))
            steps.append(
                {
                    "step": 1,
                    "name": "fingerprint_baseline",
                    "ok": self.fingerprint_ok,
                    "status": verdict.get("status", "error"),
                    "changed_count": verdict.get("changed_count"),
                    "tolerance": verdict.get("tolerance", self.config.fingerprint_tolerance),
                    "baseline_path": str(self.config.baseline_path),
                }
            )
            if not self.fingerprint_ok:
                self.state = "refused"
                self._log_event("startup_refused", {"step": 1, "verdict": verdict})
                return {
                    "ok": False,
                    "status": "startup_refused",
                    "failed_step": 1,
                    "error": verdict.get("error") or "fingerprint baseline verification failed",
                    "fingerprint_verdict": verdict,
                    "steps": steps,
                    "dry_run": dry,
                }

            # Step 2: configuration (already loaded, record effective policy).
            steps.append(
                {
                    "step": 2,
                    "name": "config",
                    "ok": True,
                    "status": "loaded",
                    "dry_run": dry,
                    "exit_hotkey": self.config.exit_hotkey,
                    "intercept_on_start": self.config.intercept_on_start,
                    "recording_mode": self.recorder.recording_mode,
                    "micro_model_enabled": self.config.micro_model_enabled,
                }
            )

            # Step 3: start the platform-neutral direct video-capture backend.
            # Platforms without a stream backend (for example a host without a
            # capture implementation yet) keep the legacy screenshot pipeline
            # as a fallback; VDD creation is deliberately not part of startup.
            if dry:
                r3 = self._dry_run_result("video capture not started", running=False)
            else:
                r3 = self._start_video_stream()
            r3_status = str(r3.get("status", "error"))
            steps.append(
                {
                    "step": 3,
                    "name": "video_capture",
                    "ok": bool(r3.get("ok")) or r3_status == "unsupported",
                    "status": r3_status,
                    "backend": r3.get("backend") or r3.get("capture_backend"),
                    "error": r3.get("error"),
                }
            )

            # Step 4: verify mirror invariant.  The virtual display must never
            # be promoted to the Windows primary display.
            if dry:
                r4 = self._dry_run_result("mirror mode: primary display unchanged")
            else:
                r4 = self.dispatch("display.status", {}, role="gui")
                mode = str(r4.get("mode", ""))
                if (
                    r4.get("ok")
                    and mode in ("mirror", "virtual_display")
                    and bool(r4.get("is_primary", False))
                ):
                    r4 = {
                        "ok": False,
                        "status": "error",
                        "error": (
                            "mirror mode requires the virtual display to remain secondary, "
                            "but display.status reports is_primary=true"
                        ),
                    }
            steps.append(
                {
                    "step": 4,
                    "name": "display.verify_mirror",
                    "ok": bool(r4.get("ok")),
                    "status": r4.get("status") or ("ok" if r4.get("ok") else "error"),
                    "is_primary": bool(r4.get("is_primary")),
                    "error": r4.get("error"),
                }
            )
            if not dry and not r4.get("ok"):
                return self._startup_abort(steps, 4, r4)

            # Steps 5 & 6: keyframe/OCR pipeline and kinematics worker threads.
            if dry:
                steps.append(
                    {
                        "step": 5,
                        "name": "keyframe_pipeline",
                        "ok": False,
                        "status": "dry_run",
                        "sample_rate_hz": self.config.sample_rate_hz,
                    }
                )
                steps.append(
                    {"step": 6, "name": "kinematics_worker", "ok": False, "status": "dry_run"}
                )
            else:
                if self.video_stream is not None and self.video_stream.running:
                    steps.append(
                        {
                            "step": 5,
                            "name": "keyframe_pipeline",
                            "ok": True,
                            "status": "delegated_to_video_stream",
                            "sample_rate_hz": self.config.sample_rate_hz,
                        }
                    )
                else:
                    p_ok, p_err = self._start_pipeline()
                    steps.append(
                        {
                            "step": 5,
                            "name": "keyframe_pipeline",
                            "ok": p_ok,
                            "status": "started" if p_ok else "error",
                            "sample_rate_hz": self.config.sample_rate_hz,
                            "error": p_err,
                        }
                    )
                    if not p_ok:
                        return self._startup_abort(
                            steps, 5, {"ok": False, "status": "error", "error": p_err or "pipeline failed to start"}
                        )
                w_ok, w_err = self._start_kinematics_worker()
                steps.append(
                    {
                        "step": 6,
                        "name": "kinematics_worker",
                        "ok": w_ok,
                        "status": "started" if w_ok else "error",
                        "error": w_err,
                    }
                )
                if not w_ok:
                    return self._startup_abort(
                        steps, 6, {"ok": False, "status": "error", "error": w_err or "kinematics worker failed"}
                    )

            # Step 7: load input interception (default active per §7.1).
            if dry:
                r7 = self._dry_run_result("event tap not loaded", active=False, mode="both")
            elif self.config.intercept_on_start:
                r7 = self.dispatch("input.intercept_on", {"mode": "both"}, role="gui")
            else:
                r7 = {"ok": True, "status": "disabled_by_config", "active": False, "mode": "both"}
            steps.append(
                {
                    "step": 7,
                    "name": "input.intercept_on",
                    "ok": bool(r7.get("ok")),
                    "status": r7.get("status", "error"),
                    "active": bool(r7.get("active")),
                    "error": r7.get("error"),
                }
            )
            if not dry and self.config.intercept_on_start and not r7.get("ok"):
                return self._startup_abort(steps, 7, r7)

            # Step 8: register the global exit hotkey (with independent password dialog).
            if dry:
                r8 = self._dry_run_result("exit hotkey not registered")
            else:
                r8 = self._start_hotkey(pin)
            steps.append(
                {
                    "step": 8,
                    "name": "exit_hotkey",
                    "ok": bool(r8.get("ok")),
                    "status": r8.get("status", "error"),
                    "hotkey": self.config.exit_hotkey,
                    "pid": r8.get("pid"),
                    "auth_file_created": r8.get("auth_file_created"),
                    "error": r8.get("error"),
                }
            )
            if not dry and not r8.get("ok"):
                return self._startup_abort(steps, 8, r8)

            # Step 9: IPC listener is started by the caller after start() returns.
            steps.append(
                {
                    "step": 9,
                    "name": "ipc_listen",
                    "ok": True,
                    "status": "pending_caller",
                    "socket": self.config.socket_path,
                }
            )

            if not dry:
                self._start_heartbeat_and_watchdog()
                self.state = "running"
            else:
                self.state = "running"
            self._log_event(
                "startup_ok",
                {
                    "dry_run": dry,
                    "state": self.state,
                    "steps": [{"step": s["step"], "status": s.get("status")} for s in steps],
                },
            )
            return {
                "ok": True,
                "status": "started_dry_run" if dry else "started",
                "dry_run": dry,
                "state": self.state,
                "steps": steps,
                "watchdog": self.watchdog_status(),
            }

    def _startup_abort(self, steps: list[dict[str, Any]], step: int, result: dict[str, Any]) -> dict[str, Any]:
        error = result.get("error") or result.get("status") or "startup step failed"
        self._log_event("startup_failed", {"step": step, "result": result})
        self._intercept_stop_requested = True
        try:
            self.bridge.intercept_stop()
        finally:
            self._intercept_stop_requested = False
        self.intercept_active = False
        self.bridge.hotkey_stop()
        self.hotkey_registered = False
        self._stop_background_workers()
        self.bridge.shutdown()
        self.virtual_display_ready = False
        self.virtual_display_id = None
        self.virtual_is_primary = False
        self.state = "stopped"
        steps.append(
            {
                "step": step,
                "name": "rollback",
                "ok": False,
                "status": "rolled_back",
                "error": error,
            }
        )
        self._log_event("startup_rollback", {"step": step, "error": error})
        return {
            "ok": False,
            "status": "startup_failed",
            "failed_step": step,
            "error": str(error),
            "steps": steps,
            "dry_run": self.config.dry_run,
        }

    def stop(self) -> dict[str, Any]:
        """Tear down all runtime resources, restoring physical display/input state."""
        with self._lifecycle_lock:
            self._log_event("shutdown_begin", {"state": self.state})
            self._stop_watchdog()
            self._hb_stop.set()
            hb = self._hb_thread
            self._hb_thread = None
            if hb is not None and hb is not threading.current_thread():
                hb.join(timeout=2.0)
            self._stop_background_workers()
            self._intercept_stop_requested = True
            try:
                intercept_res = self.bridge.intercept_stop()
            finally:
                self._intercept_stop_requested = False
            self.intercept_active = False
            hotkey_res = self.bridge.hotkey_stop()
            self.hotkey_registered = False
            # bridge.shutdown restores baseline display origins and releases the VD.
            self.bridge.shutdown()
            self.virtual_display_ready = False
            self.virtual_display_id = None
            self.virtual_is_primary = False
            self.state = "stopped"
            try:
                self._write_watchdog_state(final=True)
            except Exception:
                pass
            self._log_event(
                "shutdown_ok",
                {
                    "intercept": intercept_res.get("status"),
                    "hotkey": hotkey_res.get("status"),
                },
            )
            return {
                "ok": True,
                "status": "stopped",
                "state": self.state,
                "intercept": intercept_res,
                "hotkey": hotkey_res,
            }

    def _stop_background_workers(self) -> None:
        self._stop_video_stream()
        if self.pipeline is not None:
            try:
                self.pipeline.stop()
            except Exception:
                pass
        if self.kinematics_worker is not None:
            try:
                self.kinematics_worker.stop()
            except Exception:
                pass

    def _start_video_stream(self, fps: int | None = None) -> dict[str, Any]:
        """Start direct platform capture and the in-memory activity stream."""
        with self._stream_lock:
            if self.config.dry_run:
                return self._dry_run_result("video stream not started", running=False)
            if self.video_stream is not None and self.video_stream.running:
                return {"ok": True, "status": "already_running", **self.video_stream.status()}
            factory = getattr(self.bridge, "create_video_capture", None)
            capture = factory() if callable(factory) else None
            if capture is None:
                return {
                    "ok": False,
                    "status": "unsupported",
                    "error": "direct video capture is not available on this platform",
                }
            backend_getter = getattr(capture, "backend_name", None)
            try:
                backend_name = (
                    str(backend_getter()) if callable(backend_getter) else type(capture).__name__
                )
            except Exception:
                backend_name = type(capture).__name__
            if hasattr(capture, "available"):
                avail = capture.available()
                if not avail.get("ok"):
                    return {
                        "ok": False,
                        "status": "unavailable",
                        "backend": backend_name,
                        "error": str(avail.get("error") or "capture unavailable"),
                    }
            fps = max(1, min(60, int(fps or self.config.stream_fps)))
            ok, err = capture.start(fps)
            if not ok:
                return {
                    "ok": False,
                    "status": "error",
                    "backend": backend_name,
                    "error": err or "video capture failed to start",
                }
            provider = getattr(self.bridge, "foreground_window_info", None)
            stream = VideoStreamService(
                capture.grab,
                fps=fps,
                buffer_frames=self.config.buffer_frames,
                buffer_width=self.config.buffer_width,
                buffer_height=self.config.buffer_height,
                frame_diff_threshold=self.config.frame_diff_threshold,
                max_interval_ms=self.config.max_interval_ms,
                ocr_fn=run_ocr,
                rag=self.rag,
                rag_lock=self._rag_lock,
                window_provider=provider if callable(provider) else None,
                capture_desc=backend_name,
                log_fn=lambda ev, extra: self._log_event(ev, extra),
            )
            self._video_capture = capture
            self.video_stream = stream
            started = stream.start()
            if not started.get("ok"):
                self._stop_video_stream()
                return {
                    "ok": False,
                    "status": "error",
                    "backend": backend_name,
                    "error": "video stream did not start",
                }
            self._log_event("video_stream.started", {"fps": fps, "backend": backend_name})
            return {"ok": True, "status": "started", **stream.status()}

    def _stop_video_stream(self) -> dict[str, Any]:
        with self._stream_lock:
            stream = self.video_stream
            capture = self._video_capture
            self.video_stream = None
            self._video_capture = None
            if stream is not None:
                try:
                    stream.stop()
                except Exception:
                    pass
            if capture is not None and hasattr(capture, "stop"):
                try:
                    capture.stop()
                except Exception:
                    pass
            return {"ok": True, "status": "stopped" if stream is not None else "not_running"}

    def _start_pipeline(self) -> tuple[bool, str | None]:
        try:
            self.pipeline = KeyframePipeline(
                capture_fn=self._capture_for_pipeline,
                keyframe=self.keyframe,
                rag=self.rag,
                rag_lock=self._rag_lock,
                sample_rate_hz=self.config.sample_rate_hz,
                frame_diff_threshold=self.config.frame_diff_threshold,
                max_interval_ms=self.config.max_interval_ms,
                log_fn=lambda ev, extra: self._log_event(ev, extra),
            )
            return self.pipeline.start(), None
        except Exception as exc:
            return False, str(exc)

    def _capture_for_pipeline(self) -> dict[str, Any]:
        use_virtual = bool(self.virtual_display_ready and self.display_is_virtual)
        return self.bridge.capture_frame_png(use_virtual=use_virtual, with_thumb=True)

    def _start_kinematics_worker(self) -> tuple[bool, str | None]:
        try:
            if self.kinematics_worker is None:
                self.kinematics_worker = KinematicsWorker(self.recorder)
            self.kinematics_worker.start()
            return self.kinematics_worker.running(), None
        except Exception as exc:
            return False, str(exc)

    def _start_hotkey(self, pin: str | None) -> dict[str, Any]:
        auth_path = self.auth_file_path
        created = False
        if not auth_path.is_file():
            if not pin:
                return {
                    "ok": False,
                    "status": "auth_file_missing",
                    "error": (
                        f"auth file missing: {auth_path}; pass --pin <4-digit PIN> with --live "
                        "on first start to initialize it"
                    ),
                    "auth_file": str(auth_path),
                }
            prep = self.bridge.prepare_auth_file(auth_path, pin, hotkey=self.config.exit_hotkey)
            if not prep.get("ok"):
                return prep
            created = True
        # Keep kernel password verification in sync with the AuthCore file.
        try:
            self.password_config = PasswordConfig.load(auth_path)
            self.failure_tracker = FailureTracker(
                fail_limit=self.password_config.fail_limit,
                lock_seconds=self.password_config.lock_seconds,
            )
        except Exception as exc:
            return {
                "ok": False,
                "status": "auth_file_invalid",
                "error": f"cannot load auth file {auth_path}: {exc}",
            }
        res = self.bridge.hotkey_start(
            auth_path,
            self.config.exit_hotkey,
            on_line=self._on_hotkey_line,
            dialog_timeout=self.config.dialog_timeout,
        )
        if res.get("ok"):
            self.hotkey_registered = True
            self._hotkey_heartbeat = time.time()
        res["auth_file_created"] = created
        return res

    # -- watchdog / heartbeat ------------------------------------------
    def _write_watchdog_state(self, final: bool = False) -> None:
        now = time.time()
        if self.config.dry_run or final:
            hook_pid = None
            hotkey_pid = None
            display_pid = None
        else:
            hook_pid = self.bridge.intercept_pid()
            hotkey_pid = self.bridge.hotkey_pid()
            display_pid = self.bridge.display_daemon_pid()
        wd_proc = self._watchdog_proc
        state = {
            "daemon_pid": os.getpid(),
            "updated_at": now,
            "state": self.state,
            "dry_run": self.config.dry_run,
            "intercept_active": bool(self.intercept_active and hook_pid is not None and not final),
            "hook_pid": hook_pid,
            "hotkey_pid": hotkey_pid,
            "display_pid": display_pid,
            "hook_heartbeat": self._hook_heartbeat,
            "hotkey_heartbeat": self._hotkey_heartbeat,
            "kernel_heartbeat": now,
            "watchdog_pid": wd_proc.pid if wd_proc is not None and wd_proc.poll() is None else None,
            "intercept_events": self.intercept_events,
            "keyframes": self.pipeline.keyframes if self.pipeline is not None else len(self.rag.records),
            "socket_path": self.config.socket_path,
            "log_file": str(self.log_file),
        }
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(self.state_file) + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def _heartbeat_loop(self) -> None:
        while not self._hb_stop.wait(0.5):
            self._check_watchdog_marker()
            if self.intercept_active and not self.bridge.intercept_alive():
                self.intercept_active = False
                self._log_event("intercept.reconciled_inactive", {})
            if self.hotkey_registered and not self.bridge.hotkey_alive():
                self.hotkey_registered = False
            try:
                self._write_watchdog_state()
            except Exception as exc:
                self._log_event("watchdog_state_write_error", {"error": str(exc)})

    def _check_watchdog_marker(self) -> None:
        marker = Path(str(self.state_file) + ".forced")
        try:
            mtime = marker.stat().st_mtime
        except OSError:
            return
        if self._last_marker_mtime is None:
            self._last_marker_mtime = mtime
            return
        if mtime <= self._last_marker_mtime:
            return
        self._last_marker_mtime = mtime
        try:
            event = json.loads(marker.read_text(encoding="utf-8").strip().splitlines()[-1])
        except Exception:
            event = {"kind": "watchdog_forced", "ts": time.time()}
        self.watchdog_forced_events.append(dict(event))
        # Watchdog already killed the stuck helpers; reflect reality locally.
        self.intercept_active = False
        self.hotkey_registered = False
        if self.state == "running":
            self.state = "idle"
        self._log_event("watchdog_forced_observed", {"event": event})

    def _spawn_watchdog(self) -> None:
        if self._watchdog_proc is not None and self._watchdog_proc.poll() is None:
            return
        cmd = [
            sys.executable,
            "-m",
            "core.watchdog",
            "--state",
            str(self.state_file),
            "--log",
            str(self.log_file),
            "--interval",
            str(self.config.watchdog_interval),
            "--timeout",
            str(self.config.watchdog_timeout),
        ]
        try:
            self._watchdog_proc = subprocess.Popen(
                cmd,
                cwd=str(REPO_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._watchdog_spawn_error = None
            self._log_event("watchdog_spawned", {"pid": self._watchdog_proc.pid, "cmd": cmd})
        except OSError as exc:
            self._watchdog_proc = None
            self._watchdog_spawn_error = str(exc)
            self._log_event("watchdog_spawn_failed", {"error": str(exc)})

    def _stop_watchdog(self) -> None:
        proc = self._watchdog_proc
        self._watchdog_proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
        self._log_event("watchdog_stopped", {"pid": proc.pid})

    def _start_heartbeat_and_watchdog(self) -> None:
        marker = Path(str(self.state_file) + ".forced")
        try:
            self._last_marker_mtime = marker.stat().st_mtime
        except OSError:
            self._last_marker_mtime = 0.0
        self._write_watchdog_state()
        self._hb_stop.clear()
        self._hb_thread = threading.Thread(target=self._heartbeat_loop, name="vscreen-kernel-heartbeat", daemon=True)
        self._hb_thread.start()
        if self.config.watchdog_enabled:
            self._spawn_watchdog()

    def watchdog_status(self) -> dict[str, Any]:
        proc = self._watchdog_proc
        running = proc is not None and proc.poll() is None
        if self.config.dry_run:
            status = "dry_run"
        elif not self.config.watchdog_enabled:
            status = "disabled"
        elif running:
            status = "running"
        else:
            status = "not_running"
        out: dict[str, Any] = {
            "enabled": bool(self.config.watchdog_enabled),
            "running": running,
            "status": status,
            "pid": proc.pid if running else None,
            "interval_seconds": self.config.watchdog_interval,
            "unresponsive_timeout_seconds": self.config.watchdog_timeout,
            "state_file": str(self.state_file),
            "log_file": str(self.log_file),
            "forced_events": list(self.watchdog_forced_events),
            "spawn_error": self._watchdog_spawn_error,
        }
        return out

    # -- exit flow -----------------------------------------------------
    def _on_hotkey_line(self, line: str) -> None:
        self.hotkey_lines.append(line)
        if "HEARTBEAT" in line:
            self._hotkey_heartbeat = time.time()
            return
        if "HOTKEY_REGISTERED" in line:
            self.hotkey_registered = True
        elif "HOTKEY_TRIGGERED" in line:
            self.hotkey_triggers += 1
        self._log_event("hotkey.line", {"line": line})
        if "PASSWORD_OK" in line or "EXIT_CONFIRMED" in line:
            # The independent password dialog verified the PIN: unload the hook,
            # restore the physical primary display, and enter idle.
            res = self._perform_exit("hotkey_password_dialog")
            self._log_event("hotkey.exit_applied", {"line": line, "result": res.get("status")})

    def _on_intercept_event(self, ev: dict[str, Any]) -> None:
        now = time.time()
        kind = ev.get("kind")
        if kind == "heartbeat":
            self._hook_heartbeat = now
            return
        if kind == "intercept_stop":
            if not self._intercept_stop_requested:
                self.intercept_active = False
                self._log_event("intercept.stopped_unexpectedly", {"reason": ev.get("reason")})
            return
        self._hook_heartbeat = now
        self.intercept_events += 1
        self.last_intercept_event = {"ts": ev.get("ts", int(now * 1000)), "kind": kind}
        compact: dict[str, Any] = {"ts": ev.get("ts", int(now * 1000)), "kind": kind}
        for key in ("x", "y", "code", "button", "down", "shift", "delta_x", "delta_y", "source_pid", "flags"):
            if key in ev:
                compact[key] = ev[key]
        self.last_intercept_event = compact
        self.intercept_recent.append(compact)
        stream = self.video_stream
        if stream is not None and kind in ("mouse_click", "mouse_wheel", "key_down", "key_up"):
            try:
                stream.add_input_event(compact)
            except Exception:
                pass
        if self.kinematics_worker is not None and self.recording_enabled:
            self.kinematics_worker.submit(ev)

    def _on_intercept_exit(self, rc: int | None) -> None:
        if self._intercept_stop_requested:
            return
        if self.intercept_active:
            self.intercept_active = False
            self._log_event("intercept.exited_unexpectedly", {"exit_code": rc})

    def _intercept_off_internal(self) -> dict[str, Any]:
        self._intercept_stop_requested = True
        try:
            if self.config.dry_run:
                res: dict[str, Any] = {"ok": True, "status": "dry_run", "was_active": False, "dry_run": True}
            else:
                res = self.bridge.intercept_stop()
        finally:
            self._intercept_stop_requested = False
        self.intercept_active = False
        return res

    def _restore_primary_internal(self) -> dict[str, Any]:
        if self.config.dry_run:
            return {
                "ok": False,
                "status": "dry_run",
                "dry_run": True,
                "is_primary": False,
                "baseline_restored": False,
                "error": "dry_run: primary display not restored",
            }
        res = self.bridge.display_restore_primary()
        if res.get("ok"):
            self.virtual_is_primary = False
        return res

    def _perform_exit(self, reason: str) -> dict[str, Any]:
        with self._exit_lock:
            if self.state == "idle" and not self.intercept_active:
                return {
                    "ok": True,
                    "status": "already_idle",
                    "reason": reason,
                    "intercept_active": False,
                    "state": self.state,
                    "display_primary_restored": not self.virtual_is_primary,
                }
            self._log_event("exit_begin", {"reason": reason})
            intercept_res = self._intercept_off_internal()
            display_res = self._restore_primary_internal()
            if reason == "hotkey_password_dialog":
                # hotkey_daemon unregisters and exits on its own after PASSWORD_OK.
                self.hotkey_registered = False
                hotkey_res: dict[str, Any] = {"ok": True, "status": "self_exiting"}
            else:
                hotkey_res = self.bridge.hotkey_stop()
                self.hotkey_registered = False
            self.state = "idle"
            try:
                self._write_watchdog_state()
            except Exception:
                pass
            result = {
                "ok": True,
                "status": "ok",
                "reason": reason,
                "intercept_active": False,
                "state": "idle",
                "display_primary_restored": bool(
                    display_res.get("baseline_restored", display_res.get("ok", False)) and display_res.get("ok", False)
                ),
                "intercept": intercept_res,
                "display": display_res,
                "hotkey": hotkey_res,
            }
            self._log_event(
                "exit_complete",
                {
                    "reason": reason,
                    "intercept_status": intercept_res.get("status"),
                    "display_ok": display_res.get("ok"),
                    "display_status": display_res.get("status"),
                },
            )
            return result

    # ------------------------------------------------------------------
    # IME helpers
    # ------------------------------------------------------------------
    def _ime_status_live(self) -> dict[str, Any]:
        return self.bridge.ime_status()

    def _switch_to_wubi(self) -> tuple[bool, str | None, str | None]:
        """Return (ok, current_source_id, error)."""
        res = self.bridge.switch_ime_wubi()
        if not res.get("ok"):
            return False, None, str(res.get("error") or f"IME switch failed ({res.get('status')})")
        prev = res.get("previous_source_id")
        if prev and prev != res.get("current_source_id"):
            self.ime_restore_source = str(prev)
        cur = res.get("current_source_id")
        self.current_ime = "wubi"
        return True, str(cur) if cur is not None else None, None

    def _restore_source(self, target_id: str, *, label: str = "english") -> tuple[bool, str | None, str | None]:
        res = self.bridge.restore_ime(target_id)
        if not res.get("ok") and target_id != DEFAULT_ENGLISH_SOURCE:
            res = self.bridge.restore_ime(DEFAULT_ENGLISH_SOURCE)
        if not res.get("ok"):
            return False, None, str(res.get("error") or f"IME restore failed ({res.get('status')})")
        cur = res.get("current_source_id")
        self.current_ime = label
        return True, str(cur) if cur is not None else target_id, None

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------
    def _check_rate_limit(self, role: Role) -> dict[str, Any] | None:
        qps = float(self.config.rate_limit_qps or 0.0)
        if qps <= 0 or role == "gui":
            return None
        now = time.monotonic()
        win = self._rate_windows.setdefault(role, deque())
        while win and now - win[0] > 1.0:
            win.popleft()
        if len(win) >= max(1, int(qps)):
            return {
                "ok": False,
                "status": "rate_limited",
                "error": f"rate limit exceeded for role '{role}': {qps:g} req/s",
                "limit_qps": qps,
            }
        win.append(now)
        return None

    def _resolve_mouse_motion_mode(self, params: dict[str, Any]) -> str:
        mode = str(params.get("motion_mode", self.config.mouse_motion_mode) or "human")
        if mode not in ("human", "instant"):
            raise ValueError(f"unsupported mouse motion_mode: {mode}")
        return mode

    def _build_mouse_path(
        self,
        start: tuple[int, int],
        end: tuple[int, int],
        kin: Any,
        *,
        params: dict[str, Any],
        style: str = "bezier",
        motion_mode: str = "human",
    ) -> list[tuple[int, int, float]]:
        raw_steps = params.get("steps")
        step_count = int(raw_steps) if raw_steps is not None else None
        return generate_motion_path(
            start,
            end,
            kin,
            style=style,
            steps=step_count,
            motion_mode=motion_mode,
            speed_px_per_sec=self.config.mouse_speed_px_per_sec,
            min_duration_ms=self.config.mouse_min_duration_ms,
            max_duration_ms=self.config.mouse_max_duration_ms,
            steps_per_second=self.config.mouse_steps_per_second,
        )

    def dispatch(self, method: str, params: dict[str, Any], role: Role = "gui") -> Any:
        self._log_cmd(role, method, params)
        limited = self._check_rate_limit(role)
        if limited is not None:
            return limited
        dry = bool(self.config.dry_run)

        # --- 6.1 Display ---
        if method == "display.create":
            w = int(params.get("width", self.config.virtual_width))
            h = int(params.get("height", self.config.virtual_height))
            if dry:
                return self._dry_run_result("virtual display not created", display_id=None, width=w, height=h)
            res = self.bridge.display_create(
                width=w, height=h, refresh=int(params.get("refresh", self.config.refresh)), name="VirtualScreen"
            )
            if res.get("ok"):
                self.virtual_display_ready = True
                self.virtual_display_id = int(res["display_id"]) if res.get("display_id") is not None else None
                self.virtual_is_primary = bool(res.get("is_primary", False))
                is_virtual = res.get("is_virtual")
                if is_virtual is None:
                    is_virtual = getattr(self.bridge, "platform_name", "") != "win32"
                self.display_is_virtual = bool(is_virtual)
                self.display_clone_mode = bool(res.get("clone_mode", False))
                self.display_mode = str(
                    res.get("mode") or ("virtual" if self.display_is_virtual else "primary_fallback")
                )
                res.setdefault("display_id", self.virtual_display_id)
                res.setdefault("width", w)
                res.setdefault("height", h)
                self._log_event("display.created", {"display_id": self.virtual_display_id, "width": w, "height": h})
            return res

        if method == "display.set_primary":
            did = params.get("display_id", self.virtual_display_id)
            if dry:
                return self._dry_run_result("primary display not changed", display_id=did, is_primary=False)
            if did is None:
                return {"ok": False, "status": "error", "error": "display.set_primary requires display_id (call display.create first)"}
            res = self.bridge.display_set_primary(int(did))
            if res.get("ok"):
                self.virtual_is_primary = True
                self.virtual_display_id = int(did)
                self._log_event("display.set_primary", {"display_id": int(did)})
            return res

        if method == "display.release":
            if dry:
                return self._dry_run_result("virtual display not released", released=False)
            res = self.bridge.display_release()
            if res.get("ok"):
                self.virtual_display_ready = False
                self.virtual_display_id = None
                self.virtual_is_primary = False
                self.display_is_virtual = False
                self.display_clone_mode = False
                self.display_mode = "primary_fallback"
                self._log_event(
                    "display.released",
                    {
                        "released": bool(res.get("released", True)),
                        "vdd_removed": bool(res.get("vdd_removed", False)),
                    },
                )
            return res

        if method == "display.status":
            resolution = f"{self.config.virtual_width}x{self.config.virtual_height}"
            if not dry and self.bridge.display_daemon_pid() is not None:
                st = self.bridge.display_status()
                if st.get("ok"):
                    self.virtual_display_ready = bool(
                        st.get("ready", st.get("virtual_display_active", self.virtual_display_ready))
                    )
                    self.virtual_display_id = st.get(
                        "virtual_display_id", st.get("display_id", self.virtual_display_id)
                    )
                    self.virtual_is_primary = bool(st.get("is_primary", False))
                    self.display_mode = str(st.get("mode", self.display_mode))
                    self.display_is_virtual = bool(st.get("is_virtual", self.display_is_virtual))
                    self.display_clone_mode = bool(st.get("clone_mode", self.display_clone_mode))
                    return {
                        "ok": True,
                        "ready": self.virtual_display_ready,
                        "is_primary": self.virtual_is_primary,
                        "resolution": st.get("resolution", resolution),
                        "display_id": self.virtual_display_id,
                        "active_displays": st.get("active_displays", []),
                        "platform_status": st.get("status", "unknown"),
                        "mode": st.get("mode", "virtual"),
                        "is_virtual": self.display_is_virtual,
                        "clone_mode": self.display_clone_mode,
                        "dry_run": False,
                    }
            caps = self.bridge.probe_capabilities().get("display", {})
            return {
                "ok": True,
                "ready": False if dry else bool(self.virtual_display_ready),
                "is_primary": False if dry else bool(self.virtual_is_primary),
                "resolution": resolution,
                "display_id": self.virtual_display_id if not dry else None,
                "platform_status": "dry_run" if dry else caps.get("status", "unknown"),
                "mode": self.display_mode if not dry else "dry_run",
                "is_virtual": self.display_is_virtual if not dry else False,
                "dry_run": dry,
            }

        # --- 6.2 Input Intercept ---
        if method == "input.intercept_on":
            mode = str(params.get("mode", "both"))
            if mode not in ("mouse", "keyboard", "both"):
                raise ValueError(f"invalid intercept mode: {mode}")
            if dry:
                return self._dry_run_result("event tap not loaded", active=False, mode=mode)
            if self.intercept_active and self.intercept_mode != mode:
                self._intercept_off_internal()
            try:
                hk = parse_hotkey_spec(self.config.exit_hotkey)
            except ValueError as exc:
                return {"ok": False, "status": "error", "error": f"invalid exit_hotkey: {exc}", "active": False}
            w_ok, w_err = self._start_kinematics_worker()
            if not w_ok:
                return {"ok": False, "status": "error", "error": w_err, "active": False}
            res = self.bridge.intercept_start(
                mode,
                on_event=self._on_intercept_event,
                on_exit=self._on_intercept_exit,
                hotkey_code=int(hk["key_code"]),
                hotkey_shift=bool(hk["shift"]),
                hotkey_spec=self.config.exit_hotkey,
            )
            if res.get("ok"):
                self.intercept_active = True
                self.intercept_mode = mode
                self._hook_heartbeat = time.time()
                self._log_event("intercept.started", {"mode": mode, "pid": res.get("pid"), "already_active": res.get("already_active")})
                return {
                    "ok": True,
                    "status": res.get("status", "ok"),
                    "active": True,
                    "mode": mode,
                    "pid": res.get("pid"),
                    "already_active": bool(res.get("already_active")),
                }
            self.intercept_active = False
            self._log_event("intercept.start_failed", {"mode": mode, "status": res.get("status"), "error": res.get("error")})
            return {
                "ok": False,
                "status": res.get("status", "error"),
                "error": res.get("error", "intercept failed to start"),
                "active": False,
                "mode": mode,
            }

        if method == "input.intercept_off":
            was_active = self.intercept_active
            res = self._intercept_off_internal()
            self._log_event("intercept.stopped", {"was_active": was_active, "status": res.get("status")})
            return {
                "ok": True,
                "status": "dry_run" if dry else res.get("status", "ok"),
                "active": False,
                "was_active": was_active and not dry,
                "dry_run": dry,
            }

        if method == "input.status":
            caps = self.bridge.probe_capabilities().get("input", {}) if not dry else {}
            return {
                "ok": True,
                "active": bool(self.intercept_active),
                "mode": self.intercept_mode,
                "hook_pid": None if dry else self.bridge.intercept_pid(),
                "events_observed": self.intercept_events,
                "last_event": self.last_intercept_event,
                "recent_events": list(self.intercept_recent)[-20:],
                "secure_input_enabled": bool(caps.get("secure_input_enabled", False)),
                "platform_status": "dry_run" if dry else caps.get("status", "unknown"),
                "inject_backend": caps.get("backend", self.config.inject_backend),
                "dry_run": dry,
            }

        # --- 6.3 Mouse ---
        if method == "mouse.move":
            x = int(params["x"])
            y = int(params["y"])
            style = str(params.get("style", "bezier"))
            motion_mode = self._resolve_mouse_motion_mode(params)
            if style not in ("bezier", "linear"):
                raise ValueError(f"unsupported mouse style: {style}")
            with self._recorder_lock:
                kin = self.recorder.get_kinematics()
            path = self._build_mouse_path(
                self.cursor,
                (x, y),
                kin,
                params=params,
                style=style,
                motion_mode=motion_mode,
            )
            duration_ms = round(sum(p[2] for p in path), 2)
            base = {
                "path_len": len(path),
                "duration_ms": duration_ms,
                "style": style,
                "motion_mode": motion_mode,
                "x": x,
                "y": y,
            }
            if dry:
                return {**self._dry_run_result("pointer not moved", **base), "injected": False}
            res = self.bridge.inject_move_path(path)
            if not res.get("ok"):
                return {
                    "ok": False,
                    "status": res.get("status", "error"),
                    "error": res.get("error", "inject_move_path failed"),
                    **base,
                }
            self.cursor = (x, y)
            return {"ok": True, "status": "ok", **base, "injected": True}

        if method == "mouse.click":
            x = int(params.get("x", self.cursor[0]))
            y = int(params.get("y", self.cursor[1]))
            button = str(params.get("button", "left"))
            if button not in ("left", "right"):
                raise ValueError(f"unsupported mouse button: {button}")
            motion_mode = self._resolve_mouse_motion_mode(params)
            path: list[tuple[int, int, float]] = []
            if motion_mode == "human":
                with self._recorder_lock:
                    kin = self.recorder.get_kinematics()
                path = self._build_mouse_path(
                    self.cursor,
                    (x, y),
                    kin,
                    params=params,
                    style="bezier",
                    motion_mode="human",
                )
            base = {
                "x": x,
                "y": y,
                "button": button,
                "motion_mode": motion_mode,
                "path_len": len(path),
                "duration_ms": round(sum(p[2] for p in path), 2),
            }
            if dry:
                return {**self._dry_run_result("click not injected", **base), "injected": False}
            if motion_mode == "human" and len(path) > 1:
                move_res = self.bridge.inject_move_path(path)
                if not move_res.get("ok"):
                    return {
                        "ok": False,
                        "status": move_res.get("status", "error"),
                        "error": move_res.get("error", "inject_move_path (click approach) failed"),
                        **base,
                    }
                self.cursor = (x, y)
            res = self.bridge.inject_click(x, y, button=button, restore_cursor=False)
            if not res.get("ok"):
                return {"ok": False, "status": res.get("status", "error"), "error": res.get("error", "inject_click failed"), **base}
            self.cursor = (x, y)
            return {"ok": True, "status": "ok", **base, "injected": True}

        if method == "mouse.drag":
            fx, fy = int(params["from_x"]), int(params["from_y"])
            tx, ty = int(params["to_x"]), int(params["to_y"])
            motion_mode = self._resolve_mouse_motion_mode(params)
            style = str(params.get("style", "bezier"))
            if style not in ("bezier", "linear"):
                raise ValueError(f"unsupported mouse style: {style}")
            with self._recorder_lock:
                kin = self.recorder.get_kinematics()
            path = self._build_mouse_path(
                (fx, fy),
                (tx, ty),
                kin,
                params=params,
                style=style,
                motion_mode=motion_mode,
            )
            approach_path: list[tuple[int, int, float]] = []
            if motion_mode == "human":
                approach_path = self._build_mouse_path(
                    self.cursor,
                    (fx, fy),
                    kin,
                    params=params,
                    style="bezier",
                    motion_mode="human",
                )
            duration_ms = round(sum(p[2] for p in approach_path) + sum(p[2] for p in path), 2)
            base = {
                "path_len": len(path),
                "duration_ms": duration_ms,
                "approach_len": len(approach_path),
                "from": [fx, fy],
                "to": [tx, ty],
                "motion_mode": motion_mode,
                "style": style,
            }
            if dry:
                return {**self._dry_run_result("drag not injected", **base), "injected": False}
            if motion_mode == "human" and len(approach_path) > 1:
                approach_res = self.bridge.inject_move_path(approach_path)
                if not approach_res.get("ok"):
                    return {
                        "ok": False,
                        "status": approach_res.get("status", "error"),
                        "error": approach_res.get("error", "inject_move_path (drag approach) failed"),
                        **base,
                    }
                self.cursor = (fx, fy)
            res = self.bridge.inject_move_path(path, drag=True)
            if not res.get("ok"):
                return {"ok": False, "status": res.get("status", "error"), "error": res.get("error", "inject_move_path(drag) failed"), **base}
            self.cursor = (tx, ty)
            return {"ok": True, "status": "ok", **base, "injected": True}

        if method == "mouse.position":
            if not dry:
                query = getattr(self.bridge, "mouse_position", None)
                pos = query() if callable(query) else {"ok": False}
                if pos.get("ok"):
                    self.cursor = (int(pos["x"]), int(pos["y"]))
            return {"x": self.cursor[0], "y": self.cursor[1]}

        if method == "mouse.wheel":
            dy = int(params.get("delta_y", 1))
            dx = int(params.get("delta_x", 0))
            if dy == 0 and dx == 0:
                raise ValueError("mouse.wheel requires non-zero delta_y or delta_x")
            base = {"delta_y": dy, "delta_x": dx}
            if dry:
                return {**self._dry_run_result("wheel not injected", **base), "injected": False}
            inject = getattr(self.bridge, "inject_wheel", None)
            res = inject(dy, dx) if callable(inject) else {"ok": False, "status": "unsupported", "error": "wheel injection not implemented"}
            if not res.get("ok"):
                return {"ok": False, "status": res.get("status", "error"), "error": res.get("error", "inject_wheel failed"), **base}
            return {"ok": True, "status": "ok", **base, "injected": True}

        # --- 6.4 Keyboard & IME ---
        if method == "key.press":
            code = int(params["scan_code"])
            down = params.get("down")
            if down is not None:
                down = bool(down)
            if dry:
                return self._dry_run_result("key not injected", scan_code=code, down=down, injected=False)
            res = self.bridge.inject_key_code(code, down=down)
            if not res.get("ok"):
                return {"ok": False, "status": res.get("status", "error"), "error": res.get("error", "inject_key_code failed"), "scan_code": code}
            return {"ok": True, "status": "ok", "scan_code": code, "down": down, "injected": True}

        if method == "key.type_text":
            return self._handle_type_text(params)

        if method == "key.combo":
            keys = [str(k).strip() for k in params.get("keys", []) if str(k).strip()]
            if not keys:
                raise ValueError("key.combo requires a non-empty keys array")
            if dry:
                return self._dry_run_result("combo not injected", keys=keys, injected=False)
            res = self.bridge.inject_combo(keys)
            if not res.get("ok"):
                return {"ok": False, "status": res.get("status", "error"), "error": res.get("error", "inject_combo failed"), "keys": keys}
            return {"ok": True, "status": "ok", "keys": keys, "key_code": res.get("key_code"), "injected": True}

        if method == "ime.switch":
            return self._handle_ime_switch(params)

        # --- 6.5 Screen & OCR ---
        if method == "screen.screenshot":
            out_path = params.get("out")
            if dry:
                res = self._dry_run_result("screenshot not captured", png_base64=None, bytes=0, out=out_path)
                return res
            capture = self.bridge.capture_frame_png(use_virtual=bool(params.get("virtual", False)))
            if not capture.get("ok"):
                return {
                    "ok": False,
                    "status": capture.get("status", "error"),
                    "error": capture.get("error", "screenshot failed"),
                    "display_id": capture.get("display_id"),
                }
            png_bytes = bytes(capture.get("png_bytes", b""))
            if not png_bytes:
                return {"ok": False, "status": "error", "error": "capture returned empty PNG bytes"}
            if out_path:
                p = Path(str(out_path))
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(png_bytes)
                return {
                    "ok": True,
                    "status": "ok",
                    "out": str(out_path),
                    "bytes": len(png_bytes),
                    "width": capture.get("width"),
                    "height": capture.get("height"),
                    "display_id": capture.get("display_id"),
                }
            return {
                "ok": True,
                "status": "ok",
                "png_base64": base64.b64encode(png_bytes).decode("ascii"),
                "bytes": len(png_bytes),
                "width": capture.get("width"),
                "height": capture.get("height"),
                "display_id": capture.get("display_id"),
            }

        if method == "screen.keyframes":
            limit = max(1, int(params.get("limit", 10)))
            with self._rag_lock:
                items = list(self.rag.records[-limit:])
            return [
                {
                    "frame_id": r.frame_id,
                    "ts": r.timestamp_ms,
                    "reason": r.metadata.get("keyframe_reason", ""),
                    "ocr_text": r.ocr_text,
                    "confidence": r.ocr_confidence,
                }
                for r in items
            ]

        # --- 6.5b Direct video stream (platform capture backend) ---
        if method == "screen.stream_start":
            if dry:
                return self._dry_run_result("video stream not started", running=False, status="dry_run")
            return self._start_video_stream(params.get("fps"))
        if method == "screen.stream_stop":
            if dry:
                return self._dry_run_result("video stream not stopped", running=False, status="dry_run")
            return self._stop_video_stream()
        if method == "screen.stream_status":
            if dry:
                return self._dry_run_result("video stream not started", running=False, status="dry_run")
            if self.video_stream is None:
                return {
                    "ok": True,
                    "status": "stopped",
                    "running": False,
                    "fps": self.config.stream_fps,
                    "buffer_frames": self.config.buffer_frames,
                    "frames_captured": 0,
                    "frames_processed": 0,
                    "keyframe_count": 0,
                    "events": 0,
                }
            return dict(self.video_stream.status())
        if method == "screen.stream_frame":
            if dry:
                return self._dry_run_result("no video frame", frame=None)
            if self.video_stream is None:
                return {"ok": False, "status": "not_running", "error": "video stream is not running"}
            return self.video_stream.latest_frame(include_image=bool(params.get("include_image", True)))
        if method == "screen.stream_keyframes":
            if dry:
                return self._dry_run_result("no video keyframes", keyframes=[])
            if self.video_stream is None:
                return {"ok": True, "status": "not_running", "keyframes": []}
            return self.video_stream.recent_keyframes(
                limit=int(params.get("limit", 20)), include_image=bool(params.get("include_image", False))
            )
        if method == "screen.stream_events":
            if dry:
                return self._dry_run_result("no video events", events=[])
            if self.video_stream is None:
                return {"ok": True, "status": "not_running", "events": []}
            since = params.get("since_ms")
            return self.video_stream.recent_events(
                limit=int(params.get("limit", 200)), since_ms=int(since) if since is not None else None
            )
        if method == "screen.stream_activity":
            if dry:
                return self._dry_run_result("no activity report", summary="", timeline=[])
            if self.video_stream is None:
                return {
                    "ok": True,
                    "status": "not_running",
                    "running": False,
                    "frames": 0,
                    "keyframes": 0,
                    "events": 0,
                    "timeline": [],
                    "summary": "视频流未启动。",
                }
            since = params.get("since_ms")
            return self.video_stream.activity_report(
                since_ms=int(since) if since is not None else None, limit=int(params.get("limit", 200))
            )

        if method == "ocr.latest":
            with self._rag_lock:
                if not self.rag.records:
                    return {"text": "", "confidence": 0.0}
                latest = self.rag.records[-1]
            return {"text": latest.ocr_text, "confidence": latest.ocr_confidence, "frame_id": latest.frame_id}

        if method == "ocr.run":
            if "image_path" in params:
                res = run_ocr(str(params["image_path"]))
            elif "png_base64" in params:
                try:
                    raw = base64.b64decode(str(params["png_base64"]))
                except Exception as exc:
                    raise ValueError(f"invalid png_base64: {exc}") from exc
                res = run_ocr(raw)
            else:
                raise ValueError("ocr.run requires image_path or png_base64")
            if res.ok and res.text:
                ts_ms = int(time.time() * 1000)
                dec = self.keyframe.evaluate(ts_ms, 0.15, res.text)
                if dec.is_keyframe:
                    with self._rag_lock:
                        self.rag.add_keyframe(ts_ms, res.text, res.confidence, dec.reason)
            return res.to_dict()

        # --- 6.6 RAG ---
        if method == "rag.query":
            q = str(params.get("text", ""))
            topk = int(params.get("topk", 5))
            with self._rag_lock:
                hits = self.rag.search(q, top_k=topk)
            with self._rag_lock:
                records = {r.frame_id: r for r in self.rag.records}
            out = []
            for h in hits:
                rec = h["record"]
                rid = rec.get("frame_id")
                live = records.get(rid)
                out.append(
                    {
                        "frame_id": rid,
                        "score": h["score"],
                        "ocr_text": live.ocr_text if live is not None else rec.get("ocr_text", ""),
                        "confidence": live.ocr_confidence if live is not None else rec.get("ocr_confidence", 0.0),
                    }
                )
            return out

        if method == "rag.register_token":
            token_id = str(params["token_id"])
            img_b64 = params.get("image_base64")
            try:
                img_bytes = base64.b64decode(str(img_b64)) if img_b64 else b""
            except Exception as exc:
                raise ValueError(f"invalid image_base64: {exc}") from exc
            with self._rag_lock:
                self.rag.register_visual_token(token_id, img_bytes, params.get("ocr_text"))
            return {"ok": True, "token_id": token_id}

        # --- 6.7 Macro ---
        if method == "macro.register":
            name = str(params["name"])
            raw_steps = params.get("steps", [])
            steps = [
                MacroStep(
                    action=str(s["action"]),
                    params=dict(s.get("params", {})),
                    delay_ms=int(s.get("delay_ms", 0)),
                )
                for s in raw_steps
            ]
            register_macro(name, steps)
            return {"ok": True, "name": name, "step_count": len(steps)}

        if method == "macro.run":
            name = str(params["name"])
            calls = expand_macro(name)
            executed = 0
            failures: list[dict[str, Any]] = []
            for call in calls:
                if call.delay_ms > 0:
                    time.sleep(min(call.delay_ms, 500) / 1000.0)
                if self.sessions.is_allowed(role, call.name):
                    result = self.dispatch(call.name, call.args, role=role)
                    if isinstance(result, dict) and result.get("ok") is False:
                        failures.append({"action": call.name, "status": result.get("status"), "error": result.get("error")})
                        break
                    executed += 1
            ok = len(failures) == 0
            out = {"ok": ok, "name": name, "executed": executed}
            if failures:
                first = failures[0]
                out["status"] = first.get("status") or "error"
                out["error"] = first.get("error") or f"macro step failed: {first.get('action')}"
            return out

        if method == "macro.list":
            return list_macros()

        # --- 6.8 Kinematics ---
        if method == "kinematics.get":
            with self._recorder_lock:
                return self.recorder.get_kinematics().to_dict()

        if method == "kinematics.import":
            with self._recorder_lock:
                self.recorder.import_kinematics(str(params["path"]))
            return {"ok": True, "path": str(params["path"])}

        if method == "kinematics.export":
            with self._recorder_lock:
                out = self.recorder.export_kinematics(str(params["path"]))
            return {"ok": True, "path": str(out)}

        if method == "recording.mode":
            mode = str(params.get("mode", "time"))
            if mode not in ("time", "event"):
                raise ValueError(f"unsupported recording mode: {mode}")
            with self._recorder_lock:
                self.recorder.set_mode(mode)
            self.config.recording_mode = mode
            return {"ok": True, "mode": self.recorder.recording_mode}

        if method == "recording.start":
            self.recording_enabled = True
            self._log_event("recording.started", {})
            return {"ok": True, "status": "ok", "recording": True, "mode": self.recorder.recording_mode}

        if method == "recording.stop":
            self.recording_enabled = False
            self._log_event("recording.stopped", {})
            return {"ok": True, "status": "ok", "recording": False, "mode": self.recorder.recording_mode}

        if method == "recording.status":
            return {
                "ok": True,
                "recording": bool(self.recording_enabled),
                "mode": self.recorder.recording_mode,
                "worker": (
                    self.kinematics_worker.status_dict()
                    if self.kinematics_worker is not None
                    else {"running": False, "status": "dry_run" if dry else "not_started", "consumed": 0, "dropped": 0, "queued": 0}
                ),
            }

        # --- GUI-only configuration ---
        if method == "config.get":
            return {"ok": True, **self._config_view()}

        if method == "config.update":
            return self._handle_config_update(params)

        # --- 6.9 System & Security ---
        if method == "system.wait":
            ms = max(0, int(params.get("ms", 0)))
            time.sleep(min(ms, 5000) / 1000.0)
            return {"ok": True, "waited_ms": ms}

        if method == "system.status":
            pipeline_status = (
                self.pipeline.status_dict()
                if self.pipeline is not None
                else {
                    "running": False,
                    "status": "dry_run" if dry else "not_started",
                    "sample_rate_hz": self.config.sample_rate_hz,
                    "samples": 0,
                    "keyframes": 0,
                }
            )
            worker_status = (
                self.kinematics_worker.status_dict()
                if self.kinematics_worker is not None
                else {"running": False, "status": "dry_run" if dry else "not_started", "consumed": 0, "dropped": 0, "queued": 0}
            )
            stream_status = (
                self.video_stream.status()
                if self.video_stream is not None
                else {
                    "ok": True,
                    "status": "stopped",
                    "running": False,
                    "frames_captured": 0,
                    "frames_processed": 0,
                    "keyframe_count": 0,
                    "events": 0,
                }
            )
            return {
                "ok": True,
                "state": self.state,
                "entry": self.entry,
                "modules": [
                    "display",
                    "input",
                    "inject",
                    "bezier",
                    "kinematics",
                    "wubi",
                    "keyframe",
                    "ocr",
                    "rag",
                    "macro",
                    "security",
                    "watchdog",
                    "hotkey",
                    "ipc",
                ],
                "uptime": round(time.time() - self.started_at, 2),
                "dry_run": dry,
                "intercept_active": bool(self.intercept_active),
                "virtual_display_ready": bool(self.virtual_display_ready),
                "virtual_is_primary": bool(self.virtual_is_primary),
                "display_target_ready": bool(self.virtual_display_ready),
                "display_mode": self.display_mode,
                "display_is_virtual": bool(self.display_is_virtual),
                "display_clone_mode": bool(self.display_clone_mode),
                "fingerprint_ok": bool(self.fingerprint_ok),
                "recording_mode": self.recorder.recording_mode,
                "recording": bool(self.recording_enabled),
                "current_ime": self.current_ime,
                "config": {
                    "url_whitelist": list(self.config.url_whitelist),
                    "rate_limit_qps": self.config.rate_limit_qps,
                    "ocr_languages": list(self.config.ocr_languages),
                    "micro_model_enabled": self.config.micro_model_enabled,
                    "face_verify_enabled": self.config.face_verify_enabled,
                    "exit_hotkey": self.config.exit_hotkey,
                },
                "keyframe_pipeline": pipeline_status,
                "kinematics_worker": worker_status,
                "video_stream": stream_status,
                "watchdog": self.watchdog_status(),
                "hotkey_registered": bool(self.hotkey_registered),
                "intercept_events": self.intercept_events,
                "recent_commands": list(self.command_log)[-20:],
            }

        if method == "security.status":
            return {
                "ok": True,
                "state": self.state,
                "dry_run": dry,
                "fingerprint_ok": bool(self.fingerprint_ok),
                "fingerprint_prefix": self.fingerprint.fingerprint[:16] + "…",
                "fingerprint_baseline": {
                    "path": str(self.config.baseline_path),
                    "tolerance": self.config.fingerprint_tolerance,
                    "verdict": self.fingerprint_verdict,
                },
                "intercept_active": bool(self.intercept_active),
                "hook_pid": None if dry else self.bridge.intercept_pid(),
                "exit_hotkey": self.config.exit_hotkey,
                "hotkey_registered": bool(self.hotkey_registered),
                "hotkey_pid": None if dry else self.bridge.hotkey_pid(),
                "hotkey_triggers": self.hotkey_triggers,
                "locked": self.failure_tracker.is_locked(),
                "failed_attempts": self.failure_tracker.failures,
                "face_verify_enabled": self.config.face_verify_enabled,
                "watchdog": self.watchdog_status(),
            }

        if method == "security.exit_request":
            if self.failure_tracker.is_locked():
                return {
                    "ok": False,
                    "status": "locked",
                    "error": "password entry locked after too many failures",
                    "locked": True,
                    "remaining_seconds": round(self.failure_tracker.remaining_lock_seconds(), 1),
                }
            pwd = str(params.get("password", ""))
            if verify_password(pwd, self.password_config):
                self.failure_tracker.reset()
                if dry:
                    self.intercept_active = False
                    self.state = "idle"
                    return {
                        "ok": True,
                        "status": "dry_run",
                        "dry_run": True,
                        "intercept_active": False,
                        "state": self.state,
                        "note": "dry_run: no hook or display change was applied",
                    }
                result = self._perform_exit("security_exit_request")
                return result
            locked = self.failure_tracker.record_failure()
            return {
                "ok": False,
                "status": "locked" if locked else "wrong_password",
                "error": "wrong password; entry locked" if locked else "wrong password",
                "locked": locked,
                "failed_attempts": self.failure_tracker.failures,
                "remaining_seconds": round(self.failure_tracker.remaining_lock_seconds(), 1),
            }

        if method == "security.change_password":
            return self._handle_change_password(params)

        if method == "security.verify_face":
            return {"ok": verify_face()}

        raise ValueError(f"unknown method: {method}")

    # ------------------------------------------------------------------
    # GUI-only config / password handlers
    # ------------------------------------------------------------------
    def _config_view(self) -> dict[str, Any]:
        return {
            "config": config_to_dict(self.config),
            "config_path": self.config.config_path,
            "dry_run": self.config.dry_run,
            "runtime": {
                "state": self.state,
                "recording": bool(self.recording_enabled),
                "recording_mode": self.recorder.recording_mode,
                "current_ime": self.current_ime,
                "intercept_active": bool(self.intercept_active),
                "hotkey_registered": bool(self.hotkey_registered),
            },
        }

    def _handle_config_update(self, params: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "url_whitelist",
            "rate_limit_qps",
            "ocr_languages",
            "micro_model_enabled",
            "face_verify_enabled",
            "exit_hotkey",
            "recording_mode",
            "sample_rate_hz",
            "frame_diff_threshold",
            "max_interval_ms",
            "ocr_engine",
            "ocr_confidence_threshold",
            "virtual_width",
            "virtual_height",
            "refresh",
            "buffer_frames",
            "buffer_width",
            "buffer_height",
            "stream_fps",
            "mouse_motion_mode",
            "mouse_speed_px_per_sec",
            "mouse_min_duration_ms",
            "mouse_max_duration_ms",
            "mouse_steps_per_second",
            "intercept_on_start",
            "inject_backend",
            "stealth_fallback",
        }
        unknown = sorted(set(params) - allowed)
        if unknown:
            raise ValueError(f"config.update: unsupported keys: {', '.join(unknown)}")
        updated: list[str] = []
        restart_required: list[str] = []
        redisplay_required: list[str] = []
        if "url_whitelist" in params:
            raw = params["url_whitelist"]
            if not isinstance(raw, list):
                raise ValueError("config.update: url_whitelist must be a list of domains")
            self.config.url_whitelist = [str(x).strip() for x in raw if str(x).strip()]
            updated.append("url_whitelist")
        if "rate_limit_qps" in params:
            qps = float(params["rate_limit_qps"])
            if qps < 0:
                raise ValueError("config.update: rate_limit_qps must be >= 0")
            self.config.rate_limit_qps = qps
            self._rate_windows.clear()
            updated.append("rate_limit_qps")
        if "ocr_languages" in params:
            raw = params["ocr_languages"]
            if not isinstance(raw, list):
                raise ValueError("config.update: ocr_languages must be a list")
            self.config.ocr_languages = [str(x).strip() for x in raw if str(x).strip()]
            updated.append("ocr_languages")
        if "micro_model_enabled" in params:
            self.config.micro_model_enabled = bool(params["micro_model_enabled"])
            self.rag.micro_model_enabled = self.config.micro_model_enabled
            updated.append("micro_model_enabled")
        if "face_verify_enabled" in params:
            self.config.face_verify_enabled = bool(params["face_verify_enabled"])
            updated.append("face_verify_enabled")
        if "exit_hotkey" in params:
            spec = str(params["exit_hotkey"]).strip()
            try:
                parse_hotkey_spec(spec)
            except ValueError as exc:
                raise ValueError(f"config.update: invalid exit_hotkey: {exc}") from exc
            self.config.exit_hotkey = spec
            updated.append("exit_hotkey")
            restart_required.append("exit_hotkey")
        if "recording_mode" in params:
            mode = str(params["recording_mode"])
            if mode not in ("time", "event"):
                raise ValueError("config.update: recording_mode must be 'time' or 'event'")
            with self._recorder_lock:
                self.recorder.set_mode(mode)
            self.config.recording_mode = mode
            updated.append("recording_mode")
        if "sample_rate_hz" in params:
            hz = int(params["sample_rate_hz"])
            if not 1 <= hz <= 30:
                raise ValueError("config.update: sample_rate_hz must be within 1..30")
            self.config.sample_rate_hz = hz
            if self.pipeline is not None:
                self.pipeline.sample_rate_hz = hz
                self.pipeline.interval_s = 1.0 / hz
            updated.append("sample_rate_hz")
        if "frame_diff_threshold" in params:
            thr = float(params["frame_diff_threshold"])
            if not 0.0 <= thr <= 1.0:
                raise ValueError("config.update: frame_diff_threshold must be within 0..1")
            self.config.frame_diff_threshold = thr
            self.keyframe.frame_diff_threshold = thr
            if self.pipeline is not None:
                self.pipeline.frame_diff_threshold = thr
            updated.append("frame_diff_threshold")
        if "max_interval_ms" in params:
            ms = int(params["max_interval_ms"])
            if ms < 100:
                raise ValueError("config.update: max_interval_ms must be >= 100")
            self.config.max_interval_ms = ms
            self.keyframe.max_interval_ms = ms
            if self.pipeline is not None:
                self.pipeline.max_interval_ms = ms
            updated.append("max_interval_ms")
        if "ocr_engine" in params:
            self.config.ocr_engine = str(params["ocr_engine"])
            updated.append("ocr_engine")
        if "ocr_confidence_threshold" in params:
            threshold = float(params["ocr_confidence_threshold"])
            if not 0.0 <= threshold <= 1.0:
                raise ValueError("config.update: ocr_confidence_threshold must be within 0..1")
            self.config.ocr_confidence_threshold = threshold
            self.rag.ocr_confidence_threshold = threshold
            updated.append("ocr_confidence_threshold")
        if "virtual_width" in params:
            width = int(params["virtual_width"])
            if not 320 <= width <= 7680:
                raise ValueError("config.update: virtual_width must be within 320..7680")
            self.config.virtual_width = width
            updated.append("virtual_width")
            redisplay_required.append("virtual_width")
        if "virtual_height" in params:
            height = int(params["virtual_height"])
            if not 240 <= height <= 4320:
                raise ValueError("config.update: virtual_height must be within 240..4320")
            self.config.virtual_height = height
            updated.append("virtual_height")
            redisplay_required.append("virtual_height")
        if "refresh" in params:
            refresh = int(params["refresh"])
            if not 1 <= refresh <= 360:
                raise ValueError("config.update: refresh must be within 1..360")
            self.config.refresh = refresh
            updated.append("refresh")
            redisplay_required.append("refresh")
        if "buffer_frames" in params:
            frames = int(params["buffer_frames"])
            if not 1 <= frames <= 120:
                raise ValueError("config.update: buffer_frames must be within 1..120")
            self.config.buffer_frames = frames
            updated.append("buffer_frames")
            restart_required.append("buffer_frames")
        if "buffer_width" in params:
            width = int(params["buffer_width"])
            if not 160 <= width <= 3840:
                raise ValueError("config.update: buffer_width must be within 160..3840")
            self.config.buffer_width = width
            updated.append("buffer_width")
            restart_required.append("buffer_width")
        if "buffer_height" in params:
            height = int(params["buffer_height"])
            if not 120 <= height <= 2160:
                raise ValueError("config.update: buffer_height must be within 120..2160")
            self.config.buffer_height = height
            updated.append("buffer_height")
            restart_required.append("buffer_height")
        if "stream_fps" in params:
            fps = int(params["stream_fps"])
            if not 1 <= fps <= 60:
                raise ValueError("config.update: stream_fps must be within 1..60")
            self.config.stream_fps = fps
            updated.append("stream_fps")
            restart_required.append("stream_fps")
        if "mouse_motion_mode" in params:
            motion_mode = str(params["mouse_motion_mode"]).strip().lower()
            if motion_mode not in ("human", "instant"):
                raise ValueError("config.update: mouse_motion_mode must be 'human' or 'instant'")
            self.config.mouse_motion_mode = motion_mode
            updated.append("mouse_motion_mode")
        if "mouse_speed_px_per_sec" in params:
            speed = float(params["mouse_speed_px_per_sec"])
            if speed < 0:
                raise ValueError("config.update: mouse_speed_px_per_sec must be >= 0")
            self.config.mouse_speed_px_per_sec = speed
            updated.append("mouse_speed_px_per_sec")
        min_duration = (
            float(params["mouse_min_duration_ms"])
            if "mouse_min_duration_ms" in params
            else self.config.mouse_min_duration_ms
        )
        max_duration = (
            float(params["mouse_max_duration_ms"])
            if "mouse_max_duration_ms" in params
            else self.config.mouse_max_duration_ms
        )
        if min_duration < 0 or max_duration < 0:
            raise ValueError("config.update: mouse durations must be >= 0")
        if min_duration > max_duration:
            raise ValueError("config.update: mouse_min_duration_ms must be <= mouse_max_duration_ms")
        if "mouse_min_duration_ms" in params:
            self.config.mouse_min_duration_ms = min_duration
            updated.append("mouse_min_duration_ms")
        if "mouse_max_duration_ms" in params:
            self.config.mouse_max_duration_ms = max_duration
            updated.append("mouse_max_duration_ms")
        if "mouse_steps_per_second" in params:
            steps = float(params["mouse_steps_per_second"])
            if steps < 0:
                raise ValueError("config.update: mouse_steps_per_second must be >= 0")
            self.config.mouse_steps_per_second = steps
            updated.append("mouse_steps_per_second")
        if "intercept_on_start" in params:
            self.config.intercept_on_start = bool(params["intercept_on_start"])
            updated.append("intercept_on_start")
            restart_required.append("intercept_on_start")
        if "inject_backend" in params:
            raw_backend = str(params["inject_backend"]).strip().lower()
            if raw_backend in ("default", "sendinput", "send_input"):
                backend = "sendinput"
            elif raw_backend in ("stealth", "interception"):
                backend = "interception"
            else:
                raise ValueError("config.update: inject_backend must be 'sendinput' or 'interception'")
            self.config.inject_backend = backend
            updated.append("inject_backend")
            restart_required.append("inject_backend")
        if "stealth_fallback" in params:
            self.config.stealth_fallback = bool(params["stealth_fallback"])
            updated.append("stealth_fallback")
            restart_required.append("stealth_fallback")

        persisted = False
        persist_error: str | None = None
        if self.config.config_path:
            try:
                save_config(self.config, self.config.config_path)
                persisted = True
            except OSError as exc:
                persist_error = str(exc)
        self._log_event("config.updated", {"keys": updated, "persisted": persisted, "persist_error": persist_error})
        out: dict[str, Any] = {
            "ok": True,
            "status": "ok",
            "updated": updated,
            "persisted": persisted,
            "config_path": self.config.config_path,
            "config": config_to_dict(self.config),
            "restart_required": restart_required,
            "redisplay_required": redisplay_required,
        }
        if restart_required or redisplay_required:
            notes: list[str] = []
            if restart_required:
                notes.append("restart daemon to apply: " + ", ".join(restart_required))
            if redisplay_required:
                notes.append("recreate virtual display to apply: " + ", ".join(redisplay_required))
            out["note"] = "; ".join(notes)
        if persist_error:
            out["persist_error"] = persist_error
        return out

    def _handle_change_password(self, params: dict[str, Any]) -> dict[str, Any]:
        old_pwd = str(params.get("old_password", ""))
        new_pwd = str(params.get("new_password", ""))
        if not (len(new_pwd) == 4 and new_pwd.isdigit() and new_pwd.isascii()):
            raise ValueError("security.change_password: new_password must be exactly 4 ASCII digits")
        if self.failure_tracker.is_locked():
            return {
                "ok": False,
                "status": "locked",
                "error": "password entry locked after too many failures",
                "locked": True,
                "remaining_seconds": round(self.failure_tracker.remaining_lock_seconds(), 1),
            }
        if not verify_password(old_pwd, self.password_config):
            locked = self.failure_tracker.record_failure()
            return {
                "ok": False,
                "status": "locked" if locked else "wrong_password",
                "error": "wrong password; entry locked" if locked else "wrong password",
                "locked": locked,
                "failed_attempts": self.failure_tracker.failures,
                "remaining_seconds": round(self.failure_tracker.remaining_lock_seconds(), 1),
            }
        self.failure_tracker.reset()
        if self.config.dry_run:
            return self._dry_run_result(
                "password not changed",
                auth_file=str(self.auth_file_path),
                password_changed=False,
            )
        prep = self.bridge.prepare_auth_file(
            self.auth_file_path,
            new_pwd,
            hotkey=self.config.exit_hotkey,
            overwrite=True,
        )
        if not prep.get("ok"):
            return {
                "ok": False,
                "status": prep.get("status", "error"),
                "error": prep.get("error", "failed to write auth file"),
                "password_changed": False,
            }
        try:
            self.password_config = PasswordConfig.load(self.auth_file_path)
        except Exception as exc:
            return {
                "ok": False,
                "status": "auth_file_invalid",
                "error": f"new auth file could not be loaded: {exc}",
                "password_changed": False,
            }
        self.failure_tracker = FailureTracker(
            fail_limit=self.password_config.fail_limit,
            lock_seconds=self.password_config.lock_seconds,
        )
        self._log_event("security.password_changed", {"auth_file": str(self.auth_file_path)})
        return {
            "ok": True,
            "status": "ok",
            "password_changed": True,
            "auth_file": str(self.auth_file_path),
            "note": "the independent password dialog reads auth.json on each launch",
        }

    # ------------------------------------------------------------------
    # Keyboard / IME handlers
    # ------------------------------------------------------------------
    def _handle_ime_switch(self, params: dict[str, Any]) -> dict[str, Any]:
        target = str(params.get("target", "english"))
        if target not in ("wubi", "english"):
            raise ValueError(f"unsupported ime target: {target}")
        if self.config.dry_run:
            return self._dry_run_result("IME not switched", current=self.current_ime, target=target)
        status = self._ime_status_live()
        if not status.get("ok"):
            return {
                "ok": False,
                "status": status.get("status", "error"),
                "error": status.get("error") or "IME status unavailable",
                "current": self.current_ime,
            }
        cur = status.get("current_source_id")
        wubi_id = status.get("wubi_source_id")
        wubi_available = bool(
            status.get("wubi_available", status.get("wubi_installed", status.get("status") == "available"))
        ) and bool(wubi_id)
        if cur and cur != wubi_id:
            self.ime_restore_source = str(cur)
            self.current_ime = "english"
        if target == "wubi":
            if not wubi_available:
                return {
                    "ok": False,
                    "status": "unavailable",
                    "error": status.get("error") or "Wubi input source is not installed or not enabled on this machine",
                    "current": self.current_ime,
                }
            if cur == wubi_id:
                self.current_ime = "wubi"
                return {"ok": True, "status": "ok", "current": "wubi", "source_id": cur}
            ok, new_id, err = self._switch_to_wubi()
            if not ok:
                return {"ok": False, "status": "error", "error": err, "current": self.current_ime}
            return {"ok": True, "status": "ok", "current": "wubi", "source_id": new_id}
        # target == english
        if cur != wubi_id:
            self.current_ime = "english"
            return {"ok": True, "status": "ok", "current": "english", "source_id": cur}
        target_src = self.ime_restore_source or DEFAULT_ENGLISH_SOURCE
        ok, new_id, err = self._restore_source(target_src)
        if not ok:
            return {"ok": False, "status": "error", "error": err, "current": self.current_ime}
        return {"ok": True, "status": "ok", "current": "english", "source_id": new_id}

    def _build_type_ops(self, segs: list[tuple[str, list[Any]]]) -> list[dict[str, Any]]:
        ops: list[dict[str, Any]] = []
        for kind, steps in segs:
            if kind == "chinese":
                for step in steps:
                    if step.mode == "wubi":
                        ops.append({"op": "wubi", "step": step})
                    else:
                        ops.append({"op": "unicode", "text": step.char, "delay_ms": step.delay_ms, "source": "unicode_fallback"})
                continue
            # English segment: batch ASCII runs, inject non-ASCII via Unicode fallback.
            buf: list[str] = []
            delays: list[float] = []
            for step in steps:
                if step.mode == "english" and ord(step.char) < 128:
                    buf.append(step.char)
                    delays.append(float(step.delay_ms))
                    continue
                if buf:
                    ops.append(
                        {
                            "op": "ascii",
                            "text": "".join(buf),
                            "delay_ms": round(sum(delays) / len(delays), 2),
                        }
                    )
                    buf = []
                    delays = []
                ops.append({"op": "unicode", "text": step.char, "delay_ms": step.delay_ms, "source": "non_ascii"})
            if buf:
                ops.append(
                    {
                        "op": "ascii",
                        "text": "".join(buf),
                        "delay_ms": round(sum(delays) / len(delays), 2),
                    }
                )
        return ops

    def _handle_type_text(self, params: dict[str, Any]) -> dict[str, Any]:
        text = str(params.get("text", ""))
        ime_mode = str(params.get("ime", "auto"))
        if ime_mode not in ("auto", "wubi", "english"):
            raise ValueError(f"unsupported ime mode: {ime_mode}")
        if ime_mode == "english" and any(ord(ch) > 127 for ch in text):
            raise ValueError("ime='english' only supports ASCII text; use ime='auto' or ime='wubi' for Chinese")
        with self._recorder_lock:
            kin = self.recorder.get_kinematics()
        segs = self.wubi.encode_segments(text, kin)
        ops = self._build_type_ops(segs)
        segments_summary = [
            {"kind": k, "steps": [{"mode": s.mode, "char": s.char, "keys": s.keys} for s in st]}
            for k, st in segs
        ]
        planned_len = sum(len(st) for _, st in segs)
        needs_wubi = any(op["op"] == "wubi" for op in ops)
        if self.config.dry_run:
            return self._dry_run_result(
                "text not injected",
                injected_len=0,
                planned_len=planned_len,
                ime=ime_mode,
                needs_wubi=needs_wubi,
                segments=segments_summary,
                injected=False,
            )

        injected_len = 0
        fail: dict[str, Any] | None = None
        ime_restored: bool | None = None
        initial_source: str | None = None
        cur_source: str | None = None
        wubi_id: str | None = None
        source_changed = False
        # Always inspect the live input source: even pure-ASCII text must not be
        # typed while a Chinese IME (Wubi) is active, or the IME would consume it.
        ime_touched = True

        status = self._ime_status_live() if ime_touched else None
        if ime_touched:
            if status and status.get("ok"):
                initial_source = status.get("current_source_id")
                cur_source = initial_source
                wubi_id = status.get("wubi_source_id")
                if initial_source and initial_source != wubi_id:
                    self.ime_restore_source = str(initial_source)
            else:
                if needs_wubi and ime_mode != "auto":
                    err = (status or {}).get("error") or "IME status unavailable"
                    return {
                        "ok": False,
                        "status": (status or {}).get("status", "error"),
                        "error": f"cannot type Chinese via Wubi: {err}",
                        "injected_len": 0,
                        "planned_len": planned_len,
                        "ime": ime_mode,
                        "segments": segments_summary,
                    }
        wubi_fallback = False
        wubi_available = False
        if status and status.get("ok"):
            wubi_available = bool(
                status.get("wubi_available", status.get("wubi_installed", status.get("status") == "available"))
            ) and bool(wubi_id)
        if needs_wubi and (status is None or not status.get("ok") or not wubi_available):
            if ime_mode == "wubi":
                err = (status or {}).get("error") or "Wubi input source is not installed or not enabled on this machine"
                return {
                    "ok": False,
                    "status": "wubi_unavailable" if (status and status.get("ok")) else (status or {}).get("status", "error"),
                    "error": f"cannot type Chinese via Wubi: {err}",
                    "injected_len": 0,
                    "planned_len": planned_len,
                    "ime": ime_mode,
                    "needs_wubi": needs_wubi,
                    "segments": segments_summary,
                }
            # ime='auto': degrade to Unicode injection instead of failing outright.
            fallback_ops: list[dict[str, Any]] = []
            for op in ops:
                if op["op"] == "wubi":
                    step = op["step"]
                    fallback_ops.append(
                        {
                            "op": "unicode",
                            "text": step.char,
                            "delay_ms": step.delay_ms,
                            "source": "wubi_unavailable_unicode_fallback",
                        }
                    )
                else:
                    fallback_ops.append(op)
            ops = fallback_ops
            needs_wubi = False
            wubi_fallback = True
            for seg in segments_summary:
                for step_info in seg["steps"]:
                    if step_info.get("mode") == "wubi":
                        step_info["mode"] = "unicode_fallback"
                        step_info["keys"] = ""
        english_source = self.ime_restore_source or DEFAULT_ENGLISH_SOURCE
        if status and status.get("ok") and status.get("current_source_id") not in (None, wubi_id):
            english_source = str(status.get("current_source_id"))

        try:
            for op in ops:
                if op["op"] == "wubi":
                    if ime_mode == "english":
                        fail = {"ok": False, "status": "error", "error": "english mode cannot emit Wubi steps"}
                        break
                    if status is None or not status.get("ok"):
                        fail = {"ok": False, "status": "ime_unavailable", "error": "IME status unavailable"}
                        break
                    target_wubi = wubi_id or "com.apple.inputmethod.SCIM.WBX"
                    if cur_source != target_wubi:
                        ok, new_id, err = self._switch_to_wubi()
                        if not ok:
                            fail = {"ok": False, "status": "ime_switch_failed", "error": err}
                            break
                        cur_source = new_id
                        source_changed = True
                    step = op["step"]
                    res = self.bridge.inject_type_ascii(step.keys)
                    if not res.get("ok"):
                        fail = {
                            "ok": False,
                            "status": res.get("status", "error"),
                            "error": res.get("error", "wubi key injection failed"),
                        }
                        break
                    injected_len += 1
                    if step.delay_ms > 0:
                        time.sleep(min(float(step.delay_ms), 2000.0) / 1000.0)
                elif op["op"] == "ascii":
                    if cur_source is not None and wubi_id is not None and cur_source == wubi_id:
                        ok, new_id, err = self._restore_source(english_source)
                        if not ok:
                            fail = {"ok": False, "status": "ime_restore_failed", "error": err}
                            break
                        cur_source = new_id
                        source_changed = True
                    res = self.bridge.inject_type_ascii(op["text"], delay_ms=float(op.get("delay_ms", 20.0)))
                    if not res.get("ok"):
                        fail = {
                            "ok": False,
                            "status": res.get("status", "error"),
                            "error": res.get("error", "ASCII key injection failed"),
                        }
                        break
                    injected_len += len(op["text"])
                else:  # unicode fallback
                    if cur_source is not None and wubi_id is not None and cur_source == wubi_id:
                        ok, new_id, err = self._restore_source(english_source)
                        if not ok:
                            fail = {"ok": False, "status": "ime_restore_failed", "error": err}
                            break
                        cur_source = new_id
                        source_changed = True
                    res = self.bridge.inject_type_unicode(op["text"])
                    if not res.get("ok"):
                        fail = {
                            "ok": False,
                            "status": res.get("status", "error"),
                            "error": res.get("error", "unicode fallback injection failed"),
                        }
                        break
                    injected_len += len(op["text"])
                    if float(op.get("delay_ms", 0)) > 0:
                        time.sleep(min(float(op.get("delay_ms", 0)), 2000.0) / 1000.0)
        finally:
            # Always try to return the system to its pre-call input source.
            if ime_touched and source_changed and initial_source:
                if cur_source != initial_source:
                    ok, new_id, err = self._restore_source(
                        initial_source, label="wubi" if initial_source == wubi_id else "english"
                    )
                    ime_restored = ok
                    if ok:
                        cur_source = new_id
                else:
                    ime_restored = True
                if ime_restored and initial_source != wubi_id:
                    self.ime_restore_source = initial_source
            elif ime_touched:
                ime_restored = None

        result: dict[str, Any] = {
            "ok": fail is None,
            "status": "ok" if fail is None else str(fail.get("status", "error")),
            "injected_len": injected_len,
            "planned_len": planned_len,
            "ime": ime_mode,
            "needs_wubi": needs_wubi,
            "wubi_fallback": wubi_fallback,
            "ime_restored": ime_restored,
            "segments": segments_summary,
            "injected": fail is None and injected_len > 0,
        }
        if fail is not None:
            result["error"] = fail.get("error")
        return result
