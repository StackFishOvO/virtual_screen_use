"""Scheduler layer exposing ONLY the 9 AI-visible APIs.

APIs:
  - navigate(url)
  - screenshot()
  - ocr(png_bytes)
  - click(x, y)
  - type_text(text)
  - key_combo(keys)
  - wait(ms)
  - get_kinematics()
  - import_kinematics(path)

Raw injection primitives, hooks, and rate-limit internals are not exposed directly.
"""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any
from urllib.parse import urlparse

from behavior import KinematicsRecorder, WubiEncoder, generate_mouse_path
from ocr import run_ocr
from platform_iface.bridge import PlatformBridge
from rag import RAGIndex


class SchedulerAPI:
    """High-level orchestration API for desktop AI agents."""

    def __init__(
        self,
        url_whitelist: list[str] | None = None,
        dry_run: bool = False,
        target_pid: int | None = None,
        bridge: PlatformBridge | None = None,
        recorder: KinematicsRecorder | None = None,
        rag_index: RAGIndex | None = None,
        wubi_encoder: WubiEncoder | None = None,
    ) -> None:
        self.url_whitelist = url_whitelist or ["localhost", "127.0.0.1", "example.com"]
        self.dry_run = dry_run
        self.target_pid = target_pid
        self.bridge = bridge or PlatformBridge()
        self.recorder = recorder or KinematicsRecorder()
        self.rag = rag_index or RAGIndex()
        self.wubi = wubi_encoder or WubiEncoder()
        self._cursor: tuple[int, int] = (0, 0)

    def _is_url_allowed(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        return any(host == w.lower() or host.endswith("." + w.lower()) for w in self.url_whitelist)

    def navigate(self, url: str) -> dict[str, Any]:
        """Validate URL against whitelist and return navigation status."""
        if not self._is_url_allowed(url):
            return {"ok": False, "title": "", "error": f"URL not allowed by whitelist: {url}"}
        return {"ok": True, "title": f"Ready: {url}", "url": url}

    def screenshot(self, use_virtual: bool = False) -> bytes:
        """Capture a screenshot as PNG bytes."""
        if self.dry_run:
            return b""
        res = self.bridge.capture_frame_png(use_virtual=use_virtual)
        if not res.get("ok"):
            return b""
        return bytes(res.get("png_bytes", b""))

    def ocr(self, png_bytes: bytes) -> dict[str, Any]:
        """Run local OCR on PNG bytes and return {text, confidence}."""
        res = run_ocr(png_bytes)
        return {
            "text": res.text,
            "confidence": res.confidence,
            "status": res.status,
            "engine": res.engine,
            "error": res.error,
        }

    def click(self, x: int, y: int, steps: int = 20) -> dict[str, Any]:
        """Generate a Bézier path to (x, y) and perform a click."""
        kin = self.recorder.get_kinematics()
        path = generate_mouse_path(self._cursor, (int(x), int(y)), kin, steps=steps)
        if self.dry_run:
            self._cursor = (int(x), int(y))
            return {"ok": True, "dry_run": True, "path_points": len(path)}

        for px, py, delay_ms in path[:-1]:
            res = self.bridge.inject_move(px, py, target_pid=self.target_pid)
            if not res.get("ok"):
                return {"ok": False, "status": res.get("status"), "error": res.get("error")}
            time.sleep(max(0.0, delay_ms / 1000.0))

        click_res = self.bridge.inject_click(int(x), int(y), target_pid=self.target_pid)
        if click_res.get("ok"):
            self._cursor = (int(x), int(y))
        return {"ok": bool(click_res.get("ok")), "status": click_res.get("status"), "error": click_res.get("error")}

    def type_text(self, text: str, use_wubi_ime: bool = False) -> dict[str, Any]:
        """Segment Chinese/English text and inject according to recorded typing rhythm."""
        kin = self.recorder.get_kinematics()
        segments = self.wubi.encode_segments(text, kin)
        total_chars = sum(len(steps) for _, steps in segments)
        if self.dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "injected_len": total_chars,
                "segments": [
                    {"kind": kind, "steps": [{"mode": s.mode, "char": s.char, "keys": s.keys} for s in steps]}
                    for kind, steps in segments
                ],
            }

        prev_ime: str | None = None
        try:
            for kind, steps in segments:
                if kind == "chinese" and use_wubi_ime:
                    sw = self.bridge.switch_ime_wubi()
                    if not sw.get("ok"):
                        return {"ok": False, "injected_len": 0, "error": f"IME switch failed: {sw.get('error')}"}
                    prev_ime = sw.get("previous_source_id")
                for step in steps:
                    if kind == "chinese" and use_wubi_ime and step.mode == "wubi":
                        # Wubi codes are ASCII keystrokes consumed by the active IME;
                        # they must NOT be injected as literal characters.
                        res = self.bridge.inject_type_ascii(step.keys, target_pid=self.target_pid)
                    else:
                        res = self.bridge.inject_type_unicode(step.char, target_pid=self.target_pid)
                    if not res.get("ok"):
                        return {"ok": False, "injected_len": 0, "error": res.get("error")}
                    time.sleep(max(0.0, step.delay_ms / 1000.0))
        finally:
            if prev_ime:
                self.bridge.restore_ime(prev_ime)

        return {"ok": True, "injected_len": total_chars}

    def wheel(self, delta_y: int = 1, delta_x: int = 0) -> dict[str, Any]:
        """Inject wheel notches; this is the high-level counterpart of mouse.wheel."""
        if self.dry_run:
            return {"ok": True, "dry_run": True, "delta_y": int(delta_y), "delta_x": int(delta_x)}
        res = self.bridge.inject_wheel(int(delta_y), int(delta_x), target_pid=self.target_pid)
        return {"ok": bool(res.get("ok")), "status": res.get("status"), "error": res.get("error")}

    def key_combo(self, keys: list[int]) -> dict[str, Any]:
        """Inject a sequence of virtual key codes."""
        if self.dry_run:
            return {"ok": True, "dry_run": True, "keys": list(keys)}
        for code in keys:
            res = self.bridge.inject_key_code(int(code), target_pid=self.target_pid)
            if not res.get("ok"):
                return {"ok": False, "status": res.get("status"), "error": res.get("error")}
        return {"ok": True}

    def wait(self, ms: int) -> dict[str, Any]:
        """Wait for specified milliseconds."""
        time.sleep(max(0.0, ms / 1000.0))
        return {"ok": True}

    def get_kinematics(self) -> dict[str, Any]:
        """Return current aggregated kinematics statistics (JSON-serializable)."""
        return self.recorder.get_kinematics().to_dict()

    def import_kinematics(self, path: str | Path) -> dict[str, Any]:
        """Import kinematics statistics JSON from disk."""
        try:
            self.recorder.import_kinematics(path)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
