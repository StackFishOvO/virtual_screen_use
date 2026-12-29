"""Windows tray control panel with a live mirror preview of the VDD desktop.

The panel is a deliberately separate process from the daemon:

* it talks to the daemon only through the GUI-role IPC token;
* it owns a normal Tk window that renders frames of the virtual display;
* it owns a system-tray icon so closing the window does not lose the controls;
* closing the window (or the tray "收起" action) requires the daemon to unplug
  the virtual display first.  A virtual display must never be left on without
  a renderer, and the virtual display must never become the Windows primary.

Only the Windows tray integration is implemented here; the Tk window itself is
portable and can be reused by other platforms later.
"""

from __future__ import annotations

import base64
import os
import queue
import sys
import threading
import time
import ctypes
from ctypes import wintypes

try:  # tkinter is optional at import time so headless CLI entrypoints still work
    import tkinter as tk
    from tkinter import ttk
except Exception:  # pragma: no cover - platform dependent
    tk = None  # type: ignore[assignment]
    ttk = None  # type: ignore[assignment]

from core.ipc_server import send_ipc_request
from entrypoints.gui.config_panel import ConfigWindow, open_config_file
from entrypoints.gui.icon_assets import apply_window_icon, default_icon_path

WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WM_APP = 0x8000
TRAY_CALLBACK = WM_APP + 41
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
NIM_ADD = 0x00000000
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
IDI_APPLICATION = 32512
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100
TRAY_MENU_SHOW = 1001
TRAY_MENU_HIDE = 1002
TRAY_MENU_EXIT = 1003
TRAY_MENU_CONFIG = 1004
TRAY_MENU_OPEN_CONFIG = 1005
TRAY_MENU_ENABLE = 1006
TRAY_MENU_VIEW_STREAM = 1007
TRAY_MENU_VIEW_EVENTS = 1008
TRAY_MENU_ACTIONS = {
    TRAY_MENU_SHOW: "show",
    TRAY_MENU_HIDE: "hide",
    TRAY_MENU_EXIT: "exit",
    TRAY_MENU_CONFIG: "config",
    TRAY_MENU_OPEN_CONFIG: "open_config",
    TRAY_MENU_ENABLE: "enable",
    TRAY_MENU_VIEW_STREAM: "view_stream",
    TRAY_MENU_VIEW_EVENTS: "view_events",
}
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_DEFAULTSIZE = 0x0040

VIEW_SOURCE_STREAM = "stream"
VIEW_SOURCE_EVENTS = "events"
VIEW_SOURCE_LABELS = {
    VIEW_SOURCE_STREAM: "15fps 实时视频",
    VIEW_SOURCE_EVENTS: "仅显示事件抓取",
}


def fit_preview_size(
    source_width: int,
    source_height: int,
    available_width: int,
    available_height: int,
) -> tuple[int, int]:
    """Scale a frame to fit the preview area while preserving aspect ratio."""
    source_width = max(1, int(source_width))
    source_height = max(1, int(source_height))
    available_width = max(1, int(available_width))
    available_height = max(1, int(available_height))
    scale = min(available_width / source_width, available_height / source_height)
    return (
        max(1, int(round(source_width * scale))),
        max(1, int(round(source_height * scale))),
    )


def _clip_text(text: str, limit: int = 72) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_keyframe_info(payload: dict) -> str:
    """Build a compact label for the currently displayed event frame."""
    parts = ["事件抓取", f"关键帧 #{payload.get('frame_id', '?')}"]
    reason = str(payload.get("keyframe_reason") or "").strip()
    if reason:
        parts.append(reason)
    title = str(payload.get("window_title") or "").strip()
    if title:
        parts.append(_clip_text(title, 42))
    ocr = str(payload.get("ocr_text") or "").strip()
    if ocr:
        parts.append(_clip_text(ocr, 60))
    return " · ".join(parts)

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HANDLE),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", _GUID),
            ("hBalloonIcon", wintypes.HANDLE),
        ]

    _WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HANDLE),
            ("hIcon", wintypes.HANDLE),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HANDLE),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HANDLE),
        ]

    _user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.DefWindowProcW.restype = ctypes.c_ssize_t
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wintypes.ATOM
    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.LPVOID,
    ]
    _user32.CreateWindowExW.restype = wintypes.HWND
    _user32.DestroyWindow.argtypes = [wintypes.HWND]
    _user32.DestroyWindow.restype = wintypes.BOOL
    _shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
    _shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    _user32.LoadIconW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _user32.LoadIconW.restype = wintypes.HANDLE
    _user32.LoadImageW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.LoadImageW.restype = wintypes.HANDLE
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    _user32.GetCursorPos.restype = wintypes.BOOL
    _user32.CreatePopupMenu.argtypes = []
    _user32.CreatePopupMenu.restype = wintypes.HMENU
    _user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    _user32.AppendMenuW.restype = wintypes.BOOL
    _user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        ctypes.c_void_p,
    ]
    _user32.TrackPopupMenu.restype = wintypes.UINT
    _user32.DestroyMenu.argtypes = [wintypes.HMENU]
    _user32.DestroyMenu.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostMessageW.restype = wintypes.BOOL
    _user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    _user32.GetMessageW.restype = ctypes.c_int
    _user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.TranslateMessage.restype = wintypes.BOOL
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.DispatchMessageW.restype = ctypes.c_ssize_t
    _user32.PostQuitMessage.argtypes = [ctypes.c_int]
    _user32.PostQuitMessage.restype = None
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HANDLE


class _TrayIcon:
    """A tiny Win32 notification-area icon with a popup menu."""

    def __init__(
        self, events: "queue.Queue[tuple[str, object]]", icon_path: str | None = None
    ) -> None:
        self.events = events
        self.icon_path = icon_path or str(default_icon_path())
        self.hwnd: int | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._nid: _NOTIFYICONDATAW | None = None
        self._wndproc = _WNDPROC(self._on_message) if sys.platform == "win32" else None
        self.error: str | None = None

    def start(self) -> None:
        if sys.platform != "win32":
            return
        self._thread = threading.Thread(target=self._run, name="vinput-tray", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if sys.platform == "win32" and self.hwnd:
            try:
                _user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _load_icon(self):
        if self.icon_path and os.path.isfile(self.icon_path):
            icon = _user32.LoadImageW(
                None,
                self.icon_path,
                IMAGE_ICON,
                0,
                0,
                LR_LOADFROMFILE | LR_DEFAULTSIZE,
            )
            if icon:
                return icon
        return _user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))

    def _run(self) -> None:
        try:
            class_name = f"VInputMirrorPanelTray_{os.getpid()}_{id(self)}"
            hinstance = _kernel32.GetModuleHandleW(None)
            icon = self._load_icon()
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc  # type: ignore[assignment]
            wc.hInstance = hinstance
            wc.hIcon = icon
            wc.hIconSm = icon
            wc.lpszClassName = class_name
            if not _user32.RegisterClassExW(ctypes.byref(wc)):
                # The class may simply already exist from an earlier panel in
                # the same process; CreateWindowExW below will still work.
                pass
            self.hwnd = int(
                _user32.CreateWindowExW(
                    0,
                    class_name,
                    "vinput-panel-tray",
                    0,
                    0,
                    0,
                    0,
                    0,
                    None,
                    None,
                    hinstance,
                    None,
                )
                or 0
            )
            if not self.hwnd:
                self.error = f"CreateWindowExW failed: {ctypes.get_last_error()}"
                self.events.put(("tray_error", self.error))
                return
            nid = _NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
            nid.hWnd = self.hwnd
            nid.uID = 1
            nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = TRAY_CALLBACK
            nid.hIcon = icon
            nid.szTip = "vinput 控制面板"
            if not _shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
                self.error = f"Shell_NotifyIconW(NIM_ADD) failed: {ctypes.get_last_error()}"
                self.events.put(("tray_error", self.error))
                return
            self._nid = nid
            msg = wintypes.MSG()
            while not self._stop.is_set() and _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
            if self._nid is not None:
                _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
                self._nid = None
        except Exception as exc:  # pragma: no cover - platform dependent
            self.error = f"tray error: {exc}"
            self.events.put(("tray_error", self.error))

    def _on_message(self, hwnd, msg, wparam, lparam):  # type: ignore[no-untyped-def]
        try:
            if msg == TRAY_CALLBACK:
                if lparam == WM_LBUTTONUP:
                    self.events.put(("tray", "show"))
                elif lparam == WM_RBUTTONUP:
                    self._show_menu(hwnd)
                return 0
            if msg == WM_CLOSE:
                _user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                if self._nid is not None:
                    _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
                    self._nid = None
                _user32.PostQuitMessage(0)
                return 0
        except Exception:
            pass
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _show_menu(self, hwnd) -> None:  # type: ignore[no-untyped-def]
        menu = _user32.CreatePopupMenu()
        if not menu:
            return
        _user32.AppendMenuW(menu, 0, TRAY_MENU_SHOW, "打开控制面板")
        _user32.AppendMenuW(menu, 0, TRAY_MENU_CONFIG, "配置面板…")
        _user32.AppendMenuW(menu, 0, TRAY_MENU_OPEN_CONFIG, "打开配置文件")
        _user32.AppendMenuW(menu, 0, 0, None)
        _user32.AppendMenuW(menu, 0, TRAY_MENU_ENABLE, "启用镜像 / 恢复窗口")
        _user32.AppendMenuW(menu, 0, TRAY_MENU_HIDE, "收起虚拟显示器并隐藏")
        _user32.AppendMenuW(menu, 0, 0, None)
        _user32.AppendMenuW(menu, 0, TRAY_MENU_VIEW_STREAM, "画面来源：15fps 实时视频")
        _user32.AppendMenuW(menu, 0, TRAY_MENU_VIEW_EVENTS, "画面来源：仅事件抓取")
        _user32.AppendMenuW(menu, 0, 0, None)
        _user32.AppendMenuW(menu, 0, TRAY_MENU_EXIT, "退出控制面板")
        pos = wintypes.POINT()
        _user32.GetCursorPos(ctypes.byref(pos))
        _user32.SetForegroundWindow(hwnd)
        cmd = _user32.TrackPopupMenu(
            menu,
            TPM_RIGHTBUTTON | TPM_RETURNCMD,
            int(pos.x),
            int(pos.y),
            0,
            hwnd,
            None,
        )
        _user32.DestroyMenu(menu)
        action = TRAY_MENU_ACTIONS.get(int(cmd))
        if action:
            self.events.put(("tray", action))


class MirrorPanel:
    """Tk control window plus tray icon; talks to a running daemon over IPC."""

    def __init__(self, socket_path: str, token_dir: str) -> None:
        if tk is None:
            raise RuntimeError("tkinter is required for the mirror control panel")
        self.socket_path = socket_path
        self.token_dir = token_dir
        self.events: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self._stop = threading.Event()
        self._visible = False
        self._active = False
        self._connected = False
        self._ever_connected = False
        self._suppress_auto_show_until = 0.0
        self._photo: tk.PhotoImage | None = None
        self._quitting = False
        self._frame_bytes: bytes | None = None
        self._view_mode = VIEW_SOURCE_STREAM
        self._last_event_frame_id: int | None = None
        self._preview_message = "等待虚拟显示器画面…"
        self._resize_after_id: str | None = None
        self.config_window: ConfigWindow | None = None

        self.root = tk.Tk()
        self.root.title("vinput-agent · 控制面板")
        apply_window_icon(self.root)
        self.root.geometry("1280x760")
        self.root.minsize(760, 520)
        self.root.resizable(True, True)
        self.root.configure(bg="#0f172a")
        self.root.protocol("WM_DELETE_WINDOW", self._hide_and_release)
        self.root.withdraw()

        header = tk.Frame(self.root, bg="#111827", padx=16, pady=12)
        header.pack(fill="x")
        tk.Label(
            header,
            text="vinput 控制面板",
            font=("Microsoft YaHei UI", 16, "bold"),
            fg="#f8fafc",
            bg="#111827",
        ).pack(anchor="w")
        self.status_var = tk.StringVar(value="正在连接 daemon…")
        tk.Label(
            header,
            textvariable=self.status_var,
            font=("Microsoft YaHei UI", 10),
            fg="#cbd5e1",
            bg="#111827",
            justify="left",
            wraplength=1020,
        ).pack(anchor="w", pady=(6, 0))
        tk.Label(
            header,
            text=(
                "虚拟屏始终是副屏，绝不会设为 Windows 主显示器。关闭本窗口会先收起虚拟显示器，"
                "再把控制面板留在系统托盘；点击托盘图标可重新启用镜像。"
            ),
            font=("Microsoft YaHei UI", 9),
            fg="#94a3b8",
            bg="#111827",
            justify="left",
            wraplength=1020,
        ).pack(anchor="w", pady=(4, 0))

        controls = tk.Frame(self.root, bg="#0f172a", padx=16, pady=10)
        controls.pack(fill="x")
        self.btn_enable = tk.Button(
            controls,
            text="启用镜像",
            command=self._enable_mirror,
            bg="#2563eb",
            fg="white",
            activebackground="#1d4ed8",
            activeforeground="white",
            relief="flat",
            padx=14,
            pady=6,
        )
        self.btn_enable.pack(side="left", padx=(0, 8))
        self.btn_hide = tk.Button(
            controls,
            text="收起虚拟显示器并隐藏",
            command=self._hide_and_release,
            bg="#334155",
            fg="#e2e8f0",
            activebackground="#475569",
            activeforeground="white",
            relief="flat",
            padx=14,
            pady=6,
        )
        self.btn_hide.pack(side="left", padx=(0, 8))
        self.btn_config = tk.Button(
            controls,
            text="配置面板…",
            command=self._show_config,
            bg="#1e293b",
            fg="#e2e8f0",
            activebackground="#475569",
            activeforeground="white",
            relief="flat",
            padx=14,
            pady=6,
        )
        self.btn_config.pack(side="left", padx=(0, 8))
        tk.Label(
            controls,
            text="画面来源：",
            bg="#0f172a",
            fg="#cbd5e1",
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(10, 4))
        self.source_var = tk.StringVar(value=VIEW_SOURCE_LABELS[VIEW_SOURCE_STREAM])
        self.source_combo = ttk.Combobox(
            controls,
            textvariable=self.source_var,
            values=tuple(VIEW_SOURCE_LABELS.values()),
            state="readonly",
            width=17,
        )
        self.source_combo.pack(side="left", padx=(0, 8))
        self.source_combo.bind("<<ComboboxSelected>>", self._on_view_source_changed)
        self.btn_exit = tk.Button(
            controls,
            text="退出控制面板",
            command=self._exit,
            bg="#7f1d1d",
            fg="#fee2e2",
            activebackground="#991b1b",
            activeforeground="white",
            relief="flat",
            padx=14,
            pady=6,
        )
        self.btn_exit.pack(side="right")

        self.frame_info_var = tk.StringVar(value="画面来源：15fps 实时视频")
        tk.Label(
            self.root,
            textvariable=self.frame_info_var,
            bg="#0f172a",
            fg="#94a3b8",
            font=("Microsoft YaHei UI", 9),
            anchor="w",
            padx=16,
            pady=4,
        ).pack(fill="x")

        self.preview_canvas = tk.Canvas(
            self.root,
            bg="#020617",
            highlightthickness=0,
            width=1,
            height=1,
        )
        self.preview_canvas.pack(fill="both", expand=True, padx=16, pady=(0, 14))
        self.preview_canvas.bind("<Configure>", self._on_preview_resize)
        self._show_preview_message(self._preview_message)

        self.tray = _TrayIcon(self.events, icon_path=str(default_icon_path()))
        self.tray.start()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop, name="vinput-mirror-monitor", daemon=True
        )
        self._monitor_thread.start()
        self.root.after(80, self._pump_events)

    # ------------------------------------------------------------------ RPC
    def _rpc(self, method: str, params: dict | None = None) -> dict:
        response = send_ipc_request(
            method,
            params or {},
            role="gui",
            socket_path=self.socket_path,
            token_dir=self.token_dir,
            timeout=5.0,
        )
        if not response.get("ok"):
            return {
                "ok": False,
                "status": response.get("status"),
                "error": response.get("error", "unknown IPC error"),
                "result": response.get("result"),
            }
        result = response.get("result")
        if isinstance(result, dict):
            return result
        return {"ok": True, "result": result}

    def _monitor_loop(self) -> None:
        fail_since: float | None = None
        last_active: bool | None = None
        stream_running = False
        next_meta = 0.0
        while not self._stop.is_set():
            try:
                now = time.monotonic()
                active = bool(last_active)
                if now >= next_meta:
                    status = self._rpc("display.status")
                    stream = self._rpc("screen.stream_status")
                    self._ever_connected = True
                    fail_since = None
                    stream_running = bool(stream.get("ok") and stream.get("running"))
                    display_active = bool(
                        status.get("ok")
                        and status.get("ready")
                        and str(status.get("mode", "")) in ("mirror", "virtual_display")
                    )
                    active = bool(display_active or stream_running)
                    status["stream_running"] = stream_running
                    status["stream"] = stream
                    self.events.put(("status", status))
                    if active != last_active:
                        last_active = active
                        if not active:
                            self.events.put(("frame_clear", "虚拟显示器已收起"))
                    next_meta = now + 0.5
                if active:
                    if self._view_mode == VIEW_SOURCE_EVENTS:
                        if stream_running:
                            keyframes = self._rpc(
                                "screen.stream_keyframes", {"limit": 1, "include_image": True}
                            )
                            items = keyframes.get("keyframes") if isinstance(keyframes, dict) else None
                            if keyframes.get("ok") and isinstance(items, list) and items:
                                payload = items[-1]
                                frame_id = payload.get("frame_id")
                                if frame_id != self._last_event_frame_id:
                                    self._last_event_frame_id = frame_id
                                    image_b64 = payload.get("image_base64")
                                    if image_b64:
                                        self.events.put(("frame", str(image_b64)))
                                    self.events.put(("frame_info", format_keyframe_info(payload)))
                            else:
                                self.events.put(("frame_info", "事件抓取：暂无关键帧"))
                            self._stop.wait(0.30)
                        else:
                            self.events.put(("frame_info", "事件抓取：视频流未运行"))
                            self._stop.wait(0.30)
                    elif stream_running:
                        frame = self._rpc("screen.stream_frame", {"include_image": True})
                        payload = frame.get("frame") if isinstance(frame.get("frame"), dict) else None
                        if frame.get("ok") and payload and payload.get("image_base64"):
                            self.events.put(("frame", str(payload["image_base64"])))
                        else:
                            self.events.put(("frame_error", str(frame.get("error", "视频流取帧失败"))))
                        self._stop.wait(0.07)
                    else:
                        shot = self._rpc("screen.screenshot", {"virtual": True})
                        if shot.get("ok") and shot.get("png_base64"):
                            self.events.put(("frame", shot["png_base64"]))
                        else:
                            self.events.put(("frame_error", str(shot.get("error", "截帧失败"))))
                        self._stop.wait(0.30)
                else:
                    self._stop.wait(0.70)
            except Exception as exc:
                if self._ever_connected:
                    if fail_since is None:
                        fail_since = time.monotonic()
                    if time.monotonic() - fail_since > 3.0:
                        self.events.put(("quit", "daemon 已退出"))
                        return
                self.events.put(("disconnected", str(exc)))
                self._stop.wait(0.8)

    # -------------------------------------------------------------- event pump
    def _pump_events(self) -> None:
        if self._quitting:
            return
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                self._handle_status(payload)  # type: ignore[arg-type]
            elif kind == "frame":
                self._render_frame(str(payload))
            elif kind == "frame_clear":
                self._clear_frame(str(payload))
            elif kind == "frame_error":
                self._show_preview_message(f"无法渲染虚拟屏：{payload}")
            elif kind == "frame_info":
                self.frame_info_var.set(str(payload))
            elif kind == "disconnected":
                self._connected = False
                self.status_var.set(f"与 daemon 断开，正在重试… ({payload})")
            elif kind == "tray":
                self._handle_tray(str(payload))
            elif kind == "tray_error":
                self.status_var.set(f"托盘图标创建失败：{payload}")
                self.show_window()
            elif kind == "quit":
                self._exit(reason=str(payload))
                return
        if not self._quitting:
            self.root.after(80, self._pump_events)

    def _handle_status(self, status: dict) -> None:
        self._connected = True
        stream = status.get("stream") if isinstance(status.get("stream"), dict) else {}
        stream_running = bool(
            status.get("stream_running")
            or (stream.get("ok") and stream.get("running"))
        )
        display_ready = bool(
            status.get("ok")
            and status.get("ready")
            and str(status.get("mode", "")) in ("mirror", "virtual_display")
        )
        active = bool(display_ready or stream_running)
        was_active = self._active
        self._active = active
        if active:
            if display_ready:
                mode = status.get("mode", "mirror")
                resolution = status.get("resolution", "未知分辨率")
                primary_warning = "（警告：被误设为主屏！）" if status.get("is_primary") else "（副屏，主屏保持不变）"
                stream_text = f" · 视频流 {stream.get('fps', '?')}fps" if stream_running else ""
                self.status_var.set(f"虚拟显示器：已启用 · {mode} · {resolution} {primary_warning}{stream_text}")
            else:
                self.status_var.set(f"屏幕采集：已启用 · 视频流 {stream.get('fps', '?')}fps")
            if (
                not self._visible
                and time.monotonic() >= self._suppress_auto_show_until
            ):
                self.show_window()
        else:
            self.status_var.set("虚拟显示器：已收起（系统当前只有物理屏）")
            if not was_active:
                self.status_var.set("虚拟显示器：未启用")
        if self._visible:
            self.btn_enable.configure(state="disabled" if active else "normal")
            self.btn_hide.configure(state="normal" if active else "disabled")

    def _clear_frame(self, message: str) -> None:
        self._frame_bytes = None
        self._last_event_frame_id = None
        self._show_preview_message(message)

    def _show_preview_message(self, message: str) -> None:
        self._preview_message = message
        self._photo = None
        try:
            width = max(1, int(self.preview_canvas.winfo_width()))
            height = max(1, int(self.preview_canvas.winfo_height()))
        except tk.TclError:
            return
        if width <= 1 or height <= 1:
            width, height = 640, 360
        self.preview_canvas.delete("all")
        self.preview_canvas.create_text(
            width // 2,
            height // 2,
            text=message,
            fill="#94a3b8",
            font=("Microsoft YaHei UI", 12),
            width=max(80, width - 32),
            justify="center",
        )

    def _render_frame(self, b64: str) -> None:
        try:
            self._frame_bytes = base64.b64decode(b64)
        except Exception as exc:
            self._frame_bytes = None
            self._show_preview_message(f"无法渲染虚拟屏：{exc}")
            return
        if self._visible:
            self._render_current_frame()

    def _render_current_frame(self) -> None:
        raw = self._frame_bytes
        if not raw:
            return
        try:
            from io import BytesIO
            from PIL import Image, ImageTk

            with Image.open(BytesIO(raw)) as opened:
                image = opened.convert("RGB")
            canvas_width = max(1, int(self.preview_canvas.winfo_width()))
            canvas_height = max(1, int(self.preview_canvas.winfo_height()))
            if canvas_width <= 1 or canvas_height <= 1:
                canvas_width, canvas_height = 1280, 720
            fit_width, fit_height = fit_preview_size(
                image.width,
                image.height,
                max(1, canvas_width - 12),
                max(1, canvas_height - 12),
            )
            if (fit_width, fit_height) != image.size:
                resample = getattr(Image, "Resampling", Image).LANCZOS
                image = image.resize((fit_width, fit_height), resample)
            photo = ImageTk.PhotoImage(image)
            self._photo = photo
            self._preview_message = ""
            self.preview_canvas.delete("all")
            self.preview_canvas.create_image(
                canvas_width // 2,
                canvas_height // 2,
                image=photo,
                anchor="center",
            )
        except Exception as exc:
            self._show_preview_message(f"无法渲染虚拟屏：{exc}")

    def _on_preview_resize(self, _event=None) -> None:
        if not self._visible:
            return
        if self._resize_after_id is not None:
            try:
                self.root.after_cancel(self._resize_after_id)
            except tk.TclError:
                pass
        self._resize_after_id = self.root.after(80, self._refresh_preview)

    def _refresh_preview(self) -> None:
        self._resize_after_id = None
        if not self._visible:
            return
        if self._frame_bytes is not None:
            self._render_current_frame()
        else:
            self._show_preview_message(self._preview_message)

    def _on_view_source_changed(self, _event=None) -> None:
        selected = self.source_var.get()
        self._view_mode = (
            VIEW_SOURCE_EVENTS
            if selected == VIEW_SOURCE_LABELS[VIEW_SOURCE_EVENTS]
            else VIEW_SOURCE_STREAM
        )
        self._last_event_frame_id = None
        self._frame_bytes = None
        if self._view_mode == VIEW_SOURCE_EVENTS:
            self.frame_info_var.set("画面来源：仅显示事件抓取（等待关键帧）")
            message = "正在切换到事件抓取…"
        else:
            self.frame_info_var.set("画面来源：15fps 实时视频")
            message = "正在切换到实时视频…"
        if self._visible:
            self._show_preview_message(message)

    # --------------------------------------------------------------- visibility
    def show_window(self) -> None:
        self._visible = True
        try:
            self.root.deiconify()
            # Make the window visible above a full-screen foreground app when
            # it is opened from the tray or daemon auto-start.
            self.root.attributes("-topmost", True)
            self.root.lift()
            self.root.focus_force()
            self.root.after(200, self._release_topmost)
            self.root.after(40, self._refresh_preview)
        except tk.TclError:
            return

    def _release_topmost(self) -> None:
        try:
            self.root.attributes("-topmost", False)
        except tk.TclError:
            pass

    def hide_window(self) -> None:
        self._visible = False
        try:
            self.root.withdraw()
        except tk.TclError:
            pass

    # ----------------------------------------------------------------- actions
    def _handle_tray(self, action: str) -> None:
        if action == "show":
            self._tray_show()
        elif action == "config":
            self._show_config()
        elif action == "open_config":
            self._open_config_file()
        elif action == "enable":
            self._enable_mirror()
        elif action == "hide":
            self._hide_and_release()
        elif action == "view_stream":
            self._set_view_mode(VIEW_SOURCE_STREAM)
        elif action == "view_events":
            self._set_view_mode(VIEW_SOURCE_EVENTS)
        elif action == "exit":
            self._exit()

    def _show_config(self) -> None:
        window = self.config_window
        if window is not None and not getattr(window, "_closed", False):
            window.show()
            return
        try:
            self.config_window = ConfigWindow(
                master=self.root,
                rpc=self._rpc,
                on_close=self._on_config_window_closed,
                icon_path=str(default_icon_path()),
            )
            self.config_window.show()
        except Exception as exc:
            self.status_var.set(f"无法打开配置面板：{exc}")
            self.show_window()

    def _on_config_window_closed(self) -> None:
        self.config_window = None

    def _open_config_file(self) -> None:
        try:
            result = self._rpc("config.get")
        except Exception as exc:
            self.status_var.set(f"读取配置失败：{exc}")
            return
        if not result.get("ok"):
            self.status_var.set(f"读取配置失败：{result.get('error', result.get('status', 'unknown'))}")
            return
        path = str(result.get("config_path") or "")
        if not path:
            self.status_var.set("daemon 当前没有配置文件路径；配置仅在运行时生效")
            return
        if open_config_file(path):
            self.status_var.set(f"已打开配置文件：{path}")
        else:
            self.status_var.set(f"无法打开配置文件：{path}")

    def _set_view_mode(self, mode: str) -> None:
        label = VIEW_SOURCE_LABELS.get(mode)
        if label is None:
            return
        self.source_var.set(label)
        self._on_view_source_changed()
        self._suppress_auto_show_until = 0.0
        self.show_window()

    def _tray_show(self) -> None:
        try:
            status = self._rpc("display.status")
            stream = self._rpc("screen.stream_status")
        except Exception as exc:
            self.status_var.set(f"无法连接 daemon：{exc}")
            self.show_window()
            return
        self._suppress_auto_show_until = 0.0
        stream_running = bool(stream.get("ok") and stream.get("running"))
        merged = dict(status)
        merged["stream_running"] = stream_running
        merged["stream"] = stream
        self.show_window()
        if (status.get("ok") and status.get("ready")) or stream_running:
            self._handle_status(merged)
        else:
            self._enable_mirror()

    def _enable_mirror(self) -> None:
        try:
            status = self._rpc("display.status")
            if not (status.get("ok") and status.get("ready")):
                res = self._rpc("screen.stream_start", {})
                if not res.get("ok"):
                    res = self._rpc("display.create", {})
                if not res.get("ok"):
                    self.status_var.set(f"启用镜像失败：{res.get('error', res.get('status', 'unknown'))}")
                    self.show_window()
                    return
            self._suppress_auto_show_until = 0.0
            self.show_window()
        except Exception as exc:
            self.status_var.set(f"启用镜像失败：{exc}")

    def _hide_and_release(self) -> None:
        try:
            status = self._rpc("display.status")
            display_active = bool(status.get("ok") and status.get("ready"))
            if display_active:
                res = self._rpc("display.release", {})
                if not res.get("ok"):
                    self.status_var.set(
                        f"收起失败，保留镜像窗口：{res.get('error', res.get('status', 'unknown'))}"
                    )
                    self.show_window()
                    return
            # Keep the panel hidden after an explicit close.  GPU capture may
            # still be running for the main program, so do not let the periodic
            # status refresh reopen the window until the tray icon is used.
            self._suppress_auto_show_until = float("inf")
            self._active = False
            self.hide_window()
            if display_active:
                self.status_var.set("虚拟显示器已收起，控制面板保留在系统托盘；点击托盘图标重新启用")
            else:
                self.status_var.set("镜像窗口已隐藏，控制面板保留在系统托盘；后台采集继续运行")
        except Exception as exc:
            self.status_var.set(f"收起失败，保留镜像窗口：{exc}")
            self.show_window()

    def _exit(self, reason: str = "") -> None:
        if self._quitting:
            return
        self._quitting = True
        self._stop.set()
        try:
            status = self._rpc("display.status")
            if status.get("ok") and status.get("ready"):
                self._rpc("display.release", {})
        except Exception:
            pass
        try:
            if self.config_window is not None:
                self.config_window.close()
                self.config_window = None
        except Exception:
            pass
        try:
            self.tray.stop()
        except Exception:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        if reason:
            print(f"[mirror-panel] {reason}", flush=True)

    def run(self) -> int:
        try:
            self.root.mainloop()
        finally:
            self._stop.set()
            self._quitting = True
            try:
                self.tray.stop()
            except Exception:
                pass
        return 0


def serve_mirror_panel(*, socket_path: str, token_dir: str) -> int:
    """Run the tray + mirror control panel in the current process."""
    app = MirrorPanel(socket_path=socket_path, token_dir=token_dir)
    return app.run()
