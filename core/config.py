"""Zero-dependency configuration loader."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

if sys.platform == "win32":
    DEFAULT_SOCKET_PATH = r"\\.\pipe\vinput-agent"
    DEFAULT_TOKEN_DIR = str(Path(tempfile.gettempdir()) / "vinput-agent-tokens")
else:
    DEFAULT_SOCKET_PATH = "/tmp/vinput-agent.sock"
    DEFAULT_TOKEN_DIR = "/tmp/vinput-agent-tokens"


@dataclass
class AgentConfig:
    socket_path: str = DEFAULT_SOCKET_PATH
    token_dir: str = DEFAULT_TOKEN_DIR
    fingerprint_tolerance: int = 1
    skip_fingerprint_check: bool = False
    baseline_path: str = "baseline.json"
    auth_file: str = ""
    exit_hotkey: str = "Shift+Delete"
    face_verify_enabled: bool = False
    virtual_width: int = 1920
    virtual_height: int = 1080
    refresh: int = 60
    recording_mode: str = "time"
    buffer_frames: int = 30
    buffer_width: int = 1280
    buffer_height: int = 720
    kinematics_autosave: bool = True
    # Mouse motion profile.  "instant" is intended for deterministic tests;
    # "human" moves the pointer in multiple frames for click/drag too.
    mouse_motion_mode: str = "human"
    mouse_speed_px_per_sec: float = 0.0
    mouse_min_duration_ms: float = 80.0
    mouse_max_duration_ms: float = 4000.0
    mouse_steps_per_second: float = 60.0
    intercept_on_start: bool = True
    inject_backend: str = "sendinput"  # sendinput (default) | interception (manual opt-in)
    interception_dll_path: str = ""
    stealth_fallback: bool = False
    ocr_engine: str = "auto"
    ocr_confidence_threshold: float = 0.60
    sample_rate_hz: int = 2
    frame_diff_threshold: float = 0.05
    max_interval_ms: int = 5000
    vision_mode: str = "roi_diff"  # text_only | roi_diff | full_keyframe | stream_15fps
    roi_diff_enabled: bool = True
    stream_fps: int = 15
    multimodal_fallback_on_error: bool = True
    micro_model_enabled: bool = False
    mcp_transport: str = "stdio"
    mcp_sse_port: int = 8765
    gui_port: int = 8766
    dry_run: bool = True
    # Lifecycle / watchdog
    state_path: str = ""
    log_path: str = ""
    watchdog_enabled: bool = True
    watchdog_interval: float = 1.0
    watchdog_timeout: float = 8.0
    dialog_timeout: float = 15.0
    # GUI-editable settings
    config_path: str = ""
    ocr_languages: list[str] = field(default_factory=lambda: ["chi_sim", "eng"])
    rate_limit_qps: float = 0.0  # 0 = unlimited; applies to script/mcp roles
    url_whitelist: list[str] = field(default_factory=lambda: ["localhost", "127.0.0.1", "example.com"])
    script_allowed_methods: list[str] = field(
        default_factory=lambda: [
            "mouse.*",
            "key.*",
            "ime.*",
            "screen.*",
            "ocr.*",
            "rag.query",
            "macro.*",
            "kinematics.get",
            "kinematics.import",
            "kinematics.export",
            "display.status",
            "input.status",
            "system.wait",
            "system.status",
        ]
    )


def _parse_scalar(val: str) -> Any:
    val = val.strip()
    if val.lower() == "true":
        return True
    if val.lower() == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            inner = val[1:-1].strip()
            if not inner:
                return []
            return [item.strip().strip("\"'") for item in inner.split(",")]
    if val.startswith('"') and val.endswith('"'):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val[1:-1]
    if val.startswith("'") and val.endswith("'"):
        return val[1:-1].replace("''", "'")
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return val


def _parse_simple_yaml(text: str) -> dict[str, dict[str, Any]]:
    """Minimal parser for two-level section: key: value YAML (no PyYAML required)."""
    data: dict[str, dict[str, Any]] = {}
    section: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line.startswith(" ") and line.endswith(":"):
            section = line[:-1].strip()
            data.setdefault(section, {})
            continue
        if ":" in line:
            key, val = line.split(":", 1)
            key = key.strip()
            parsed = _parse_scalar(val)
            if section is None:
                data.setdefault("_root", {})[key] = parsed
            else:
                data.setdefault(section, {})[key] = parsed
    return data


def load_config(path: str | Path | None = None) -> AgentConfig:
    cfg = AgentConfig()
    if path is None:
        return cfg
    p = Path(path)
    if not p.is_file():
        return cfg
    text = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".json":
        parsed = json.loads(text)
        root = parsed if isinstance(parsed, dict) else {}
    else:
        parsed = _parse_simple_yaml(text)
        root = parsed.get("_root", {})
    if not isinstance(parsed, dict):
        return cfg

    sec = parsed.get("security", {})
    disp = parsed.get("display", {})
    rec = parsed.get("recording", {})
    inp = parsed.get("input", {})
    mouse = parsed.get("mouse", {})
    ocr = parsed.get("ocr", {})
    kf = parsed.get("keyframe", {})
    mm = parsed.get("micro_model", {})
    mcp = parsed.get("mcp", {})
    scr = parsed.get("script", {})
    ipc = parsed.get("ipc", {})
    runtime = parsed.get("runtime", {})
    wd = parsed.get("watchdog", {})

    cfg.dry_run = bool(root.get("dry_run", cfg.dry_run))
    cfg.socket_path = str(ipc.get("socket_path", cfg.socket_path))
    cfg.token_dir = str(ipc.get("token_dir", cfg.token_dir))
    cfg.fingerprint_tolerance = int(sec.get("fingerprint_tolerance", cfg.fingerprint_tolerance))
    cfg.skip_fingerprint_check = bool(sec.get("skip_fingerprint_check", cfg.skip_fingerprint_check))
    cfg.baseline_path = str(sec.get("baseline_path", cfg.baseline_path))
    cfg.auth_file = str(sec.get("auth_file", cfg.auth_file))
    cfg.exit_hotkey = str(sec.get("exit_hotkey", cfg.exit_hotkey))
    cfg.face_verify_enabled = bool(sec.get("face_verify_enabled", cfg.face_verify_enabled))
    cfg.virtual_width = int(disp.get("virtual_width", cfg.virtual_width))
    cfg.virtual_height = int(disp.get("virtual_height", cfg.virtual_height))
    cfg.refresh = int(disp.get("refresh", cfg.refresh))
    cfg.recording_mode = str(rec.get("mode", cfg.recording_mode))
    cfg.buffer_frames = int(rec.get("buffer_frames", cfg.buffer_frames))
    cfg.buffer_width = int(rec.get("buffer_width", cfg.buffer_width))
    cfg.buffer_height = int(rec.get("buffer_height", cfg.buffer_height))
    cfg.kinematics_autosave = bool(rec.get("kinematics_autosave", cfg.kinematics_autosave))
    motion_mode = str(mouse.get("motion_mode", cfg.mouse_motion_mode))
    if motion_mode in ("human", "instant"):
        cfg.mouse_motion_mode = motion_mode
    cfg.mouse_speed_px_per_sec = max(0.0, float(mouse.get("speed_px_per_sec", cfg.mouse_speed_px_per_sec)))
    cfg.mouse_min_duration_ms = max(0.0, float(mouse.get("min_duration_ms", cfg.mouse_min_duration_ms)))
    cfg.mouse_max_duration_ms = max(
        cfg.mouse_min_duration_ms,
        float(mouse.get("max_duration_ms", cfg.mouse_max_duration_ms)),
    )
    cfg.mouse_steps_per_second = max(0.0, float(mouse.get("steps_per_second", cfg.mouse_steps_per_second)))
    cfg.intercept_on_start = bool(inp.get("intercept_on_start", cfg.intercept_on_start))
    backend = str(inp.get("inject_backend", cfg.inject_backend)).strip().lower()
    if backend in ("sendinput", "interception", "stealth", "default"):
        cfg.inject_backend = "interception" if backend == "stealth" else ("sendinput" if backend == "default" else backend)
    cfg.interception_dll_path = str(inp.get("interception_dll_path", cfg.interception_dll_path))
    cfg.stealth_fallback = bool(inp.get("stealth_fallback", cfg.stealth_fallback))
    cfg.ocr_engine = str(ocr.get("engine", cfg.ocr_engine))
    thr = float(ocr.get("confidence_threshold", cfg.ocr_confidence_threshold))
    cfg.ocr_confidence_threshold = thr / 100.0 if thr > 1.0 else thr
    cfg.sample_rate_hz = int(kf.get("sample_rate_hz", cfg.sample_rate_hz))
    cfg.frame_diff_threshold = float(kf.get("frame_diff_threshold", cfg.frame_diff_threshold))
    cfg.max_interval_ms = int(kf.get("max_interval_ms", cfg.max_interval_ms))
    cfg.vision_mode = str(kf.get("vision_mode", cfg.vision_mode))
    cfg.roi_diff_enabled = bool(kf.get("roi_diff_enabled", cfg.roi_diff_enabled))
    cfg.stream_fps = int(kf.get("stream_fps", cfg.stream_fps))
    cfg.multimodal_fallback_on_error = bool(kf.get("multimodal_fallback_on_error", cfg.multimodal_fallback_on_error))
    cfg.micro_model_enabled = bool(mm.get("enabled", cfg.micro_model_enabled))
    cfg.mcp_transport = str(mcp.get("transport", cfg.mcp_transport))
    cfg.mcp_sse_port = int(mcp.get("sse_port", cfg.mcp_sse_port))
    if isinstance(scr.get("allowed_methods"), list):
        cfg.script_allowed_methods = [str(m) for m in scr["allowed_methods"]]
    cfg.state_path = str(runtime.get("state_path", cfg.state_path))
    cfg.log_path = str(runtime.get("log_path", cfg.log_path))
    cfg.dialog_timeout = float(runtime.get("dialog_timeout", cfg.dialog_timeout))
    cfg.watchdog_enabled = bool(wd.get("enabled", cfg.watchdog_enabled))
    cfg.watchdog_interval = float(wd.get("interval_seconds", cfg.watchdog_interval))
    cfg.watchdog_timeout = float(wd.get("unresponsive_timeout_seconds", cfg.watchdog_timeout))
    if isinstance(ocr.get("languages"), list):
        cfg.ocr_languages = [str(x) for x in ocr["languages"]]
    rl = parsed.get("rate_limit", {})
    cfg.rate_limit_qps = float(rl.get("qps", sec.get("rate_limit_qps", cfg.rate_limit_qps)))
    wl = parsed.get("whitelist", {})
    if isinstance(wl.get("domains"), list):
        cfg.url_whitelist = [str(x) for x in wl["domains"]]
    cfg.config_path = str(p)
    return cfg


def _yaml_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, (list, dict)):
        return json.dumps(val, ensure_ascii=False)
    return json.dumps(str(val), ensure_ascii=False)


def config_to_dict(cfg: AgentConfig) -> dict[str, Any]:
    """Serialize the config.yaml structure."""
    return {
        "dry_run": cfg.dry_run,
        "security": {
            "fingerprint_tolerance": cfg.fingerprint_tolerance,
            "baseline_path": cfg.baseline_path,
            "auth_file": cfg.auth_file,
            "exit_hotkey": cfg.exit_hotkey,
            "face_verify_enabled": cfg.face_verify_enabled,
            "rate_limit_qps": cfg.rate_limit_qps,
        },
        "display": {
            "virtual_width": cfg.virtual_width,
            "virtual_height": cfg.virtual_height,
            "refresh": cfg.refresh,
        },
        "recording": {
            "mode": cfg.recording_mode,
            "buffer_frames": cfg.buffer_frames,
            "buffer_width": cfg.buffer_width,
            "buffer_height": cfg.buffer_height,
            "kinematics_autosave": cfg.kinematics_autosave,
        },
        "input": {
            "intercept_on_start": cfg.intercept_on_start,
            "inject_backend": cfg.inject_backend,
            "interception_dll_path": cfg.interception_dll_path,
            "stealth_fallback": cfg.stealth_fallback,
        },
        "mouse": {
            "motion_mode": cfg.mouse_motion_mode,
            "speed_px_per_sec": cfg.mouse_speed_px_per_sec,
            "min_duration_ms": cfg.mouse_min_duration_ms,
            "max_duration_ms": cfg.mouse_max_duration_ms,
            "steps_per_second": cfg.mouse_steps_per_second,
        },
        "ocr": {
            "engine": cfg.ocr_engine,
            "languages": list(cfg.ocr_languages),
            "confidence_threshold": cfg.ocr_confidence_threshold,
        },
        "keyframe": {
            "sample_rate_hz": cfg.sample_rate_hz,
            "frame_diff_threshold": cfg.frame_diff_threshold,
            "max_interval_ms": cfg.max_interval_ms,
            "vision_mode": cfg.vision_mode,
            "roi_diff_enabled": cfg.roi_diff_enabled,
            "stream_fps": cfg.stream_fps,
            "multimodal_fallback_on_error": cfg.multimodal_fallback_on_error,
        },
        "micro_model": {"enabled": cfg.micro_model_enabled},
        "mcp": {
            "transport": cfg.mcp_transport,
            "sse_port": cfg.mcp_sse_port,
        },
        "script": {"allowed_methods": list(cfg.script_allowed_methods)},
        "ipc": {"socket_path": cfg.socket_path, "token_dir": cfg.token_dir},
        "runtime": {
            "state_path": cfg.state_path,
            "log_path": cfg.log_path,
            "dialog_timeout": cfg.dialog_timeout,
        },
        "watchdog": {
            "enabled": cfg.watchdog_enabled,
            "interval_seconds": cfg.watchdog_interval,
            "unresponsive_timeout_seconds": cfg.watchdog_timeout,
        },
        "rate_limit": {"qps": cfg.rate_limit_qps},
        "whitelist": {"domains": list(cfg.url_whitelist)},
    }


def save_config(cfg: AgentConfig, path: str | Path) -> Path:
    """Persist config to JSON or two-level YAML (GUI-editable)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = config_to_dict(cfg)
    if p.suffix.lower() == ".json":
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return p
    lines: list[str] = []
    for key, val in data.items():
        if isinstance(val, dict):
            lines.append(f"{key}:")
            for sub, sval in val.items():
                lines.append(f"  {sub}: {_yaml_scalar(sval)}")
        else:
            lines.append(f"{key}: {_yaml_scalar(val)}")
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p
