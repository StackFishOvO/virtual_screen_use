# Windows 版本开发与架构说明

本文档记录 `virtual_screen_use` 在 Windows 平台下的真实实现、跨平台封装结构与验证结果，便于后续维护与测试。

## 1. 跨平台分层设计

- **macOS 适配器**：`platform/apple/` 使用 Objective-C / Swift 原生 helper（虚拟显示器、CGEventTap 输入拦截、CGEventPost 注入、五笔切换、RapidOCR、独立密码框/热键、机器码）。本次同时为 macOS helper 增加了 `--position` 查询，bridge 的 `mouse_position` 优先调用它。
- **Windows 适配器**：`platform/windows/` 使用纯 Python `ctypes` 调用 Win32 API（`user32` / `gdi32` / `kernel32`），无需额外编译或第三方依赖：
  - `input_win.py`：`WindowsInputAdapter`（`SendInput` 键鼠注入、`SetCursorPos` 兜底、`GetCursorPos`、`SetWindowsHookExW` `WH_KEYBOARD_LL` / `WH_MOUSE_LL` 低级钩子、拦截状态与 AI 控制权申请/夺回）
  - `display_win.py`：`WindowsDisplayAdapter`（显示状态、GDI `BitBlt` / `GetDIBits` 截屏、标准库 zlib/struct PNG 编码、320×180 灰度缩略图、显示配置状态）
  - `ime_win.py`：`WindowsIMEAdapter`（`GetKeyboardLayoutList` / `ImmGetDescriptionW` 探测已安装输入源，`WM_INPUTLANGCHANGEREQUEST` 切换前台窗口输入法）
  - `hotkey_win.py`：`WindowsHotkeyAdapter`（`RegisterHotKey` 消息循环）与 `parse_win_hotkey`
  - `ocr_win.ps1`：PowerShell 5.1 + WinRT `Windows.Media.Ocr` helper，输出 JSON；中文结果去除逐字空格
  - `viewer_win.py`：预览窗口与 AI 鼠标挂载/释放状态控制器（当前只有状态机，未创建实际 Tk 显示窗口，也未接入内核入口）
- **统一桥接层**：`platform_iface/bridge.py` 按平台分发到 `platform/windows/` 或 `platform/apple/`，对外返回一致的结果结构；Windows 分支对每次注入调用执行 `target_pid` 前台进程校验（`GetForegroundWindow` + `GetWindowThreadProcessId`），与 macOS helper 的 `--target-pid` 语义对齐。
- **统一 IPC 总线**：`core/ipc_server.py` 在 Windows 下使用命名管道（`\\.\pipe\vinput-agent`），在 POSIX/macOS 下使用 Unix domain socket；每个角色独立随机 token（`gui` / `mcp` / `script`），权限与限流在 `core/session.py` 与 `core/kernel.py` 中统一执行。
- **统一 MCP 接口**：`entrypoints/mcp_server/server.py` 暴露同一组 18 个工具与 3 个只读资源，通过 IPC 访问内核，平台差异通过返回的 `status` / 能力字段表达。

## 2. 各能力现状

| 能力 | macOS | Windows |
|---|---|---|
| 显示 | CGVirtualDisplay 创建虚拟屏并切换主屏 | `primary_fallback`：绑定真实主屏；`display.status` 如实返回 `is_virtual=false` 与真实分辨率。当前无管理员权限/IddCx 驱动，不能创建第二块虚拟屏 |
| 截屏 | `vscreen_display --capture-main/--capture-virtual` | GDI `BitBlt` + 标准库 PNG；返回真实 PNG 与灰度缩略图 |
| 鼠标注入 | CGEventPost | SendInput（绝对坐标、Bézier 路径、点击、拖拽） |
| 键盘注入 | CGEventPost / 键盘码 / Unicode | SendInput（VK、Unicode、扫描码、组合键） |
| 输入拦截 | CGEventTap（常驻 helper） | SetWindowsHookEx 低级键鼠钩子（后台线程，卸载时清理） |
| 五笔 | 内置 `com.apple.inputmethod.SCIM.WBX` 强制切换 | 探测已安装五笔输入源后切换；未安装时显式 `wubi` 返回 `unavailable`，`auto` 中文降级 Unicode |
| OCR | RapidOCR ONNX（PP-OCRv4） | `Windows.Media.Ocr`（PowerShell helper；需安装 OCR 语言包） |
| 退出热键/密码 | 独立 `hotkey_daemon` + `password_dialog` | `RegisterHotKey` 线程 + Tk 密码框 |
| 机器码 | IOKit / CryptoKit helper | Python 采集（平台信息、CPU、主机名等环境组件） |

### 2.1 视觉分层开关

`core/config.py`（`AgentConfig`）支持：
- `vision_mode`：`text_only` | `roi_diff` | `full_keyframe` | `stream_15fps`
- `roi_diff_enabled`：局部变化区域（ROI）差分开关
- `stream_fps`：流式模式帧率（默认 `15`）
- `multimodal_fallback_on_error`：操作失败时升级为多模态截屏
- `display.set_buffer_config` 对应的 `buffer_frames` / `buffer_width` / `buffer_height`

**注意**：上述视觉分层参数目前是配置/测试层预留项，关键帧管线仍按 `keyframe.sample_rate_hz` 采样；`display.buffer_*` 在 Windows 适配器中仅保存状态，不改变实际截图分辨率。不要把它们当作已实现的完整视觉流式管线。

### 2.2 拟人化输入与控制权机制

- `behavior/wubi.py` 提供 `humanize_typing_plan()`，支持小幅度速度波动（默认 `±20%`）与低概率误触回删（默认 `2%`）。
- `WindowsInputAdapter` 提供 `request_ai_control()` / `release_ai_control()` / `reclaim_control()`，用于预留的 AI 鼠标控制权流程；当前没有默认开启的夺回热键。
- 内核 `key.type_text` 在 `ime=auto` / `wubi` 下根据五笔可用性决定是否走五笔；五笔码按 ASCII 键送入当前输入法，中文逐字走 Unicode 或 `unicode_fallback`。

## 3. 单元测试与实机验证

```powershell
cd D:\virtual_screen_use\virtual_screen_use
python -m unittest discover -s tests -v
```

- Windows 适配器使用 mock Win32（`tests/test_windows_platform.py`），覆盖 SendInput 路径、钩子安装/卸载、截屏 PNG 编码、显示主屏回退、IME 检测/切换、热键解析、target_pid 前台校验等。
- 跨平台测试覆盖 IPC 角色白名单、dry-run 诚实语义、MCP 工具清单、Python/Node SDK、生命周期、看门狗、GUI 面板、Python/Node.js 打包清单与 Windows 构建脚本。
- 本机最近一次完整测试：**50 项测试中 49 项通过、1 项跳过**（macOS helper/OCR 相关）；Windows OCR 实机路径已单独验证。
- 通过 DSH MCP（`mcp__vinput__*`）在该机器上完成了鼠标移动/点击/拖拽、中文+英文文本输入、Ctrl+A 组合键、宏、等待、截图、OCR 与关键帧查询的端到端测试。

## 4. Python / Node.js 包与 Windows 构建

仓库不再提供 pkg / deb / MSI 安装器；Windows 版本暂时改为产出 Python 与 Node.js 包：

- `pyproject.toml`：Python 包配置，包含完整运行时、Windows 适配器、`sdk/python`、OCR helper 与五笔映射，提供 `vinput-agent` 和 `vscreen-cli` 控制台入口。当前 wheel 只打包 Windows 适配器，macOS 原生 helper 暂未纳入。
- `sdk/node/package.json`：Node.js SDK 的 npm 包配置。该包是 IPC 客户端，需要守护进程已运行。
- `scripts/build_windows.ps1`：Windows 打包脚本。先检查 Python 语法，再生成 `dist/*.whl` 与 `dist/*.tgz`。部分 Windows 环境的 `python` 是 Microsoft Store 占位程序，因此可用 `-PythonExe` 或环境变量 `VINPUT_PYTHON` 指定 Python 3.10+ 解释器。
- `scripts/build.sh` 的 Windows（Git Bash / MSYS / Cygwin）分支调用该 PowerShell 脚本；Darwin/Linux 分支暂时保持原状（macOS 仍编译原生 helper，Linux 只做 Python 语法检查）。

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1 -PythonExe "C:\Path\python.exe"

# 或者先设置环境变量
$env:VINPUT_PYTHON = "C:\Path\python.exe"
powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1
```

产物位于 `dist/`（被 `.gitignore` 忽略）。安装示例：

```powershell
pip install dist\vinput_agent-0.2.0-py3-none-any.whl
npm install dist\vinput-agent-0.2.0.tgz
```

README.md 在当前开发阶段仅保留在本地，不纳入 Git（已加入 `.gitignore` 并从索引移除），因此打包配置不依赖 README 文件。

## 5. 运行与 DSH MCP 挂载

```powershell
# 首次：探测、基线、live 守护进程
python vscreen_cli.py probe
python vscreen_cli.py init-baseline baseline.json
python -m entrypoints.cli.main --config config.yaml daemon --live --pin 0000

# MCP stdio 桥接进程（MCP 客户端拉起；需要 daemon 已运行）
python -m entrypoints.cli.main --config config.yaml mcp --transport stdio
```

DSH config-only bundle 位于工作区 `D:\virtual_screen_use\dsh_bundle\vinput-mcp`（`@local/vinput-mcp` 0.2.0），
已通过 `cordis.patch.yml` 插入 `@deepseek-ai/dsh-mcp-client`（`serverName=vinput`，stdio，cwd/project config 为绝对路径），
在 DSH 中显示为 `mcp__vinput__*`。bundle 里启动的是 MCP stdio 桥接进程，不是 daemon；必须先有 live daemon 运行，
或改用 `entrypoints.cli.main --config config.yaml daemon --live --entry mcp --mcp-transport stdio` 让 MCP 客户端拉起完整进程。

## 6. 已知限制

- 当前 Windows 会话无管理员权限与 IddCx/XDDM 虚拟显示驱动，无法创建真正的虚拟显示器；`primary_fallback` 是真实主屏，不是虚拟屏。
- Windows 上 `display.virtual_width/height` 不会改变主屏分辨率。
- 无五笔输入源时 `ime_switch(wubi)` 返回 `unavailable`；`auto` 中文降级 Unicode 注入。
- SendInput 不能操作更高完整性级别窗口/UAC 安全桌面/锁屏；`target_pid` 校验只是前台进程门禁，不是完整性边界。
- Windows 退出密码框为 Tk 对话框，不是独立签名进程，安全边界弱于 macOS 的独立 `password_dialog`。
- Windows 机器码由环境组件组成（主机名/CPU/平台等），HWID 强度弱于 macOS IOKit 硬件序列号采集。
- 当前 `vision_mode` / ROI / `stream_fps` 为预留配置，尚无完整实现。
- `viewer_win.py` 目前是预览窗口/AI 鼠标挂载的状态控制器，不会真正显示窗口，也没有接入 CLI/MCP/GUI 入口。
