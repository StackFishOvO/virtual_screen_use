"""Native configuration control panel for the vinput-agent GUI role.

The panel is a plain Tk Toplevel that talks to the running daemon through the
same GUI-role IPC as the rest of the tray process.  All configuration changes
go through ``config.get`` / ``config.update``; the panel never edits the YAML
file directly, so validation and persistence stay consistent for every client.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable

try:  # tkinter is optional so headless imports still work
    import tkinter as tk
    from tkinter import messagebox, ttk
except Exception:  # pragma: no cover - platform dependent
    tk = None  # type: ignore[assignment]
    ttk = None  # type: ignore[assignment]
    messagebox = None  # type: ignore[assignment]

from entrypoints.gui.icon_assets import apply_window_icon, default_icon_path


FONT = "Microsoft YaHei UI" if sys.platform == "win32" else "TkDefaultFont"
BG = "#0f172a"
PANEL = "#111827"
CARD = "#1e293b"
BORDER = "#334155"
FG = "#f8fafc"
MUTED = "#cbd5e1"
DIM = "#94a3b8"
ACCENT = "#2563eb"
ACCENT_ACTIVE = "#1d4ed8"
DANGER = "#7f1d1d"
SUCCESS = "#34d399"
WARN = "#fbbf24"
ERROR = "#f87171"


@dataclass(frozen=True)
class FieldSpec:
    key: str
    group: str
    path: tuple[str, ...]
    kind: str  # "str" | "int" | "float" | "bool" | "list" | "choice"
    label: str
    choices: tuple[str, ...] = ()
    hint: str = ""
    restart: str = ""


FIELD_GROUPS = ("录制与视觉", "显示", "鼠标与输入", "安全")

FIELD_SPECS: tuple[FieldSpec, ...] = (
    FieldSpec(
        key="recording_mode",
        group="录制与视觉",
        path=("recording", "mode"),
        kind="choice",
        choices=("time", "event"),
        label="录制模式",
        hint="time=按时间采样 / event=事件驱动",
    ),
    FieldSpec(
        key="buffer_frames",
        group="录制与视觉",
        path=("recording", "buffer_frames"),
        kind="int",
        label="录制缓冲帧数",
        hint="1–120",
        restart="重启 daemon",
    ),
    FieldSpec(
        key="buffer_width",
        group="录制与视觉",
        path=("recording", "buffer_width"),
        kind="int",
        label="录制缓冲宽度",
        hint="160–3840",
        restart="重启 daemon",
    ),
    FieldSpec(
        key="buffer_height",
        group="录制与视觉",
        path=("recording", "buffer_height"),
        kind="int",
        label="录制缓冲高度",
        hint="120–2160",
        restart="重启 daemon",
    ),
    FieldSpec(
        key="stream_fps",
        group="录制与视觉",
        path=("keyframe", "stream_fps"),
        kind="int",
        label="视频流帧率 (fps)",
        hint="1–60",
        restart="重启 daemon",
    ),
    FieldSpec(
        key="sample_rate_hz",
        group="录制与视觉",
        path=("keyframe", "sample_rate_hz"),
        kind="int",
        label="关键帧采样率 (Hz)",
        hint="1–30",
    ),
    FieldSpec(
        key="frame_diff_threshold",
        group="录制与视觉",
        path=("keyframe", "frame_diff_threshold"),
        kind="float",
        label="画面差异阈值",
        hint="0–1",
    ),
    FieldSpec(
        key="max_interval_ms",
        group="录制与视觉",
        path=("keyframe", "max_interval_ms"),
        kind="int",
        label="最大关键帧间隔 (ms)",
        hint="≥100",
    ),
    FieldSpec(
        key="ocr_engine",
        group="录制与视觉",
        path=("ocr", "engine"),
        kind="str",
        label="OCR 引擎",
        hint="auto / winrt / tesseract",
    ),
    FieldSpec(
        key="ocr_languages",
        group="录制与视觉",
        path=("ocr", "languages"),
        kind="list",
        label="OCR 语言",
        hint="逗号分隔，例如 chi_sim, eng",
    ),
    FieldSpec(
        key="ocr_confidence_threshold",
        group="录制与视觉",
        path=("ocr", "confidence_threshold"),
        kind="float",
        label="OCR 置信阈值",
        hint="0–1",
    ),
    FieldSpec(
        key="micro_model_enabled",
        group="录制与视觉",
        path=("micro_model", "enabled"),
        kind="bool",
        label="微型语义模型",
        hint="预留功能",
    ),
    FieldSpec(
        key="virtual_width",
        group="显示",
        path=("display", "virtual_width"),
        kind="int",
        label="虚拟显示器宽度",
        hint="320–7680",
        restart="重建虚拟显示器",
    ),
    FieldSpec(
        key="virtual_height",
        group="显示",
        path=("display", "virtual_height"),
        kind="int",
        label="虚拟显示器高度",
        hint="240–4320",
        restart="重建虚拟显示器",
    ),
    FieldSpec(
        key="refresh",
        group="显示",
        path=("display", "refresh"),
        kind="int",
        label="虚拟显示器刷新率 (Hz)",
        hint="1–360",
        restart="重建虚拟显示器",
    ),
    FieldSpec(
        key="mouse_motion_mode",
        group="鼠标与输入",
        path=("mouse", "motion_mode"),
        kind="choice",
        choices=("human", "instant"),
        label="鼠标运动模式",
        hint="human=平滑 / instant=直达（测试用）",
    ),
    FieldSpec(
        key="mouse_speed_px_per_sec",
        group="鼠标与输入",
        path=("mouse", "speed_px_per_sec"),
        kind="float",
        label="鼠标速度 (px/s)",
        hint="≥0，0=自动",
    ),
    FieldSpec(
        key="mouse_min_duration_ms",
        group="鼠标与输入",
        path=("mouse", "min_duration_ms"),
        kind="float",
        label="鼠标最短时长 (ms)",
        hint="≥0",
    ),
    FieldSpec(
        key="mouse_max_duration_ms",
        group="鼠标与输入",
        path=("mouse", "max_duration_ms"),
        kind="float",
        label="鼠标最长时长 (ms)",
        hint="≥最短时长",
    ),
    FieldSpec(
        key="mouse_steps_per_second",
        group="鼠标与输入",
        path=("mouse", "steps_per_second"),
        kind="float",
        label="鼠标步进频率 (步/s)",
        hint="≥0，0=自动",
    ),
    FieldSpec(
        key="inject_backend",
        group="鼠标与输入",
        path=("input", "inject_backend"),
        kind="choice",
        choices=("sendinput", "interception"),
        label="输入注入后端",
        hint="sendinput=默认 / interception=手动选择",
        restart="重启 daemon",
    ),
    FieldSpec(
        key="intercept_on_start",
        group="鼠标与输入",
        path=("input", "intercept_on_start"),
        kind="bool",
        label="启动时开启输入拦截",
        hint="",
        restart="重启 daemon",
    ),
    FieldSpec(
        key="stealth_fallback",
        group="鼠标与输入",
        path=("input", "stealth_fallback"),
        kind="bool",
        label="隐身注入回退",
        hint="",
        restart="重启 daemon",
    ),
    FieldSpec(
        key="exit_hotkey",
        group="安全",
        path=("security", "exit_hotkey"),
        kind="str",
        label="退出热键",
        hint="例如 Shift+Delete",
        restart="重启 daemon",
    ),
    FieldSpec(
        key="face_verify_enabled",
        group="安全",
        path=("security", "face_verify_enabled"),
        kind="bool",
        label="启用面容校验",
        hint="预留功能",
    ),
    FieldSpec(
        key="rate_limit_qps",
        group="安全",
        path=("security", "rate_limit_qps"),
        kind="float",
        label="接口限流 (QPS)",
        hint="≥0，0=不限",
    ),
    FieldSpec(
        key="url_whitelist",
        group="安全",
        path=("whitelist", "domains"),
        kind="text_list",
        label="URL 白名单",
        hint="逗号分隔，例如 localhost, example.com",
    ),
)

FIELD_DEFS: dict[str, FieldSpec] = {spec.key: spec for spec in FIELD_SPECS}


def _read_path(config: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    value: Any = config
    for part in path:
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def flatten_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """Map the nested config view to the flat keys accepted by config.update."""
    return {spec.key: _read_path(config, spec.path) for spec in FIELD_SPECS}


def _split_list_text(value: Any) -> list[str]:
    if isinstance(value, list):
        items = [str(item).strip() for item in value]
    else:
        items = [item.strip() for item in re.split(r"[,\n]+", str(value or ""))]
    return [item for item in items if item]


def _parse_float(value: Any, label: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 必须是数字") from exc


def _parse_int(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} 必须是整数")
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 必须是整数") from exc
    if not number.is_integer():
        raise ValueError(f"{label} 必须是整数")
    return int(number)


def _normalize_inject_backend(value: Any) -> str:
    raw = str(value).strip().lower()
    if raw in ("default", "sendinput", "send_input"):
        return "sendinput"
    if raw in ("stealth", "interception"):
        return "interception"
    raise ValueError("输入注入后端必须是 sendinput 或 interception")


def _validate_ranges(parsed: dict[str, Any]) -> None:
    ranges = {
        "buffer_frames": (1, 120, "录制缓冲帧数"),
        "buffer_width": (160, 3840, "录制缓冲宽度"),
        "buffer_height": (120, 2160, "录制缓冲高度"),
        "stream_fps": (1, 60, "视频流帧率"),
        "sample_rate_hz": (1, 30, "关键帧采样率"),
        "max_interval_ms": (100, None, "最大关键帧间隔"),
        "virtual_width": (320, 7680, "虚拟显示器宽度"),
        "virtual_height": (240, 4320, "虚拟显示器高度"),
        "refresh": (1, 360, "虚拟显示器刷新率"),
    }
    for key, (minimum, maximum, label) in ranges.items():
        if key not in parsed:
            continue
        value = parsed[key]
        if value < minimum or (maximum is not None and value > maximum):
            if maximum is None:
                raise ValueError(f"{label}必须 ≥ {minimum}")
            raise ValueError(f"{label}必须在 {minimum}–{maximum} 之间")
    if "frame_diff_threshold" in parsed and not 0.0 <= parsed["frame_diff_threshold"] <= 1.0:
        raise ValueError("画面差异阈值必须在 0–1 之间")
    if "ocr_confidence_threshold" in parsed and not 0.0 <= parsed["ocr_confidence_threshold"] <= 1.0:
        raise ValueError("OCR 置信阈值必须在 0–1 之间")
    if "rate_limit_qps" in parsed and parsed["rate_limit_qps"] < 0:
        raise ValueError("接口限流必须 ≥ 0")
    for key, label in (
        ("mouse_speed_px_per_sec", "鼠标速度"),
        ("mouse_min_duration_ms", "鼠标最短时长"),
        ("mouse_max_duration_ms", "鼠标最长时长"),
        ("mouse_steps_per_second", "鼠标步进频率"),
    ):
        if key in parsed and parsed[key] < 0:
            raise ValueError(f"{label}必须 ≥ 0")
    if "mouse_min_duration_ms" in parsed and "mouse_max_duration_ms" in parsed:
        if parsed["mouse_min_duration_ms"] > parsed["mouse_max_duration_ms"]:
            raise ValueError("鼠标最短时长不能大于最长时长")


def _validate_hotkey(value: Any) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError("退出热键不能为空")
    parts = [part.strip() for part in text.split("+")]
    modifiers = {"ctrl", "control", "alt", "shift", "win", "cmd", "command", "super", "meta"}
    keys = {
        "delete", "del", "insert", "home", "end", "pageup", "pagedown", "tab",
        "escape", "esc", "space", "backspace", "enter", "return", "up", "down",
        "left", "right",
    }
    for index, part in enumerate(parts):
        lower = part.lower()
        if not lower:
            raise ValueError("退出热键格式不正确")
        if lower in modifiers:
            continue
        if lower in keys or lower.startswith("f") and lower[1:].isdigit() and 1 <= int(lower[1:]) <= 24:
            continue
        if index == len(parts) - 1 and len(part) == 1 and part.isalnum():
            continue
        raise ValueError(f"无法识别热键按键：{part}")
    return text


def build_update_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Parse and validate UI field values into config.update parameters."""
    payload: dict[str, Any] = {}
    for spec in FIELD_SPECS:
        if spec.key not in raw:
            continue
        value = raw[spec.key]
        if spec.kind == "bool":
            payload[spec.key] = bool(value)
        elif spec.kind == "int":
            payload[spec.key] = _parse_int(value, spec.label)
        elif spec.kind == "float":
            payload[spec.key] = _parse_float(value, spec.label)
        elif spec.kind == "list":
            payload[spec.key] = _split_list_text(value)
        elif spec.kind == "text_list":
            payload[spec.key] = _split_list_text(value)
        elif spec.kind == "choice":
            payload[spec.key] = _normalize_inject_backend(value) if spec.key == "inject_backend" else str(value).strip()
        else:
            payload[spec.key] = str(value).strip()
    if "url_whitelist" in payload and not payload["url_whitelist"]:
        payload["url_whitelist"] = []
    if "ocr_languages" in payload and not payload["ocr_languages"]:
        raise ValueError("OCR 语言不能为空")
    if "exit_hotkey" in payload:
        payload["exit_hotkey"] = _validate_hotkey(payload["exit_hotkey"])
    _validate_ranges(payload)
    return payload


def _values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return bool(left) is bool(right)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    return left == right


def build_changed_payload(raw: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, Any]:
    """Return validated values for keys that actually changed in the UI."""
    payload = build_update_payload(raw)
    changed: dict[str, Any] = {}
    for key, value in payload.items():
        if key in current and _values_equal(current[key], value):
            continue
        changed[key] = value
    return changed


def open_config_file(path: str | Path) -> bool:
    """Open the active config file with the platform's default editor."""
    text = str(path).strip()
    if not text:
        return False
    target = Path(text)
    if not target.is_file():
        return False
    try:
        if sys.platform == "win32":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return True
    except OSError:
        return False


class ConfigWindow:
    """A reusable Tk configuration window owned by MirrorPanel."""

    def __init__(
        self,
        *,
        master,
        rpc: Callable[..., dict],
        on_close: Callable[[], None] | None = None,
        icon_path: str | Path | None = None,
    ) -> None:
        if tk is None:
            raise RuntimeError("tkinter is required for the configuration control panel")
        self._rpc = rpc
        self._on_close = on_close
        self._icon_path = str(icon_path or default_icon_path())
        self._vars: dict[str, tk.Variable] = {}
        self._texts: dict[str, tk.Text] = {}
        self._tab_frames: dict[str, tk.Frame] = {}
        self._tab_buttons: dict[str, tk.Button] = {}
        self._active_tab = ""
        self._loaded_flat: dict[str, Any] = {}
        self._config_path = ""
        self._dry_run = False
        self._runtime: dict[str, Any] = {}
        self._closed = False
        self._loaded_ok = False

        self.window = tk.Toplevel(master)
        self.window.title("vinput-agent · 配置控制面板")
        self.window.configure(bg=BG)
        self.window.minsize(820, 620)
        apply_window_icon(self.window, self._icon_path)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.withdraw()
        self._build_ui()
        self._center()
        self.reload()

    def _build_ui(self) -> None:
        header = tk.Frame(self.window, bg=PANEL, padx=16, pady=12)
        header.pack(fill="x")
        tk.Label(
            header,
            text="vinput 配置控制面板",
            font=(FONT, 16, "bold"),
            fg=FG,
            bg=PANEL,
        ).pack(anchor="w")
        tk.Label(
            header,
            text=(
                "所有修改都通过运行中的 daemon 生效；带 * 的配置需重启 daemon 或重建虚拟显示器。"
                "关闭本窗口不会停止采集，也不会收起虚拟显示器。"
            ),
            font=(FONT, 9),
            fg=DIM,
            bg=PANEL,
            justify="left",
            wraplength=820,
        ).pack(anchor="w", pady=(4, 0))
        self.info_var = tk.StringVar(value="正在读取配置…")
        tk.Label(
            header,
            textvariable=self.info_var,
            font=(FONT, 9),
            fg=MUTED,
            bg=PANEL,
            justify="left",
            wraplength=820,
        ).pack(anchor="w", pady=(6, 0))

        tabbar = tk.Frame(self.window, bg=BG, padx=16, pady=8)
        tabbar.pack(fill="x")
        for group in FIELD_GROUPS:
            button = tk.Button(
                tabbar,
                text=group,
                command=lambda g=group: self._select_tab(g),
                bg=CARD,
                fg=MUTED,
                activebackground=BORDER,
                activeforeground=FG,
                relief="flat",
                bd=0,
                font=(FONT, 9, "bold"),
                padx=14,
                pady=7,
            )
            button.pack(side="left", padx=(0, 6))
            self._tab_buttons[group] = button

        footer = tk.Frame(self.window, bg=BG, padx=16, pady=10)
        footer.pack(side="bottom", fill="x")
        self.status_var = tk.StringVar(value="")
        self.status_label = tk.Label(
            footer,
            textvariable=self.status_var,
            font=(FONT, 9),
            fg=MUTED,
            bg=BG,
            justify="left",
            anchor="w",
            wraplength=800,
        )
        self.status_label.pack(fill="x", pady=(0, 8))
        buttons = tk.Frame(footer, bg=BG)
        buttons.pack(fill="x")
        self.save_button = tk.Button(
            buttons,
            text="保存配置 (Ctrl+S)",
            command=self.save,
            bg=ACCENT,
            fg="white",
            activebackground=ACCENT_ACTIVE,
            activeforeground="white",
            relief="flat",
            state="disabled",
            padx=14,
            pady=6,
        )
        self.save_button.pack(side="left")
        tk.Button(
            buttons,
            text="重新加载 (F5)",
            command=lambda: self.reload(show_dialog=True),
            bg=CARD,
            fg=MUTED,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            padx=14,
            pady=6,
        ).pack(side="left", padx=(8, 0))
        tk.Button(
            buttons,
            text="打开配置文件",
            command=self.open_config_file,
            bg=CARD,
            fg=MUTED,
            activebackground=BORDER,
            activeforeground=FG,
            relief="flat",
            padx=14,
            pady=6,
        ).pack(side="left", padx=(8, 0))
        tk.Button(
            buttons,
            text="关闭",
            command=self.close,
            bg=DANGER,
            fg="#fee2e2",
            activebackground="#991b1b",
            activeforeground="white",
            relief="flat",
            padx=14,
            pady=6,
        ).pack(side="right")

        self._body = tk.Frame(self.window, bg=BG, padx=16)
        self._body.pack(fill="both", expand=True)
        for group in FIELD_GROUPS:
            frame = tk.Frame(self._body, bg=PANEL, padx=12, pady=10)
            self._tab_frames[group] = frame
            for spec in FIELD_SPECS:
                if spec.group == group:
                    self._build_field(frame, spec)
        self._select_tab(FIELD_GROUPS[0])
        self.window.bind("<Control-s>", self.save)
        self.window.bind("<F5>", lambda _event: self.reload(show_dialog=True))
        self.window.bind("<Escape>", lambda _event: self.close())

    def _center(self) -> None:
        width, height = 880, 720
        try:
            screen_width = self.window.winfo_screenwidth()
            screen_height = self.window.winfo_screenheight()
        except tk.TclError:
            return
        x = max(0, (screen_width - width) // 2)
        y = max(0, (screen_height - height) // 2)
        self.window.geometry(f"{width}x{height}+{x}+{y}")

    def _tab_style(self, selected: bool) -> dict[str, str]:
        return {
            "bg": ACCENT if selected else CARD,
            "fg": "white" if selected else MUTED,
            "activebackground": ACCENT_ACTIVE if selected else BORDER,
        }

    def _select_tab(self, group: str) -> None:
        self._active_tab = group
        for name, frame in self._tab_frames.items():
            if name == group:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()
        for name, button in self._tab_buttons.items():
            button.configure(**self._tab_style(name == group))

    def _field_hint(self, spec: FieldSpec) -> str:
        parts = [part for part in (spec.hint, f"{spec.restart}后生效" if spec.restart else "") if part]
        return "；".join(parts)

    def _build_field(self, parent: tk.Frame, spec: FieldSpec) -> None:
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x", pady=5)
        label_text = f"{spec.label}{' *' if spec.restart else ''}"
        tk.Label(
            row,
            text=label_text,
            font=(FONT, 10),
            fg=FG,
            bg=PANEL,
            width=30,
            anchor="w",
            justify="left",
            wraplength=250,
        ).pack(side="left", padx=(0, 10))
        control_width = 42

        if spec.kind == "bool":
            var = tk.BooleanVar(value=False)
            self._vars[spec.key] = var
            tk.Checkbutton(
                row,
                variable=var,
                text="启用",
                bg=PANEL,
                fg=MUTED,
                activebackground=PANEL,
                activeforeground=FG,
                selectcolor=CARD,
                highlightthickness=0,
                font=(FONT, 10),
                anchor="w",
            ).pack(side="left")
        elif spec.kind == "choice":
            var = tk.StringVar(value="")
            self._vars[spec.key] = var
            combo = ttk.Combobox(
                row,
                textvariable=var,
                values=spec.choices,
                state="readonly",
                width=control_width,
                font=(FONT, 9),
            )
            combo.pack(side="left")
        elif spec.kind in ("list", "text_list"):
            var = tk.StringVar(value="")
            self._vars[spec.key] = var
            tk.Entry(
                row,
                textvariable=var,
                bg=CARD,
                fg=FG,
                insertbackground=FG,
                relief="flat",
                width=control_width - 2,
                font=(FONT, 9),
            ).pack(side="left")
        else:
            var = tk.StringVar(value="")
            self._vars[spec.key] = var
            tk.Entry(
                row,
                textvariable=var,
                bg=CARD,
                fg=FG,
                insertbackground=FG,
                relief="flat",
                width=control_width - 2,
                font=(FONT, 9),
            ).pack(side="left")
        hint = self._field_hint(spec)
        if hint:
            tk.Label(
                row,
                text=hint,
                font=(FONT, 8),
                fg=DIM,
                bg=PANEL,
                anchor="w",
                justify="left",
                wraplength=420,
            ).pack(side="left", padx=(10, 0))

    def _set_status(self, message: str, *, error: bool = False, warn: bool = False) -> None:
        self.status_var.set(message)
        color = ERROR if error else WARN if warn else SUCCESS
        self.status_label.configure(fg=color)

    def _safe_rpc(self, method: str, params: dict | None = None) -> dict:
        try:
            result = self._rpc(method, params)
        except Exception as exc:  # keep the window usable when the daemon stops
            return {"ok": False, "error": str(exc)}
        return result if isinstance(result, dict) else {"ok": False, "error": "invalid RPC response"}

    def _error_details(self, result: Mapping[str, Any], fallback: str) -> str:
        return str(result.get("error") or result.get("status") or fallback)

    def _messagebox_error(self, title: str, message: str) -> None:
        if messagebox is not None:
            messagebox.showerror(title, message, parent=self.window)

    def _update_info(self) -> None:
        state = str(self._runtime.get("state", "未知"))
        path = self._config_path or "（未指定，仅运行时生效）"
        self.info_var.set(
            f"配置文件：{path}  ·  dry-run：{'是' if self._dry_run else '否'}  ·  daemon 状态：{state}"
        )

    def _apply_config_fields(self, config: Mapping[str, Any]) -> None:
        self._loaded_flat = flatten_config(config)
        for spec in FIELD_SPECS:
            value = self._loaded_flat.get(spec.key)
            if spec.kind in ("list", "text_list"):
                if isinstance(value, list):
                    text = ", ".join(str(item) for item in value)
                elif value is None:
                    text = ""
                else:
                    text = str(value)
                self._vars[spec.key].set(text)
            elif spec.kind == "bool":
                self._vars[spec.key].set(bool(value))
            elif spec.key == "inject_backend":
                self._vars[spec.key].set(_normalize_inject_backend(value or "sendinput"))
            else:
                self._vars[spec.key].set("" if value is None else str(value))

    def reload(self, _event=None, *, show_dialog: bool = False) -> str:
        result = self._safe_rpc("config.get")
        if not result.get("ok"):
            message = self._error_details(result, "读取配置失败")
            self._loaded_ok = False
            self.save_button.configure(state="disabled")
            self.info_var.set(f"读取配置失败：{message}")
            self._set_status(f"读取配置失败：{message}", error=True)
            if show_dialog:
                self._messagebox_error("读取配置失败", message)
            return "break"
        config = result.get("config")
        if not isinstance(config, Mapping):
            message = "daemon 返回的配置格式不正确"
            self._loaded_ok = False
            self.save_button.configure(state="disabled")
            self._set_status(message, error=True)
            if show_dialog:
                self._messagebox_error("读取配置失败", message)
            return "break"
        self._loaded_ok = True
        self._dry_run = bool(result.get("dry_run"))
        runtime = result.get("runtime")
        self._runtime = dict(runtime) if isinstance(runtime, Mapping) else {}
        self._apply_config_fields(config)
        self._config_path = str(result.get("config_path") or "")
        self._update_info()
        self.save_button.configure(state="normal")
        if show_dialog:
            self._set_status("已重新加载配置。")
        else:
            self._set_status("配置读取成功；修改后点击“保存配置”。")
        return "break"

    def _collect_raw(self) -> dict[str, Any]:
        raw: dict[str, Any] = {}
        for spec in FIELD_SPECS:
            raw[spec.key] = self._vars[spec.key].get()
        return raw

    def _current_flat(self) -> dict[str, Any]:
        return self._loaded_flat

    def save(self, _event=None) -> str:
        if not self._loaded_ok:
            self._set_status("配置尚未成功加载，无法保存。", error=True)
            return "break"
        try:
            payload = build_changed_payload(self._collect_raw(), self._current_flat())
        except ValueError as exc:
            self._set_status(str(exc), error=True)
            self._messagebox_error("保存配置失败", str(exc))
            return "break"
        if not payload:
            self._set_status("没有需要保存的修改。", warn=True)
            return "break"
        result = self._safe_rpc("config.update", payload)
        if not result.get("ok"):
            message = self._error_details(result, "daemon 拒绝了配置更新")
            self._set_status(f"保存失败：{message}", error=True)
            self._messagebox_error("保存配置失败", message)
            return "break"
        updated = list(result.get("updated") or [])
        config = result.get("config")
        if isinstance(config, Mapping):
            self._apply_config_fields(config)
        if isinstance(result.get("config_path"), str):
            self._config_path = result["config_path"]
        self._update_info()
        self._set_status(self._saved_message(result, updated), warn=bool(
            result.get("persist_error") or result.get("restart_required") or result.get("redisplay_required")
        ))
        return "break"

    def _saved_message(self, result: Mapping[str, Any], updated: list[Any]) -> str:
        parts = [f"已应用 {len(updated)} 项配置"]
        if result.get("persisted"):
            parts.append(f"已写入 {self._config_path or 'config.yaml'}")
        elif result.get("persist_error"):
            parts.append(f"持久化失败：{result['persist_error']}")
        elif not self._config_path:
            parts.append("未指定配置文件，仅运行时生效")
        restart = [str(key) for key in result.get("restart_required") or []]
        redisplay = [str(key) for key in result.get("redisplay_required") or []]
        if restart:
            parts.append("需重启 daemon 后生效：" + "、".join(self._labels(restart)))
        if redisplay:
            parts.append("需收起并重新启用虚拟显示器后生效：" + "、".join(self._labels(redisplay)))
        if result.get("note") and not (restart or redisplay):
            parts.append(str(result["note"]))
        return "；".join(parts)

    @staticmethod
    def _labels(keys: list[str]) -> list[str]:
        return [FIELD_DEFS[key].label if key in FIELD_DEFS else key for key in keys]

    def open_config_file(self) -> str | None:
        if not self._config_path:
            self._set_status("daemon 当前没有配置文件路径；仅运行时生效。", warn=True)
            return None
        if open_config_file(self._config_path):
            self._set_status(f"已打开配置文件：{self._config_path}")
        else:
            self._set_status(f"无法打开配置文件：{self._config_path}", error=True)
        return None

    def show(self) -> None:
        if self._closed:
            return
        try:
            self.window.deiconify()
            # Briefly pin the window so opening it from the hidden tray menu or
            # another application brings it above the current foreground window.
            self.window.attributes("-topmost", True)
            self.window.lift()
            self.window.focus_force()
            self.window.after(200, self._release_topmost)
        except tk.TclError:
            pass

    def _release_topmost(self) -> None:
        if self._closed:
            return
        try:
            self.window.attributes("-topmost", False)
        except tk.TclError:
            pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.window.destroy()
        except tk.TclError:
            pass
        if self._on_close is not None:
            self._on_close()
