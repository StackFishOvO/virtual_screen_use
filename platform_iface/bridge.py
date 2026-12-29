"""Runtime platform adapter bridge with capability probing and graceful degradation.

Design goals:
- Probes platform capabilities at runtime.
- Missing APIs, private symbols, or TCC permissions report
  `available | permission_required | blocked | unsupported` instead of failing compilation.
- macOS adapters are long-lived helper processes where state must persist
  (virtual display daemon, active CGEventTap intercept, global hotkey daemon).
- Every operation returns a payload carrying `ok`/`status`; nothing is faked when a
  capability, permission, or platform is unavailable.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import uuid

REPO_ROOT = Path(__file__).resolve().parent.parent
APPLE_BUILD = REPO_ROOT / "platform" / "apple" / "build"

# macOS virtual key codes (Carbon HIToolbox kVK_* values) used to resolve exit hotkeys.
_MAC_KEY_CODES: dict[str, int] = {
    "delete": 51, "backspace": 51, "return": 36, "enter": 36, "escape": 53, "esc": 53,
    "space": 49, "tab": 48,
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26,
    "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35,
    "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45,
    "m": 46, ".": 47, "`": 50,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100,
    "f9": 101, "f10": 109, "f11": 103, "f12": 111,
}


def parse_hotkey_spec(spec: str) -> dict[str, Any]:
    """Parse strings like ``Ctrl+Alt+Shift+Q`` / ``Shift+Delete`` into modifiers + key code."""
    tokens = [t.strip().lower() for t in spec.split("+") if t.strip()]
    if not tokens:
        raise ValueError(f"empty hotkey specification: {spec!r}")
    key_token = tokens[-1]
    if key_token not in _MAC_KEY_CODES:
        raise ValueError(f"unsupported hotkey key: {key_token!r} in {spec!r}")
    mods: list[str] = []
    for token in tokens[:-1]:
        if token in ("ctrl", "control"):
            norm = "ctrl"
        elif token in ("alt", "option"):
            norm = "alt"
        elif token == "shift":
            norm = "shift"
        elif token in ("cmd", "command", "meta", "win", "windows", "super"):
            norm = "cmd"
        else:
            raise ValueError(f"unsupported hotkey modifier: {token!r} in {spec!r}")
        if norm not in mods:
            mods.append(norm)
    return {
        "key": key_token,
        "key_code": _MAC_KEY_CODES[key_token],
        "modifiers": mods,
        "shift": "shift" in mods,
        "normalized": "+".join([*mods, key_token]),
    }


def _run_json(cmd: list[str], timeout: int = 15, env: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
        stdout = proc.stdout.strip()
        if stdout:
            try:
                data = json.loads(stdout.splitlines()[-1])
                data.setdefault("exit_code", proc.returncode)
                return data
            except json.JSONDecodeError:
                pass
        return {
            "ok": proc.returncode == 0,
            "status": "ok" if proc.returncode == 0 else "error",
            "exit_code": proc.returncode,
            "stdout": stdout,
            "stderr": proc.stderr.strip(),
            "error": proc.stderr.strip() or f"exit={proc.returncode}",
        }
    except FileNotFoundError:
        return {"ok": False, "status": "unsupported", "error": f"binary not found: {cmd[0]}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "status": "blocked", "error": f"timeout after {timeout}s"}


def _readline_timeout(stream: Any, timeout: float) -> str | None:
    """Read one line from a text pipe with a deadline; returns None on timeout/EOF."""
    if timeout <= 0:
        return None
    try:
        fd = stream.fileno()
    except Exception:
        return None
    ready, _, _ = select.select([fd], [], [], timeout)
    if not ready:
        return None
    line = stream.readline()
    return line if line else None


class PlatformBridge:
    """Thin runtime bridge to native display/input/IME/secure-exit helpers."""

    def __init__(
        self,
        platform_name: str | None = None,
        build_dir: str | Path | None = None,
        *,
        inject_backend: str = "sendinput",
        interception_dll_path: str = "",
        stealth_fallback: bool = False,
    ) -> None:
        self.platform_name = platform_name or sys.platform
        self.build_dir = Path(build_dir) if build_dir else APPLE_BUILD
        self.inject_backend = str(inject_backend or "sendinput").strip().lower()
        self.interception_dll_path = str(interception_dll_path or "").strip()
        self.stealth_fallback = bool(stealth_fallback)

        # Display daemon state
        self._display_proc: subprocess.Popen[str] | None = None
        self._display_lock = threading.RLock()
        self._display_has_vd = False

        # Intercept process state
        self._input_proc: subprocess.Popen[str] | None = None
        self._input_thread: threading.Thread | None = None
        self._input_lock = threading.RLock()

        # Hotkey daemon state
        self._hotkey_proc: subprocess.Popen[str] | None = None
        self._hotkey_thread: threading.Thread | None = None
        self._hotkey_lock = threading.RLock()

        # Windows adapters (lazy-imported only on win32 so macOS stays untouched)
        self._win_display: Any = None
        self._win_input: Any = None
        self._win_ime: Any = None
        self._win_hotkey: Any = None
        self._win_dxgi_cls: Any = None
        self._win_window_provider: Any = None
        if self.platform_name == "win32":
            import importlib.util

            win_init = REPO_ROOT / "platform" / "windows" / "__init__.py"
            spec = importlib.util.spec_from_file_location(
                "_vinput_win_platform",
                win_init,
                submodule_search_locations=[str(win_init.parent)],
            )
            if spec and spec.loader:
                win_mod = importlib.util.module_from_spec(spec)
                sys.modules["_vinput_win_platform"] = win_mod
                spec.loader.exec_module(win_mod)
                self._win_display = win_mod.WindowsDisplayAdapter()
                self._win_input = win_mod.create_windows_input_adapter(
                    self.inject_backend,
                    dll_path=self.interception_dll_path,
                    allow_fallback=self.stealth_fallback,
                )
                self._win_ime = win_mod.WindowsIMEAdapter()
                self._win_hotkey = win_mod.WindowsHotkeyAdapter()
                self._win_dxgi_cls = getattr(win_mod, "DxgiCapture", None)
                self._win_window_provider = getattr(win_mod, "foreground_window_info", None)

    # ------------------------------------------------------------------
    # Capability probing
    # ------------------------------------------------------------------
    def _bin(self, name: str) -> Path | None:
        p = self.build_dir / name
        return p if p.is_file() else None

    def probe_capabilities(self) -> dict[str, Any]:
        if self.platform_name == "win32" and self._win_display is not None:
            display_status = self._win_display.status()
            ime_status = self._win_ime.status() if self._win_ime is not None else {"ok": False, "status": "unsupported"}
            input_status = self._win_input.intercept_status()
            active_backend = getattr(self._win_input, "backend_name", "sendinput")
            if active_backend == "interception" and hasattr(self._win_input, "probe"):
                probe_res = self._win_input.probe()
                input_caps = {
                    "ok": bool(probe_res.get("ok")),
                    "status": probe_res.get("status", "unavailable"),
                    "backend": "win32_interception",
                    "dll_path": probe_res.get("dll_path"),
                    "error": probe_res.get("error"),
                    "intercept_backend": "win32_low_level_hooks",
                    "in_process": True,
                }
            else:
                input_caps = {
                    "ok": True,
                    "status": "available",
                    "backend": "win32_sendinput",
                    "intercept_backend": "win32_low_level_hooks",
                    "in_process": True,
                }
            return {
                "platform": "win32",
                "display": {
                    "ok": bool(display_status.get("ok")),
                    "status": "available" if display_status.get("ok") else display_status.get("status", "unavailable"),
                    "backend": "win32_gdi",
                    "mode": display_status.get("mode", "unknown"),
                    "is_virtual": bool(display_status.get("is_virtual", False)),
                    "ready": bool(display_status.get("ready", False)),
                    "vdd_pipe_available": bool(display_status.get("vdd_pipe_available", False)),
                    "vdd_detected": bool(display_status.get("vdd_detected", False)),
                    "note": display_status.get("note", ""),
                },
                "input": input_caps,
                "intercept": {
                    "ok": bool(input_status.get("ok", True)),
                    "status": "available",
                    "backend": "win32_low_level_hooks",
                    "active": bool(input_status.get("active")),
                    "in_process": True,
                },
                "ime": {
                    "ok": bool(ime_status.get("ok")),
                    "status": "available" if ime_status.get("ok") else ime_status.get("status", "unavailable"),
                    "backend": "win32_imm32",
                    "wubi_available": bool(ime_status.get("wubi_available", False)),
                },
                "hotkey": {"ok": True, "status": "available", "backend": "win32_register_hotkey", "in_process": True},
            }
        if self.platform_name != "darwin":
            return {
                "platform": self.platform_name,
                "display": {"ok": False, "status": "unsupported", "note": "use platform-specific adapter (IddCx / Xvfb)"},
                "input": {"ok": False, "status": "unsupported", "note": "use platform-specific adapter (SendInput / uinput)"},
                "ime": {"ok": False, "status": "unsupported", "note": "use platform-specific adapter (IMM / fcitx/ibus)"},
            }
        display_bin = self._bin("vscreen_display")
        input_bin = self._bin("vscreen_input")
        ime_bin = self._bin("vscreen_ime")
        return {
            "platform": "darwin",
            "display": _run_json([str(display_bin), "--probe"]) if display_bin else {"ok": False, "status": "unsupported", "error": "run scripts/build.sh"},
            "input": _run_json([str(input_bin), "--probe"]) if input_bin else {"ok": False, "status": "unsupported", "error": "run scripts/build.sh"},
            "ime": _run_json([str(ime_bin), "--status"]) if ime_bin else {"ok": False, "status": "unsupported", "error": "run scripts/build.sh"},
        }

    # ------------------------------------------------------------------
    # Display daemon
    # ------------------------------------------------------------------
    def _display_alive(self) -> bool:
        return self._display_proc is not None and self._display_proc.poll() is None

    def _ensure_display_daemon(self) -> dict[str, Any]:
        if self.platform_name != "darwin":
            return {"ok": False, "status": "unsupported", "error": f"display adapter not implemented on {self.platform_name}"}
        if self._display_alive():
            return {"ok": True, "status": "ok"}
        binary = self._bin("vscreen_display")
        if binary is None:
            return {"ok": False, "status": "unsupported", "error": "vscreen_display not built; run scripts/build.sh"}
        try:
            self._display_proc = subprocess.Popen(
                [str(binary), "--daemon"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            self._display_proc = None
            return {"ok": False, "status": "error", "error": str(exc)}
        self._display_has_vd = False
        return {"ok": True, "status": "ok"}

    def _display_request(self, payload: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
        with self._display_lock:
            started = self._ensure_display_daemon()
            if not started.get("ok"):
                return started
            proc = self._display_proc
            assert proc is not None and proc.stdin is not None and proc.stdout is not None
            req_id = f"d-{uuid.uuid4().hex[:10]}"
            body = dict(payload)
            body["id"] = req_id
            try:
                proc.stdin.write(json.dumps(body, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                self._reap_display_daemon()
                return {"ok": False, "status": "error", "error": f"display daemon write failed: {exc}"}
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"ok": False, "status": "blocked", "error": f"display daemon timeout after {timeout}s"}
                line = _readline_timeout(proc.stdout, remaining)
                if line is None:
                    if proc.poll() is not None:
                        self._reap_display_daemon()
                        return {"ok": False, "status": "error", "error": f"display daemon exited ({proc.returncode})"}
                    return {"ok": False, "status": "blocked", "error": "display daemon produced no response"}
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if data.get("id") == req_id:
                    data.setdefault("exit_code", 0 if data.get("ok") else 1)
                    return data

    def _reap_display_daemon(self) -> None:
        proc = self._display_proc
        self._display_proc = None
        self._display_has_vd = False
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass

    def display_create(
        self,
        width: int = 1920,
        height: int = 1080,
        refresh: int = 60,
        name: str = "VirtualScreen",
    ) -> dict[str, Any]:
        if self._win_display is not None:
            return self._win_display.create(width=width, height=height, refresh=refresh)
        res = self._display_request(
            {"cmd": "create", "width": int(width), "height": int(height), "refresh": float(refresh), "name": name},
            timeout=30.0,
        )
        if res.get("ok") and res.get("display_id"):
            self._display_has_vd = True
        return res

    def display_set_primary(self, display_id: int | None = None) -> dict[str, Any]:
        if self._win_display is not None:
            return self._win_display.set_primary(str(display_id) if display_id is not None else None)
        payload: dict[str, Any] = {"cmd": "set_primary"}
        if display_id is not None:
            payload["display_id"] = int(display_id)
        return self._display_request(payload, timeout=25.0)

    def display_restore_primary(self) -> dict[str, Any]:
        if self._win_display is not None:
            return self._win_display.restore_primary()
        if not self._display_alive():
            return {"ok": True, "status": "not_running", "is_primary": False, "baseline_restored": True}
        return self._display_request({"cmd": "restore_primary"}, timeout=20.0)

    def display_status(self) -> dict[str, Any]:
        if self._win_display is not None:
            return self._win_display.status()
        if self.platform_name != "darwin":
            return {"ok": False, "status": "unsupported", "error": f"display status not implemented on {self.platform_name}"}
        if self._display_alive():
            return self._display_request({"cmd": "status"}, timeout=10.0)
        binary = self._bin("vscreen_display")
        if binary is None:
            return {"ok": False, "status": "unsupported", "error": "vscreen_display not built; run scripts/build.sh"}
        return _run_json([str(binary), "--probe"])

    def display_release(self) -> dict[str, Any]:
        if self._win_display is not None:
            return self._win_display.destroy()
        if not self._display_alive():
            self._display_has_vd = False
            return {"ok": True, "status": "not_running", "released": False, "baseline_restored": True, "is_primary": False}
        res = self._display_request({"cmd": "release"}, timeout=20.0)
        if res.get("ok"):
            self._display_has_vd = False
        return res

    def display_daemon_pid(self) -> int | None:
        if self._win_display is not None:
            return os.getpid() if self._win_display.status().get("ready") else None
        proc = self._display_proc
        return proc.pid if proc is not None and proc.poll() is None else None

    def shutdown(self) -> None:
        """Stop all managed helper processes, restoring display state first."""
        self.intercept_stop()
        self.hotkey_stop()
        with self._display_lock:
            if self._win_display is not None:
                try:
                    self._win_display.destroy()
                except Exception:
                    pass
            if self._display_alive():
                try:
                    self._display_request({"cmd": "quit"}, timeout=8.0)
                except Exception:
                    pass
            self._reap_display_daemon()

    def capture_frame_png(
        self,
        use_virtual: bool = False,
        *,
        out_path: str | None = None,
        with_thumb: bool = False,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Capture a real frame through the persistent display daemon.

        Returns `png_bytes` (and optionally `thumb_bytes`, a 320x180 8-bit gray buffer).
        Never fabricates frame data; failures return ok=False with status.
        """
        if self._win_display is not None:
            return self._win_display.screenshot(out_path=out_path, with_thumb=with_thumb)
        if self.platform_name != "darwin":
            return {"ok": False, "status": "unsupported", "error": f"capture not implemented on {self.platform_name}"}
        cleanup: list[Path] = []
        if out_path:
            png_path = Path(out_path)
        else:
            tf = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
            tf.close()
            png_path = Path(tf.name)
            cleanup.append(png_path)
        thumb_path: Path | None = None
        if with_thumb:
            tf2 = tempfile.NamedTemporaryFile(suffix=".gray", delete=False)
            tf2.close()
            thumb_path = Path(tf2.name)
            cleanup.append(thumb_path)
        payload: dict[str, Any] = {
            "cmd": "capture",
            "display": "virtual" if use_virtual else "main",
            "path": str(png_path),
        }
        if thumb_path is not None:
            payload["thumb"] = str(thumb_path)
        res = self._display_request(payload, timeout=timeout)
        if res.get("ok"):
            if png_path.is_file():
                res["png_bytes"] = png_path.read_bytes()
            else:
                res = {"ok": False, "status": "error", "error": "capture reported ok but PNG file is missing"}
            if thumb_path is not None and thumb_path.is_file():
                res["thumb_bytes"] = thumb_path.read_bytes()
        for path in cleanup:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return res

    def create_video_capture(self) -> Any:
        """Return a direct video-capture backend (DXGI on Windows), or None."""
        if self.platform_name != "win32" or self._win_dxgi_cls is None:
            return None
        return self._win_dxgi_cls()

    def foreground_window_info(self) -> dict[str, Any]:
        """Return foreground title/process context without reading input content."""
        if self.platform_name == "win32" and self._win_window_provider is not None:
            return self._win_window_provider()
        return {
            "ok": False,
            "status": "unsupported",
            "error": f"foreground window context not implemented on {self.platform_name}",
        }

    # ------------------------------------------------------------------
    # Input injection
    # ------------------------------------------------------------------
    def _input_unsupported(self, op: str) -> dict[str, Any]:
        return {"ok": False, "status": "unsupported", "error": f"{op} not implemented on {self.platform_name}"}

    def _input_bin_or_error(self) -> tuple[Path | None, dict[str, Any] | None]:
        if self.platform_name != "darwin":
            return None, self._input_unsupported("input")
        binary = self._bin("vscreen_input")
        if binary is None:
            return None, {"ok": False, "status": "unsupported", "error": "vscreen_input not built; run scripts/build.sh"}
        return binary, None

    def mouse_position(self) -> dict[str, Any]:
        """Return the real global pointer position when the platform supports it."""
        if self._win_input is not None:
            return self._win_input.mouse_position()
        binary, err = self._input_bin_or_error()
        if err:
            return err
        return _run_json([str(binary), "--position"])

    def inject_move(self, x: int, y: int, target_pid: int | None = None) -> dict[str, Any]:
        if self._win_input is not None:
            blocked = self._win_input.check_target_pid(target_pid)
            if blocked:
                return blocked
            return self._win_input.mouse_move(x, y)
        binary, err = self._input_bin_or_error()
        if err:
            return err
        cmd = [str(binary), "--move", str(int(x)), str(int(y))]
        if target_pid is not None:
            cmd.extend(["--target-pid", str(int(target_pid))])
        return _run_json(cmd)

    def inject_move_path(
        self,
        points: list[tuple[float, float, float]] | list[list[float]],
        *,
        drag: bool = False,
        target_pid: int | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if self._win_input is not None:
            blocked = self._win_input.check_target_pid(target_pid)
            if blocked:
                return blocked
            if not points:
                return {"ok": False, "status": "error", "error": "mouse path is empty"}
            rows = [
                (float(row[0]), float(row[1]), float(row[2]) if len(row) > 2 else 0.0)
                for row in points
            ]
            res = self._win_input.mouse_move_path(rows, drag=drag)
            res["points"] = len(rows)
            return res
        binary, err = self._input_bin_or_error()
        if err:
            return err
        rows = [[float(p[0]), float(p[1]), float(p[2])] for p in points]
        if not rows:
            return {"ok": False, "status": "error", "error": "mouse path is empty"}
        tf = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        try:
            json.dump(rows, tf)
            tf.close()
            cmd = [str(binary), "--mouse-path-file", tf.name]
            if drag:
                cmd.append("--drag")
            if target_pid is not None:
                cmd.extend(["--target-pid", str(int(target_pid))])
            total_s = sum(max(0.0, r[2]) for r in rows) / 1000.0
            wait = timeout if timeout is not None else max(20.0, total_s + 30.0)
            res = _run_json(cmd, timeout=int(wait) + 1)
            res["points"] = len(rows)
            return res
        finally:
            Path(tf.name).unlink(missing_ok=True)

    def inject_click(
        self,
        x: int,
        y: int,
        target_pid: int | None = None,
        button: str = "left",
        restore_cursor: bool = False,
    ) -> dict[str, Any]:
        if self._win_input is not None:
            blocked = self._win_input.check_target_pid(target_pid)
            if blocked:
                return blocked
            return self._win_input.mouse_click(x, y, button=button)
        binary, err = self._input_bin_or_error()
        if err:
            return err
        cmd = [str(binary), "--click", str(int(x)), str(int(y))]
        if button not in ("left", "right"):
            return {"ok": False, "status": "error", "error": f"unsupported button: {button!r}"}
        if button != "left":
            cmd.extend(["--button", button])
        if target_pid is not None:
            cmd.extend(["--target-pid", str(int(target_pid))])
        if not restore_cursor:
            cmd.append("--no-restore")
        return _run_json(cmd)

    def inject_wheel(
        self,
        delta_y: int = 1,
        delta_x: int = 0,
        target_pid: int | None = None,
    ) -> dict[str, Any]:
        """Inject wheel notches (positive y = up/away, positive x = right)."""
        dy, dx = int(delta_y), int(delta_x)
        if dy == 0 and dx == 0:
            return {"ok": False, "status": "error", "error": "delta_y and delta_x cannot both be zero"}
        if self._win_input is not None:
            blocked = self._win_input.check_target_pid(target_pid)
            if blocked:
                return blocked
            return self._win_input.mouse_wheel(dy, dx)
        binary, err = self._input_bin_or_error()
        if err:
            return err
        cmd = [str(binary), "--wheel", str(dy)]
        if dx:
            cmd.extend(["--wheel-x", str(dx)])
        if target_pid is not None:
            cmd.extend(["--target-pid", str(int(target_pid))])
        return _run_json(cmd)

    def inject_type_unicode(self, text: str, target_pid: int | None = None) -> dict[str, Any]:
        if self._win_input is not None:
            blocked = self._win_input.check_target_pid(target_pid)
            if blocked:
                return blocked
            return self._win_input.type_text(text)
        binary, err = self._input_bin_or_error()
        if err:
            return err
        cmd = [str(binary), "--type-unicode", text]
        if target_pid is not None:
            cmd.extend(["--target-pid", str(int(target_pid))])
        timeout = int(max(15.0, len(text) * 0.15 + 10.0))
        return _run_json(cmd, timeout=timeout)

    def inject_type_ascii(
        self,
        text: str,
        *,
        delay_ms: float | None = None,
        target_pid: int | None = None,
    ) -> dict[str, Any]:
        if self._win_input is not None:
            blocked = self._win_input.check_target_pid(target_pid)
            if blocked:
                return blocked
            return self._win_input.type_ascii(text, delay_ms=delay_ms)
        binary, err = self._input_bin_or_error()
        if err:
            return err
        cmd = [str(binary), "--type-ascii", text]
        if delay_ms is not None:
            cmd.extend(["--delay-ms", str(float(delay_ms))])
        if target_pid is not None:
            cmd.extend(["--target-pid", str(int(target_pid))])
        total_s = len(text) * max(0.0, float(delay_ms or 20.0)) / 1000.0
        timeout = int(max(20.0, total_s + 20.0))
        return _run_json(cmd, timeout=timeout)

    def inject_combo(self, keys: list[str], target_pid: int | None = None) -> dict[str, Any]:
        if self._win_input is not None:
            blocked = self._win_input.check_target_pid(target_pid)
            if blocked:
                return blocked
            return self._win_input.key_combo(keys)
        binary, err = self._input_bin_or_error()
        if err:
            return err
        tokens = [str(k).strip() for k in keys if str(k).strip()]
        if not tokens:
            return {"ok": False, "status": "error", "error": "keys must not be empty"}
        cmd = [str(binary), "--combo", ",".join(tokens)]
        if target_pid is not None:
            cmd.extend(["--target-pid", str(int(target_pid))])
        return _run_json(cmd)

    def inject_key_code(
        self,
        code: int,
        down: bool | None = None,
        target_pid: int | None = None,
    ) -> dict[str, Any]:
        if self._win_input is not None:
            blocked = self._win_input.check_target_pid(target_pid)
            if blocked:
                return blocked
            return self._win_input.key_press(code, down=True if down is None else bool(down))
        binary, err = self._input_bin_or_error()
        if err:
            return err
        cmd = [str(binary), "--key-code", str(int(code))]
        if down is True:
            cmd.append("--down")
        elif down is False:
            cmd.append("--up")
        if target_pid is not None:
            cmd.extend(["--target-pid", str(int(target_pid))])
        return _run_json(cmd)

    # ------------------------------------------------------------------
    # IME (Apple Carbon TIS)
    # ------------------------------------------------------------------
    def ime_status(self) -> dict[str, Any]:
        if self._win_ime is not None:
            return self._win_ime.status()
        if self.platform_name != "darwin":
            return {"ok": False, "status": "unsupported", "error": f"IME status not implemented on {self.platform_name}"}
        binary = self._bin("vscreen_ime")
        if binary is None:
            return {"ok": False, "status": "unsupported", "error": "vscreen_ime not built; run scripts/build.sh"}
        return _run_json([str(binary), "--status"])

    def switch_ime_wubi(self) -> dict[str, Any]:
        if self._win_ime is not None:
            return self._win_ime.switch("wubi")
        if self.platform_name != "darwin":
            return {"ok": False, "status": "unsupported", "error": f"IME switch not implemented on {self.platform_name}"}
        binary = self._bin("vscreen_ime")
        if binary is None:
            return {"ok": False, "status": "unsupported", "error": "vscreen_ime not built; run scripts/build.sh"}
        return _run_json([str(binary), "--switch-wubi"])

    def restore_ime(self, source_id: str) -> dict[str, Any]:
        if self._win_ime is not None:
            return self._win_ime.switch(source_id)
        if self.platform_name != "darwin":
            return {"ok": False, "status": "unsupported", "error": f"IME restore not implemented on {self.platform_name}"}
        binary = self._bin("vscreen_ime")
        if binary is None:
            return {"ok": False, "status": "unsupported", "error": "vscreen_ime not built; run scripts/build.sh"}
        return _run_json([str(binary), "--restore", source_id])

    # ------------------------------------------------------------------
    # Active input interception
    # ------------------------------------------------------------------
    def intercept_start(
        self,
        mode: str,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_exit: Callable[[int | None], None] | None = None,
        hotkey_code: int = 51,
        hotkey_shift: bool = True,
        hotkey_spec: str | None = None,
    ) -> dict[str, Any]:
        if mode not in ("mouse", "keyboard", "both"):
            return {"ok": False, "status": "error", "error": f"invalid intercept mode: {mode}"}
        if self._win_input is not None:
            return self._win_input.intercept_on(
                mode,
                on_event=on_event,
                on_exit=on_exit,
                hotkey_spec=hotkey_spec,
                hotkey_code=hotkey_code,
                hotkey_shift=hotkey_shift,
            )
        binary, err = self._input_bin_or_error()
        if err:
            return err
        with self._input_lock:
            if self._input_proc is not None and self._input_proc.poll() is None:
                return {"ok": True, "status": "ok", "already_active": True, "pid": self._input_proc.pid, "mode": mode}
            cmd = [
                str(binary),
                "--intercept",
                "--mode", mode,
                "--hotkey-code", str(int(hotkey_code)),
                "--hotkey-shift", "1" if hotkey_shift else "0",
                "--parent-pid", str(os.getpid()),
            ]
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                )
            except OSError as exc:
                return {"ok": False, "status": "error", "error": str(exc)}
            self._input_proc = proc
            # Wait for the initial hello/error line from the helper.
            assert proc.stdout is not None
            first_line = _readline_timeout(proc.stdout, 5.0)
            if first_line is None:
                rc = proc.poll()
                self._reap_input_proc(force=True)
                return {"ok": False, "status": "blocked", "error": f"intercept helper produced no handshake (exit={rc})"}
            try:
                hello = json.loads(first_line)
            except json.JSONDecodeError:
                hello = {"ok": False, "status": "error", "error": f"invalid handshake: {first_line.strip()}"}
            if not hello.get("ok"):
                self._reap_input_proc(force=True)
                return hello

            def _reader() -> None:
                try:
                    for raw in proc.stdout:  # type: ignore[union-attr]
                        line = raw.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if on_event is not None:
                            try:
                                on_event(ev)
                            except Exception:
                                pass
                finally:
                    rc = proc.wait()
                    if on_exit is not None:
                        try:
                            on_exit(rc)
                        except Exception:
                            pass

            thread = threading.Thread(target=_reader, name="vscreen-intercept-reader", daemon=True)
            thread.start()
            self._input_thread = thread
            hello.setdefault("pid", proc.pid)
            hello["already_active"] = False
            return hello

    def _reap_input_proc(self, force: bool = False) -> None:
        proc = self._input_proc
        self._input_proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                if force:
                    proc.kill()
                else:
                    proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        thread = self._input_thread
        self._input_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def intercept_stop(self) -> dict[str, Any]:
        if self._win_input is not None:
            return self._win_input.intercept_off()
        with self._input_lock:
            proc = self._input_proc
            if proc is None or proc.poll() is not None:
                self._reap_input_proc(force=True)
                return {"ok": True, "status": "not_running", "was_active": False}
            pid = proc.pid
            # Escalate to SIGKILL if a stopped/stuck tap does not exit on SIGTERM.
            self._reap_input_proc(force=False)
            return {"ok": True, "status": "ok", "was_active": True, "pid": pid}

    def intercept_alive(self) -> bool:
        if self._win_input is not None:
            return bool(self._win_input.intercept_status().get("active"))
        proc = self._input_proc
        return proc is not None and proc.poll() is None

    def intercept_pid(self) -> int | None:
        if self._win_input is not None:
            # Windows hooks live in the kernel process; the kernel itself is the
            # kill target if the watchdog must forcibly release input.
            return os.getpid() if self._win_input.intercept_status().get("active") else None
        proc = self._input_proc
        return proc.pid if proc is not None and proc.poll() is None else None

    # ------------------------------------------------------------------
    # Secure exit: global hotkey daemon + independent password dialog
    # ------------------------------------------------------------------
    def prepare_auth_file(
        self,
        auth_file: str | Path,
        pin: str,
        *,
        hotkey: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Create (or replace) the AuthCore-compatible auth.json hash file.

        ``make_auth`` only stores a salted iterated hash; the plaintext PIN is never
        written. When ``hotkey`` is given, the stored hotkey spec is aligned with the
        kernel's configured exit hotkey (``make_auth`` hardcodes shift+delete).
        """
        if self.platform_name == "win32":
            path = Path(auth_file)
            if path.is_file() and not overwrite:
                return {"ok": True, "status": "ok", "created": False, "auth_file": str(path)}
            from security.password import make_password_config
            path.parent.mkdir(parents=True, exist_ok=True)
            cfg = make_password_config(pin)
            cfg.save(path)
            return {"ok": True, "status": "ok", "created": True, "auth_file": str(path)}
        if self.platform_name != "darwin":
            return {"ok": False, "status": "unsupported", "error": f"auth helper not implemented on {self.platform_name}"}
        path = Path(auth_file)
        if path.is_file() and not overwrite:
            return {"ok": True, "status": "ok", "created": False, "auth_file": str(path)}
        make_auth = self._bin("make_auth")
        if make_auth is None:
            return {"ok": False, "status": "unsupported", "error": "make_auth not built; run scripts/build.sh"}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
        env = dict(os.environ)
        env["VS_AUTH_FILE"] = str(tmp)
        res = _run_json([str(make_auth), pin], timeout=30, env=env)
        if not res.get("ok"):
            try:
                tmp.unlink()
            except OSError:
                pass
            return res
        try:
            data = json.loads(tmp.read_text(encoding="utf-8"))
            if hotkey:
                data["hotkey"] = hotkey.strip().lower()
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except (OSError, ValueError) as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            return {"ok": False, "status": "error", "error": f"failed to finalize auth file: {exc}"}
        res.update({"created": True, "replaced": bool(overwrite), "auth_file": str(path)})
        return res

    def hotkey_start(
        self,
        auth_file: str | Path,
        hotkey: str,
        *,
        on_line: Callable[[str], None] | None = None,
        dialog_timeout: float = 15.0,
    ) -> dict[str, Any]:
        if self._win_hotkey is not None:
            return self._win_hotkey.start(
                str(auth_file),
                hotkey,
                on_line=on_line,
                dialog_timeout=dialog_timeout,
            )
        if self.platform_name != "darwin":
            return {"ok": False, "status": "unsupported", "error": f"hotkey daemon not implemented on {self.platform_name}"}
        binary = self._bin("hotkey_daemon")
        if binary is None:
            return {"ok": False, "status": "unsupported", "error": "hotkey_daemon not built; run scripts/build.sh"}
        if not Path(auth_file).is_file():
            return {"ok": False, "status": "error", "error": f"auth file missing: {auth_file}"}
        with self._hotkey_lock:
            if self._hotkey_proc is not None and self._hotkey_proc.poll() is None:
                return {"ok": True, "status": "ok", "already_active": True, "pid": self._hotkey_proc.pid}
            env = dict(os.environ)
            env["VS_AUTH_FILE"] = str(auth_file)
            cmd = [
                str(binary),
                "--hotkey", hotkey,
                "--dialog-timeout", str(float(dialog_timeout)),
            ]
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                    env=env,
                    start_new_session=True,
                )
            except OSError as exc:
                return {"ok": False, "status": "error", "error": str(exc)}
            self._hotkey_proc = proc
            assert proc.stdout is not None
            first_line = _readline_timeout(proc.stdout, 5.0)
            if first_line is None:
                rc = proc.poll()
                self._reap_hotkey_proc(force=True)
                return {"ok": False, "status": "error", "error": f"hotkey daemon produced no startup line (exit={rc})"}
            # Emit initial lines through the callback then stream the rest.
            initial_lines = [first_line.rstrip("\n")]
            # Read until HOTKEY_REGISTERED / failure to make registration synchronous.
            deadline = time.monotonic() + 6.0
            registered = False
            while time.monotonic() < deadline:
                joined = "\n".join(initial_lines)
                if "HOTKEY_REGISTERED" in joined:
                    registered = True
                    break
                if "HOTKEY_REGISTER_FAILED" in joined:
                    break
                remaining = deadline - time.monotonic()
                line = _readline_timeout(proc.stdout, remaining)
                if line is None:
                    break
                initial_lines.append(line.rstrip("\n"))
            if not registered:
                detail = " | ".join(initial_lines[-3:])
                self._reap_hotkey_proc(force=True)
                return {"ok": False, "status": "error", "error": f"hotkey registration failed: {detail}"}

            def _reader() -> None:
                try:
                    for ln in initial_lines:
                        if on_line is not None:
                            try:
                                on_line(ln)
                            except Exception:
                                pass
                    for raw in proc.stdout:  # type: ignore[union-attr]
                        line = raw.rstrip("\n")
                        if not line:
                            continue
                        if on_line is not None:
                            try:
                                on_line(line)
                            except Exception:
                                pass
                finally:
                    proc.wait()
                    if on_line is not None:
                        try:
                            on_line(f"HOTKEY_DAEMON_EXIT code={proc.returncode}")
                        except Exception:
                            pass

            thread = threading.Thread(target=_reader, name="vscreen-hotkey-reader", daemon=True)
            thread.start()
            self._hotkey_thread = thread
            return {"ok": True, "status": "ok", "pid": proc.pid, "hotkey": hotkey, "registered": True}

    def _reap_hotkey_proc(self, force: bool = False) -> None:
        proc = self._hotkey_proc
        self._hotkey_proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                sig = signal.SIGKILL if force else signal.SIGTERM
                os.killpg(proc.pid, sig)
            except Exception:
                try:
                    if force:
                        proc.kill()
                    else:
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
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        thread = self._hotkey_thread
        self._hotkey_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def hotkey_stop(self) -> dict[str, Any]:
        if self._win_hotkey is not None:
            return self._win_hotkey.stop()
        with self._hotkey_lock:
            proc = self._hotkey_proc
            if proc is None or proc.poll() is not None:
                self._reap_hotkey_proc(force=True)
                return {"ok": True, "status": "not_running", "was_active": False}
            pid = proc.pid
            self._reap_hotkey_proc(force=False)
            return {"ok": True, "status": "ok", "was_active": True, "pid": pid}

    def hotkey_alive(self) -> bool:
        if self._win_hotkey is not None:
            return bool(self._win_hotkey.status().get("active"))
        proc = self._hotkey_proc
        return proc is not None and proc.poll() is None

    def hotkey_pid(self) -> int | None:
        if self._win_hotkey is not None:
            # In-process hotkey handling: the kernel process holds the registration.
            return os.getpid() if self._win_hotkey.status().get("active") else None
        proc = self._hotkey_proc
        return proc.pid if proc is not None and proc.poll() is None else None
