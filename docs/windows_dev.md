# Windows 版本开发与架构说明

本文档记录 `virtual_screen_use` 在 Windows 平台下的实现方式、跨平台封装结构与新增特性，便于后续维护与测试。

## 1. 跨平台分层设计

- **macOS 原版保留**：`platform/apple/` 目录保持原样不动。
- **Windows 适配器**：`platform/windows/` 使用纯 Python `ctypes` 调用 Win32 API（`user32` / `gdi32` / `kernel32`），无需额外编译或第三方依赖：
  - `input_win.py`：`WindowsInputAdapter`（`SendInput`、`SetCursorPos`、`GetCursorPos`、拦截状态与 AI 控制权申请/热键夺回）
  - `display_win.py`：`WindowsDisplayAdapter`（显示状态、GDI `BitBlt` 截屏与标准库 PNG 编码）
  - `ime_win.py`：`WindowsIMEAdapter`（`wubi` / `english` 状态切换）
  - `hotkey_win.py`：`WindowsHotkeyAdapter` 与 `parse_win_hotkey`
- **统一桥接层**：`platform_iface/bridge.py` 按 `platform_name == "win32"` 分发到 `platform/windows/`，对外返回与 macOS 一致的结果结构。
- **统一 IPC 总线**：`core/ipc_server.py` 与 `sdk/python/vinput_agent.py` 在 Windows 下自动使用命名管道（`\\.\pipe\vinput-agent`），在 POSIX/macOS 下使用 Unix domain socket。

## 2. 视觉分层开关与 15fps 流式模式

在 `core/config.py` (`AgentConfig`) 中新增：
- `vision_mode`：`text_only` | `roi_diff` | `full_keyframe` | `stream_15fps`
- `roi_diff_enabled`：是否启用局部变化区域（ROI）差分推送
- `stream_fps`：流式模式帧率（默认 `15`）
- `multimodal_fallback_on_error`：点击/操作失败时自动升级为多模态截屏

## 3. 拟人化输入与控制权机制

- **五笔/输入拟人化**：`behavior/wubi.py` 提供 `humanize_typing_plan()`，支持小幅度速度波动（默认 `±20%`）与低概率误触回删（默认 `2%`）。
- **AI 控制权申请与夺回**：`WindowsInputAdapter` 提供 `request_ai_control()`、`release_ai_control()` 与 `reclaim_control()`，支持 AI 申请鼠标控制权及用户通过热键强制夺回。

## 4. 单元测试

```powershell
python -m unittest tests.test_windows_platform -v
```
