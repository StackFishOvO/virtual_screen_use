"""Independent watchdog process.

Monitors the kernel-published state file every interval. If the input-intercept
helper is stuck (no heartbeat) AND the exit hotkey daemon is unresponsive
(no heartbeat) for longer than the timeout, it forcibly unloads the hook by
killing the helper process (destroying its CGEventTap, which immediately restores
physical input), unregisters the hotkey helper, and terminates the display
helper so the OS restores the original display arrangement.

Also cleans up leftover helpers if the kernel daemon itself died.

Run as:
    python3 -m core.watchdog --state <state.json> --log <watchdog.log> \
        --interval 1.0 --timeout 8.0
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import sys
import time
from typing import Any

_STOP = False


def _handle_signal(signum: int, frame: Any) -> None:
    _ = (signum, frame)
    global _STOP
    _STOP = True


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 1:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        STILL_ACTIVE = 259
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _kill_pid(pid: int | None, *, group: bool = False) -> dict[str, Any]:
    """Terminate pid (SIGKILL on POSIX, TerminateProcess/SIGTERM on Windows). Returns outcome."""
    if not pid or pid <= 1 or not _pid_alive(pid):
        return {"pid": pid, "killed": False, "detail": "not_alive"}
    if pid == os.getpid():
        return {"pid": pid, "killed": False, "detail": "self"}
    if sys.platform == "win32":
        try:
            os.kill(int(pid), signal.SIGTERM)
            return {"pid": pid, "killed": True, "detail": "win32:SIGTERM"}
        except OSError as exc:
            return {"pid": pid, "killed": False, "detail": f"win32_kill_failed:{exc}"}
    details: list[str] = []
    if group:
        try:
            os.killpg(int(pid), signal.SIGKILL)
            details.append("killpg:SIGKILL")
        except OSError as exc:
            details.append(f"killpg_failed:{exc}")
    if _pid_alive(pid):
        try:
            os.kill(int(pid), signal.SIGKILL)
            details.append("SIGKILL")
        except OSError as exc:
            details.append(f"kill_failed:{exc}")
    return {"pid": pid, "killed": not _pid_alive(pid), "detail": ",".join(details) or "sent"}


def _terminate_display(pid: int | None) -> dict[str, Any]:
    """SIGTERM lets vscreen_display restore baseline display origins before exiting."""
    if not pid or pid <= 1 or not _pid_alive(pid):
        return {"pid": pid, "terminated": False, "detail": "not_alive"}
    try:
        os.kill(int(pid), signal.SIGTERM)
    except OSError as exc:
        return {"pid": pid, "terminated": False, "detail": str(exc)}
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return {"pid": pid, "terminated": True, "detail": "SIGTERM restored and exited"}
        time.sleep(0.05)
    res = _kill_pid(pid)
    res["terminated"] = True
    res["detail"] = f"escalated: {res.get('detail')}"
    return res


def _log(log_path: Path | None, event: dict[str, Any]) -> None:
    line = json.dumps(event, ensure_ascii=False)
    print(line, flush=True)
    if log_path is None:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _read_state(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def evaluate_state(
    state: dict[str, Any],
    *,
    now: float,
    timeout: float,
) -> dict[str, Any]:
    """Pure decision function: decides whether the watchdog must force-recover.

    Returns {"force": bool, "reason": str, "targets": {...}}.
    """
    daemon_pid = state.get("daemon_pid")
    intercept_active = bool(state.get("intercept_active"))
    hook_pid = state.get("hook_pid")
    hotkey_pid = state.get("hotkey_pid")
    display_pid = state.get("display_pid")

    if not _pid_alive(daemon_pid):
        if intercept_active or _pid_alive(hook_pid) or _pid_alive(hotkey_pid) or _pid_alive(display_pid):
            return {
                "force": True,
                "reason": "daemon_dead",
                "targets": {"hook_pid": hook_pid, "hotkey_pid": hotkey_pid, "display_pid": display_pid},
            }
        return {"force": False, "reason": "daemon_not_running", "targets": {}}

    if not intercept_active:
        return {"force": False, "reason": "intercept_inactive", "targets": {}}

    hook_hb = float(state.get("hook_heartbeat") or 0.0)
    hotkey_hb = float(state.get("hotkey_heartbeat") or 0.0) if hotkey_pid else 0.0
    last_responsive = max(hook_hb, hotkey_hb)
    if last_responsive <= 0.0:
        # No heartbeat ever observed: use the state file's updated_at if present.
        last_responsive = float(state.get("updated_at") or 0.0)
    stale_for = now - last_responsive
    if stale_for <= timeout:
        return {
            "force": False,
            "reason": "heartbeats_fresh",
            "stale_for": round(stale_for, 2),
            "targets": {},
        }
    return {
        "force": True,
        "reason": "hook_and_hotkey_unresponsive",
        "stale_for": round(stale_for, 2),
        "targets": {"hook_pid": hook_pid, "hotkey_pid": hotkey_pid, "display_pid": display_pid},
    }


def force_recover(
    state_path: Path,
    log_path: Path | None,
    decision: dict[str, Any],
    *,
    state: dict[str, Any],
) -> dict[str, Any]:
    targets = decision.get("targets") or {}
    actions: dict[str, Any] = {}
    hook_pid = targets.get("hook_pid")
    if hook_pid:
        actions["hook"] = _kill_pid(hook_pid)
    hotkey_pid = targets.get("hotkey_pid")
    if hotkey_pid:
        actions["hotkey"] = _kill_pid(hotkey_pid, group=True)
    # Restore physical display before/independently of hook teardown.
    display_pid = targets.get("display_pid")
    if display_pid and decision.get("reason") == "hook_and_hotkey_unresponsive":
        actions["display"] = _terminate_display(display_pid)
    elif display_pid and decision.get("reason") == "daemon_dead":
        actions["display"] = _terminate_display(display_pid)

    event = {
        "ts": round(time.time(), 3),
        "iso": datetime.now(timezone.utc).isoformat(),
        "kind": "watchdog_forced",
        "reason": decision.get("reason"),
        "stale_for": decision.get("stale_for"),
        "actions": actions,
    }
    _log(log_path, event)
    marker = Path(str(state_path) + ".forced")
    try:
        marker.write_text(json.dumps(event, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError:
        pass
    # Update the shared state so the next loop iteration does not re-fire.
    try:
        updated = dict(state)
        updated["intercept_active"] = False
        updated["hook_pid"] = None
        updated["hotkey_pid"] = None
        updated["watchdog_forced_ts"] = event["ts"]
        updated["updated_at"] = time.time()
        tmp = Path(str(state_path) + ".wd.tmp")
        tmp.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, state_path)
    except OSError:
        pass
    return event


def run_watchdog(state_path: str, log_path: str | None, interval: float, timeout: float) -> int:
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    state_file = Path(state_path)
    log_file = Path(log_path) if log_path else None
    last_forced = 0.0
    _log(log_file, {"ts": round(time.time(), 3), "kind": "watchdog_started", "state": str(state_file), "interval": interval, "timeout": timeout})
    while not _STOP:
        now = time.time()
        state = _read_state(state_file)
        if state is not None and (now - last_forced) > 2.0:
            decision = evaluate_state(state, now=now, timeout=timeout)
            if decision.get("reason") == "daemon_not_running":
                # Kernel is gone and no helper remains; nothing left to guard.
                break
            if decision.get("force"):
                force_recover(state_file, log_file, decision, state=state)
                last_forced = time.time()
                if decision.get("reason") == "daemon_dead":
                    # Nothing left to guard once the kernel is gone and helpers are cleaned.
                    break
        deadline = time.monotonic() + interval
        while not _STOP and time.monotonic() < deadline:
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
    _log(log_file, {"ts": round(time.time(), 3), "kind": "watchdog_stopped"})
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="vinput-agent independent watchdog")
    ap.add_argument("--state", required=True, help="State JSON file written by the kernel heartbeat")
    ap.add_argument("--log", default=None, help="Append watchdog events to this JSONL log")
    ap.add_argument("--interval", type=float, default=1.0, help="Check interval in seconds")
    ap.add_argument("--timeout", type=float, default=8.0, help="Unresponsive threshold in seconds")
    args = ap.parse_args(argv)
    return run_watchdog(args.state, args.log, max(0.1, args.interval), max(0.5, args.timeout))


if __name__ == "__main__":
    sys.exit(main())
