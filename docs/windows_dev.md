# Windows 版本开发与架构说明

本文档记录 `virtual_screen_use` 在 Windows 平台下的真实实现、跨平台封装结构与验证结果，便于后续维护与测试。

## 1. 跨平台分层设计

- **macOS 适配器**：`platform/apple/` 使用 Objective-C / Swift 原生 helper（虚拟显示器、CGEventTap 输入拦截、CGEventPost 注入、五笔切换、RapidOCR、独立密码框/热键、机器码）。本次同时为 macOS helper 增加了 `--position` 查询，bridge 的 `mouse_position` 优先调用它。
- **Windows 适配器**：`platform/windows/` 的基础适配器使用纯 Python `ctypes` 调用 Win32 API（`user32` / `gdi32` / `kernel32`），无需编译；直连视频流额外使用 `dxcam`（DXGI Desktop Duplication，依赖 `comtypes`、`numpy`）与 `Pillow`：
  - `input_win.py`：`WindowsInputAdapter`（`SendInput` 键鼠注入、`SetCursorPos` 兜底、`GetCursorPos`、`SetWindowsHookExW` `WH_KEYBOARD_LL` / `WH_MOUSE_LL` 低级钩子、拦截状态与 AI 控制权申请/夺回）
  - `display_win.py`：`WindowsDisplayAdapter`（显示状态、独立虚拟屏探测/拓扑管理、Windows 复制/全镜像（clone）模式下 VDD 克隆拓扑识别、GDI `BitBlt` / `GetDIBits` 截屏、标准库 zlib/struct PNG 编码、320×180 灰度缩略图、显示配置状态）
  - `displayconfig_win.py`：`QueryDisplayConfig` / `SetDisplayConfig` 拓扑枚举与位置提交（虚拟屏永远放在物理主屏之外，不设为主屏）；`query_display_targets` 查询显示器 friendly name / device path，用于在克隆模式中识别 `VDD by MTT` / `DISPLAY#MTT1337` 目标
  - `dxgi_capture.py`：`DxgiCapture`（封装 `dxcam`，DXGI Desktop Duplication 直接获取共享显示输出视频帧；`dxcam` 不可用时如实返回不可用，不伪造帧）
  - `window_win.py`：`foreground_window_info()`（前台窗口标题、进程名、pid/hwnd、矩形），供事件检测使用
  - `vdd_win.py`：`VddPipeClient`（向已安装的 IddCx 虚拟显示驱动 VDD / MttVDD 命名管道发送 `SETDISPLAYCOUNT` 等控制命令）
  - `ime_win.py`：`WindowsIMEAdapter`（`GetKeyboardLayoutList` / `ImmGetDescriptionW` 探测已安装输入源，`WM_INPUTLANGCHANGEREQUEST` 切换前台窗口输入法）
  - `hotkey_win.py`：`WindowsHotkeyAdapter`（`RegisterHotKey` 消息循环）与 `parse_win_hotkey`
  - `ocr_win.ps1`：PowerShell 5.1 + WinRT `Windows.Media.Ocr` helper，输出 JSON；中文结果去除逐字空格
  - `viewer_win.py`：旧预览窗口与 AI 鼠标挂载/释放状态控制器（当前只有状态机，未创建实际 Tk 显示窗口）
- **镜像窗口 / 托盘控制面板**：`entrypoints/gui/mirror_panel.py` 是独立于 daemon 的 Tkinter 进程，提供托盘图标、虚拟屏实时镜像窗口、收起/重新启用虚拟屏；Windows live daemon 会自动拉起，并由 `panel` CLI 子命令手动启动。该面板通过 IPC 的 `gui` 角色调用 `display.create`/`display.release`/`display.status`、优先调用 `screen.stream_frame` 取 DXGI 视频流帧，流未启动时才回退 `screen.screenshot(virtual=True)`。镜像窗口可自由调整大小，画面按窗口尺寸等比缩放；“画面来源”下拉框可在 15fps 实时视频流与仅事件抓取（`screen.stream_keyframes` 最新关键帧及 OCR 文本）之间切换。
- **统一桥接层**：`platform_iface/bridge.py` 按平台分发到 `platform/windows/` 或 `platform/apple/`，对外返回一致的结果结构；Windows 分支对每次注入调用执行 `target_pid` 前台进程校验（`GetForegroundWindow` + `GetWindowThreadProcessId`），与 macOS helper 的 `--target-pid` 语义对齐；新增 `create_video_capture()` 与 `foreground_window_info()` 平台钩子。
- **统一 IPC 总线**：`core/ipc_server.py` 在 Windows 下使用命名管道（`\\.\pipe\vinput-agent`），在 POSIX/macOS 下使用 Unix domain socket；每个角色独立随机 token（`gui` / `mcp` / `script`），权限与限流在 `core/session.py` 与 `core/kernel.py` 中统一执行。
- **统一 MCP 接口**：`entrypoints/mcp_server/server.py` 暴露同一组 24 个工具与 3 个只读资源（含 5 个只读视频流工具），通过 IPC 访问内核，平台差异通过返回的 `status` / 能力字段表达。

## 2. 各能力现状

| 能力 | macOS | Windows |
|---|---|---|
| 显示 | CGVirtualDisplay 创建虚拟屏并切换主屏 | 检测到 IddCx 虚拟屏或 VDD 管道时创建/选择独立虚拟屏，虚拟屏**永不设为主屏**，物理主屏保持主屏；镜像窗口在物理主屏渲染虚拟屏内容；Windows 复制/全镜像（clone）模式下识别 VDD 克隆目标并采集共享输出；无驱动时回退到真实主屏（`primary_fallback`），`display.status` 如实报告 `mode`、`is_virtual`、`clone_mode` 与真实分辨率 |
| 截屏 | `vscreen_display --capture-main/--capture-virtual` | GDI `BitBlt` + 标准库 PNG；返回真实 PNG 与灰度缩略图 |
| 直连视频流 | 暂未实现 | 复制/全镜像模式下通过 `dxcam` / DXGI Desktop Duplication 直接采集共享输出（15fps、30 帧环形缓冲、关键帧 OCR、前台窗口/输入事件、活动摘要）；扩展模式不自动启动 |
| 鼠标注入 | CGEventPost | SendInput（绝对坐标、Bézier 路径、点击、拖拽、纵向/横向滚轮） |
| 键盘注入 | CGEventPost / 键盘码 / Unicode | SendInput（VK、Unicode、扫描码、组合键） |
| 输入拦截 | CGEventTap（常驻 helper） | SetWindowsHookEx 低级键鼠钩子（后台线程，卸载时清理） |
| 五笔 | 内置 `com.apple.inputmethod.SCIM.WBX` 强制切换 | 探测已安装五笔输入源后切换；未安装时显式 `wubi` 返回 `unavailable`，`auto` 中文降级 Unicode |
| OCR | RapidOCR ONNX（PP-OCRv4） | `Windows.Media.Ocr`（PowerShell helper；需安装 OCR 语言包） |
| 退出热键/密码 | 独立 `hotkey_daemon` + `password_dialog` | `RegisterHotKey` 线程 + Tk 密码框 |
| 机器码 | IOKit / CryptoKit helper | Python 采集（平台信息、CPU、主机名等环境组件） |

### 2.1 独立虚拟显示器（Windows）

Windows 版本在平台层支持两种显示目标。**2026-12-30 显示后端分工决定：只有 Watch 模式使用 VDD 虚拟屏（多一块显示器）；普通、heavy-duty 及其他非 Watch 模式不再创建 VDD，直接使用显卡端（DXGI Desktop Duplication）采集当前 Windows 输出。**这是目标架构，当前代码尚未完成该收敛（见 §7 的 2026-12-30 补充与待办）：

1. **镜像虚拟屏（`mode="mirror"`，当前唯一验收的虚拟屏模式；目标中仅 Watch 使用 VDD）**：需要系统已安装签名的 IddCx 虚拟显示驱动（项目按开源 Virtual Display Driver / MttVDD 的控制接口实现）。适配器通过 `\\.\pipe\MTTVirtualDisplayPipe` 发送 UTF-16LE 的 `SETDISPLAYCOUNT 1` 增加一块虚拟监视器；虚拟屏**永远不能被设为主屏**：物理主屏保持 `(0, 0)` 主屏，虚拟屏经 `platform/windows/displayconfig_win.py` 的 `QueryDisplayConfig`/`SetDisplayConfig` 排在物理主屏右侧；`display.set_primary` 对虚拟屏返回 `forbidden`，daemon 启动时若发现虚拟屏 `is_primary=true` 会拒绝启动。整个镜像模式由一个独立进程 `entrypoints/gui/mirror_panel.py` 提供托盘图标和镜像窗口，窗口必须持续渲染虚拟屏画面；关闭/收起窗口会调用 `display.release`（发送 `SETDISPLAYCOUNT 0` 拔掉 VDD），托盘图标保留，点击托盘图标重新拉起并恢复镜像。`display.destroy` 无论虚拟屏是否由本次适配器创建，都会尝试发送 `SETDISPLAYCOUNT 0` 移除虚拟屏。`mode="virtual_display"` 仅保留为历史兼容常量，不再作为主屏切换模式使用。
2. **真实主屏回退（`mode="primary_fallback"`）**：没有可用驱动、管道不可用、驱动没有在 8 秒内生成虚拟监视器或布局失败时使用。回退是真实主屏的截图/控制目标，不是虚拟屏，所有结果都会明确返回 `mode`、`is_virtual` 与原因。

驱动适配细节：
- 虚拟屏由 `_monitors()` 的显示设备描述/设备 ID 关键字识别（如 `virtual display`、`mttvdd`、`spacedesk`、`parsec vdd` 等），因此已存在的虚拟屏不依赖管道也能被识别并接管。
- `display.create` 返回实际 `width`/`height`/`refresh`、`display_id`、`device`、`vdd_created`；`display.status` 增加 `virtual_display_active`、`vdd_pipe_available`、`vdd_detected`、`vdd_created_by_adapter`、`target_device` 与 `active_displays`。
- 请求的显示模式会先用 `CDS_TEST` 测试；驱动拒绝该模式时保留当前模式并在 `note` 中说明，而不是假装切换成功。
- `platform_iface/bridge.py` 的 Windows 分支把 `display.create`/`set_primary`/`restore_primary`/`status`/`destroy`/`release` 代理到该适配器，并在 `shutdown()` 时释放显示目标；`core/kernel.py` 新增 `display.release` IPC（供控制面板收起虚拟屏）和 `display.verify_mirror` 启动校验。
- 本机已于 2026-12-29 通过一次性 UAC 提权安装 VDD；live daemon 重启后实测 `display.status` 返回 `mode="mirror"`、`is_primary=false`、分辨率 2560x1440，虚拟屏 `DISPLAY8` 位于副屏 `(5120, 0)`，物理主屏保持在 `(0, 0)`；独立托盘镜像面板在物理主屏窗口渲染 VDD 画面，关闭窗口调用 `display.release` 后 VDD 显示数量变为 0，点击托盘图标后恢复 `virtual_count=1`，虚拟屏仍非主屏。该路径同时由 `tests/test_windows_platform.py` 的模拟 VDD 测试覆盖。安装驱动需要管理员权限与一次 UAC 确认，项目不打包或静默安装第三方驱动。

### 2.2 视觉分层开关

`core/config.py`（`AgentConfig`）支持：
- `vision_mode`：`text_only` | `roi_diff` | `full_keyframe` | `stream_15fps`
- `roi_diff_enabled`：局部变化区域（ROI）差分开关
- `stream_fps`：流式模式帧率（默认 `15`）
- `multimodal_fallback_on_error`：操作失败时升级为多模态截屏
- `display.set_buffer_config` 对应的 `buffer_frames` / `buffer_width` / `buffer_height`

**注意**：`vision_mode` / `roi_diff_enabled` / `multimodal_fallback_on_error` 仍为配置/测试层预留项，关键帧管线仍按 `keyframe.sample_rate_hz` 采样；但 Windows 复制/全镜像（clone）模式下的直连视频流已实现：daemon 在 `display.create` 检测到 clone 拓扑后自动启动 DXGI Desktop Duplication 视频流，`stream_fps` 与 `buffer_frames` / `buffer_width` / `buffer_height` 实际控制该流。`display.buffer_*` 在 Windows 适配器中也保存状态。不要把它当作通用（扩展模式）视觉流式管线，扩展模式仍走 GDI 截屏。2026-12-30 的目标架构改为：非 Watch 模式直接使用 GPU/DXGI 采集现有输出，不再依赖 VDD；该接入尚未实现，当前自动 DXGI 流仍仅在 Windows clone 模式下启动。

**直连视频流（2026-12-29 新增）**

- Windows 全镜像/复制模式下，`QueryDisplayConfig` 返回多个共享同一 source 的 path；GDI/DXGI 只暴露一个 2560×1440 共享输出。`display_win._clone_vdd_info()` 通过 `query_display_targets()` 识别 `VDD by MTT` / `DISPLAY#MTT1337` 克隆目标；`display.create` 不发送 `SETDISPLAYCOUNT` 创建新屏，而是进入 `mode="mirror"`、`clone_mode=true`、`is_primary=false`，并把采集目标设为物理共享输出。
- `platform/windows/dxgi_capture.py::DxgiCapture` 封装 `dxcam`（DXGI Desktop Duplication），由 `core/kernel.py::_start_video_stream()` 在 clone 模式启动；`screen.stream_status` 返回 `backend=dxgi_duplication`、`fps`、`running`、`buffer_len`、`frames_captured`、`frames_processed`、`keyframes`、`ocr_done`、`events` 等状态。
- `core/video_stream.py::VideoStreamService` 维护 15fps 最新帧 + 30 帧内存环形缓冲（1280×720 JPEG 预览，原始全分辨率帧用于关键帧 OCR）、关键帧状态机（首帧/帧差/最大间隔/窗口切换）、Windows OCR + RAG、前台窗口变化和输入事件（`_on_intercept_event` 仅在输入拦截开启时提供键鼠事件），并提供 `screen.stream_frame` / `screen.stream_keyframes` / `screen.stream_events` / `screen.stream_activity` 查询。`screen.stream_activity` 返回 `summary` 和按时间排序的 `timeline`，可用于回答采集期间用户做了什么。
- 2026-12-29 实机验证：Windows 进入复制模式后，`display.status` 为 `mode=mirror`、`clone_mode=true`、`is_primary=false`；采集 69.9 秒累计 844 帧、50 个关键帧、59 个事件，正确记录 Chrome 知乎页面、资源管理器、镜像控制面板、托盘窗口等前台窗口切换；全分辨率关键帧 OCR 文本明显优于 1280×720 预览帧 OCR。
- 限制：DXGI 只能拿到 Windows 共享输出，无法在复制模式下单独选择 VDD；扩展模式下不会自动启动视频流；视频流工具属于只读 MCP 方法，`screen.stream_start/stop` 只通过管理 IPC 暴露给 GUI。测试新增 `tests/test_video_stream.py`（2 项），`tests/test_lifecycle.py` 新增克隆模式流编排测试。

### 2.3 拟人化输入与可插拔输入后端（含隐蔽模式与受支持驱动版本）

- `behavior/wubi.py` 提供 `humanize_typing_plan()`，支持小幅度速度波动（默认 `±20%`）与低概率误触回删（默认 `2%`）。
- `WindowsInputAdapter` 提供 `request_ai_control()` / `release_ai_control()` / `reclaim_control()`，用于预留的 AI 鼠标控制权流程；当前没有默认开启的夺回热键。
- 内核 `key.type_text` 在 `ime=auto` / `wubi` 下根据五笔可用性决定是否走五笔；五笔码按 ASCII 键送入当前输入法，中文逐字走 Unicode 或 `unicode_fallback`。

#### 可插拔输入后端接口（`InputBackend`）

所有 Windows 输入后端均实现 [platform/windows/input_backend.py](../platform/windows/input_backend.py) 中的 `InputBackend` 协议，并通过工厂函数 `create_windows_input_adapter(backend, dll_path, allow_fallback)` 装配：

- **默认模式（`input.inject_backend: "sendinput"`）**：无需任何第三方驱动，开箱即用，100% 兼容 Win10/11 内存完整性（HVCI）。
- **隐蔽模式（`input.inject_backend: "interception"`）**：由 [platform/windows/interception_win.py](../platform/windows/interception_win.py) 实现，**绝不自动启用**，必须由用户自行安装驱动并在配置中显式开启。若未找到 `interception.dll` 或驱动被 Win11 HVCI 拦截，`probe()` 与注入调用会诚实返回 `status="unavailable"`；仅当显式配置 `input.stealth_fallback: true` 时才回退 `sendinput`。

#### 受支持的 Windows 前置驱动与版本说明

本包不捆绑任何第三方内核驱动；用户按需自行下载并（以管理员权限）安装受支持的前置组件：

| 类别 | 软件 / 驱动 | 受支持版本 / 协议 | 微软签名 & Win11 HVCI（内存完整性） | 授权与费用 | 备注 |
|---|---|---|---|---|---|
| 虚拟显示器 | **MttVDD** (`VirtualDisplayDriver`) | `2.0.1` / `MTTVirtualDisplayPipe` (`IddCx`) | 已签名，兼容 Win11 | 免费开源 | 当前镜像副屏与克隆模式已实机验证 |
| 虚拟键鼠（HVCI 推荐） | **Applet-LLC `OpenInputBridge`** | 兼容 `interception.dll` C ABI（Win10/11） | 官方付费/商业分发版带 **WHQL 签名**，兼容 **Win11 HVCI** | 源码 MIT 开源；现成 WHQL 签名包需付费获取 | 通过 `input.inject_backend: "interception"` 直接接入 |
| 虚拟键鼠（HVCI 推荐） | **LizardByte `libvirtualhid`** | UMDF2 + Microsoft **VHF** (`v1.x` / `.msi`) | 官方提供微软生产签名 `.msi`，原生兼容 **Win11 HVCI** | 核心开源；Windows 驱动路径需购买 Virtual HID Driver 授权（年付/买断） | 后续可扩展为独立 `vhf` 后端接入 `InputBackend` |
| 虚拟键鼠（非 HVCI / VM） | **`oblita/Interception`** | `v1.0.1`（`interception.dll` C ABI） | 含早年数字签名，**不兼容 Win11 HVCI**（需关闭内存完整性） | 免费开源（GPL/LGPL） | 适合 Win11 虚拟机或已关闭内存完整性的测试环境 |

### 2.4 手机蓝牙 HID（heavy 模式，实验性）

- 2026-12-31 起增加 heavy 模式的外部 Android 手机方案：Android 手机运行独立上游项目 [GhostHID](https://github.com/ShubhamJ010/ghost-hid)（MIT，Android 9+，不依赖 GMS），由 PC 端隐藏的 Python/ADB 控制模块驱动，手机以标准蓝牙 HID 键盘/鼠标连接目标电脑；目标电脑不需要安装输入代理。
- 本仓库不再复制 GhostHID 源码：`android/ghost-hid/README.md` 只是上游仓库引导，vinput 自己的手机端改动保存在 `android/ghost-hid-vinput.patch`。构建脚本在 `build/ghost-hid-src` 中从 GitHub 拉取固定上游提交并应用该补丁；源码目录不进入 Git。
- 手机端以 `HidService` 前台服务维持 HID（无需主界面长期在前台）；新增 `HidDreamService` 系统屏保（`vinput Screensaver`，使用 `BurnInView` 显示防烧屏界面），`AmbientActivity` 保留为手动预览（Settings → Preview Anti-Burn-In Screen / Open System Screen Saver Settings）。另新增 `move` / `move_path` / `button` ADB 命令，`keepScreenAwake` 默认开启。`scripts/build_windows.ps1` 默认还会在拉取/打补丁后构建 debug APK 并输出到 `dist/ghost-hid-debug.apk`；没有 Android 工具链时可加 `-SkipAndroid`。
- PC 控制模块为 `platform/windows/_477b871375f81027.py`（按文件路径加载）；当前未接入 daemon/MCP/`InputBackend`。已在本机 Pixel 7（Android 16）验证 HID profile 注册、系统屏保预览、自然超时自动触发和强制停止后由 DreamService 拉起 HID 服务；真实蓝牙 HID 配对与真实 HID 报文尚未验收。

## 3. 单元测试与实机验证

```powershell
cd D:\virtual_screen_use\virtual_screen_use
python -m unittest discover -s tests -v
```

- Windows 适配器使用 mock Win32（`tests/test_windows_platform.py`），覆盖 SendInput 路径、滚轮两个 `_INPUT` 事件与零值拒绝、钩子安装/卸载、截屏 PNG 编码、显示主屏回退、模拟 VDD 创建/镜像副屏布局（物理主屏保持主屏、虚拟屏位于右侧）/永不设主屏/收起与销毁、Windows 复制模式 VDD 克隆目标识别、VDD 管道 UTF-16LE 编码、IME 检测/切换、热键解析、target_pid 前台校验等；`tests/test_mirror_panel.py` 覆盖镜像面板 IPC 响应解包与错误透传；`tests/test_video_stream.py` 覆盖 DXGI 流服务缓冲、关键帧、OCR、窗口切换/输入事件与活动摘要。
- 跨平台测试覆盖 IPC 角色白名单、dry-run 诚实语义、MCP 工具清单（24 个）、Python/Node SDK、生命周期、看门狗、GUI 面板、Python/Node.js 打包清单与 Windows 构建脚本。
- 本机最近一次完整测试：**104 项测试中 103 项通过、1 项跳过**（macOS helper/OCR 相关）；Windows OCR 实机路径已单独验证。`_DEVMODEW` / `_MONITORINFOEXW` / `_DISPLAY_DEVICEW` 的 ctypes 尺寸分别核对为 220 / 104 / 840 字节。
- 通过 DSH MCP（`mcp__vinput__*`）在该机器上完成了鼠标移动/点击/拖拽、中文+英文文本输入、Ctrl+A 组合键、宏、等待、截图、OCR 与关键帧查询的端到端测试；重启 daemon 后通过 live IPC + Python SDK 调用 `mouse.wheel(-3)`，VS Code 编辑器实际滚动、返回 `injected=true`。
- 虚拟屏真实驱动路径已在本机 VDD 安装后完成 live 验收：daemon 通过 `display.create` 创建虚拟监视器并落到 `mode="mirror"`、`is_primary=false`；`display.status` 中物理主屏保持 `(0,0)` 主屏、VDD 位于右侧副屏；`SetDisplayConfig` 拓扑验证/应用和基线恢复均已验证。镜像面板真机测试（`tmp/test_mirror_panel_live.py`）覆盖窗口显示、关闭窗口自动拔掉 VDD、托盘回调重新拉起和主屏窗口渲染虚拟屏画面。`display.destroy` 与 screenshot 长链路已实测；独立副屏/混合模式仍未实现或验收。
- 直连视频流真机验收：Windows 切换为复制/全镜像模式后，`display.status` 为 `mode="mirror"`、`clone_mode=true`、`is_primary=false`；`system.status.video_stream` 为 `running`、`backend=dxgi_duplication`、`fps=15`、`buffer_len=30`；约 70 秒内累计 844 帧、50 个关键帧、59 个事件（50 关键帧 + 8 窗口切换 + 1 stream_started），窗口事件正确记录了 Chrome 知乎、资源管理器、镜像控制面板、系统托盘窗口等操作；全分辨率关键帧 OCR 相比 1280×720 预览 OCR 明显更可读。`tests/test_ipc_assembly.py` 的工具清单校验更新为 24 个。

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

### 5.1 这里的 daemon 是什么

本项目里的 **daemon 不是虚拟显示驱动，也不是后台系统服务**，而是 `vinput-agent daemon --live`（或
`python -m entrypoints.cli.main daemon --live`）启动的**长生命周期用户态 Python 守护进程**：

- 进程内创建 `AgentKernel`：加载配置、校验机器码基线、初始化显示/输入/IME/OCR/RAG/宏等适配器，并启动关键帧/OCR 管线、运动学 worker 和看门狗。
- 启动 `IPCServer`：Windows 下监听命名管道 `\\.\pipe\vinput-agent`，macOS/POSIX 下监听 Unix socket；为 `gui` / `mcp` / `script` 角色分别签发 token，并按角色限制方法。
- 通过 `--entry` 在同一个进程里选择对外入口：`daemon` 仅常驻等待信号；`cli` 提供交互命令；`mcp` 提供 MCP stdio/SSE；`gui` 提供网页控制面板；`all` 同时提供 IPC、GUI 与 MCP SSE。
- 多个 MCP/CLI/GUI 客户端都只是通过 IPC 连接这个 daemon，因此共享同一份显示目标、拦截状态、输入配额、录制状态和内核权限策略；不会出现多个进程各自抢钩子/各自创建虚拟屏。
- 在 Windows 上平台适配器在 daemon 进程内用 `ctypes` 直接调用 Win32；在 macOS 上 daemon 通过 `platform_iface/bridge.py` 拉起/管理原生 helper 子进程（如 `vscreen_display`、`vscreen_input`、`hotkey_daemon`），这些 helper 也不是本项目意义上的 daemon。
- daemon 停止时会关闭 IPC、停止各 worker/helper、恢复显示拓扑（包括移除本次创建的虚拟监视器）。

示例中 live daemon 启动后会在 stdout 打印 `daemon_ready` JSON；`daemon` 入口本身不提供 MCP 协议。DSH 的
config-only MCP bundle 连接的是这个已运行的 daemon，所以启动顺序必须是 "先 daemon，后 MCP 客户端"。

## 6. 已知限制

- 本机已安装签名 VDD（驱动版本 26.12.3.103）并通过实机验证 `mirror` 模式：live daemon 报告 `mode="mirror"`、`is_primary=false`，物理主屏保持主屏、虚拟屏位于右侧副屏；虚拟屏**永远不会被设为主屏**，`display.set_primary` 对虚拟屏返回 `forbidden`。未安装/被禁用 VDD 或布局失败的环境仍诚实回退 `primary_fallback`；`primary_fallback` 是真实主屏，不是虚拟屏。
- 虚拟屏能力依赖已安装的 VDD 驱动控制管道 `\\.\pipe\MTTVirtualDisplayPipe`；驱动未运行、被禁用或管道协议不兼容时自动回退主屏，并在返回的 `note`/`vdd_error` 中说明原因。
- `primary_fallback` 模式下 `display.virtual_width/height` 不会改变主屏分辨率；`mirror` 模式下通过 Win32 显示 API 请求的目标模式如果被驱动拒绝，会保留当前模式并明确提示。
- **多显示器适配尚未完成（严重缺陷）**：本软件几乎没有适配拥有一个以上显示屏的电脑；多显示器布局、坐标、截图与恢复均未完整验证，会明显影响正常使用。当前仅验收“单物理主屏 + 镜像虚拟屏”这一种组合，其他多屏组合不得视为稳定可用。
- **VDD 显示器命名尚未实现**：当前设备/监视器仍为 VDD 默认的 `Virtual Display Driver` / `Generic PnP Monitor`，不支持伪装为真实品牌显示器（需要自定义 EDID/设备名称，后续实现）。
- 无五笔输入源时 `ime_switch(wubi)` 返回 `unavailable`；`auto` 中文降级 Unicode 注入。
- SendInput 不能操作更高完整性级别窗口/UAC 安全桌面/锁屏；`target_pid` 校验只是前台进程门禁，不是完整性边界。
- Windows 退出密码框为 Tk 对话框，不是独立签名进程，安全边界弱于 macOS 的独立 `password_dialog`。
- Windows 机器码由环境组件组成（主机名/CPU/平台等），HWID 强度弱于 macOS IOKit 硬件序列号采集。
- 当前 `vision_mode` / ROI 仍为预留配置；Windows 复制/全镜像模式下的 `stream_fps` 直连视频流已实现（见 2.2），但扩展模式不自动启动视频流。视频流只保留内存环形缓冲，不落盘录像；当前流工具仅通过 MCP 只读接口和 IPC 管理接口访问。
- 直连视频流仅在 Windows 复制/全镜像（clone）模式下自动启动；Windows 此时只暴露一个共享输出，DXGI 无法单独选择 VDD 克隆目标。扩展模式下仍走 GDI 截屏/关键帧管线。
- `viewer_win.py` 目前仍是旧的预览窗口/AI 鼠标挂载状态控制器，不会真正显示窗口；真正显示镜像窗口的是独立进程 `entrypoints/gui/mirror_panel.py`（Tkinter + Windows 托盘），由 live daemon 自动拉起或 `panel` CLI 子命令启动。

## 7. 虚拟屏交互、权限、桌面 UI 与 watch 模式设计分析

> 状态：7.1 滚轮、7.2 内核侧平滑指针、Windows 复制/全镜像模式下的 DXGI 直连视频流已实现；**7.6 的 Windows mirror（镜像）模式和 7.7 的托盘镜像控制面板已部分实现并完成真机闭环**（虚拟屏永不主屏、窗口渲染、关闭收起、托盘重新拉起）；7.8（按进程提权）和 7.4/7.9 安全授权基线等仍待实现；7.3、7.5 等仍是设计分析。2026-12-28 设计决策中与 2026-12-29 补充冲突的部分以下方补充为准。2026-12-30 进一步决定：VDD 仅用于 Watch 模式，其他模式全部改用 GPU 采集现有显示输出（当前代码待落地，见下）。

本轮需求归纳（来自当前开发沟通）：

1. 补齐鼠标滚轮接口（已实现）。
2. 屏幕上显示“正在虚拟屏上操作”的可见标识，可用 .NET 或其他技术栈。
3. 申请使用屏幕的授权流程（屏幕采集/鼠标权限）。
4. 将虚拟屏显示到主屏：当前实现为镜像模式的独立镜像窗口（在主屏上的独立窗口中渲染虚拟屏内容），不是全屏系统级镜像；混合模式的预览窗口尚未实现。
5. 简单的非 Web 桌面 GUI（ImGui/Dear ImGui 可接受），带虚拟屏开启/关闭开关和模式选择。
6. watch 模式：由 AI 申请、向用户请求鼠标权限，把指针移动到目标虚拟屏；用户自己把目标窗口拖到虚拟屏；应支持混合与镜像模式。
7. 解决 Windows 鼠标瞬移：移动必须有过程，不能直接跳跃，速度/轨迹参考指针 DPI（内核平滑路径已实现；DPI 感知与高精度定时待完善）。
8. 启动时只让需要的进程申请管理员权限（例如 VDD 安装/控制 helper），而不是让 daemon、MCP bridge、GUI 等所有进程整体提权。
9. 恢复“启动时需要用户密码认证”的行为；启动时除非用户操作/允许，AI 不能自行调用 MCP。
10. 向用户说明 VDD（IddCx 虚拟显示驱动）的下载位置。

**已确认的设计决策（2026-12-28）：**

- 显示模式分为 **混合模式**、**镜像模式**（默认；2026-12-30 起 VDD/镜像仅 Watch 使用，见下方最新补充）和实验性的 **保密模式**。原“主屏独占模式”改称“镜像模式”：虚拟屏与主屏保持镜像关系，主显示器显示信息，同时 AI 使用虚拟屏采集数据流；配置优先使用“镜像模式”名称。
- 混合模式下虚拟屏作为独立显示器，并在主屏打开预览窗口（尚未实现）；镜像模式当前由独立镜像窗口渲染虚拟屏内容，窗口在虚拟屏开着时必须存在，不是全屏系统级镜像。
- AI 切换模式或执行屏幕操作必须逐次获得用户授权；每次需要操作屏幕都需要授权，不能用会话级一次性授权覆盖后续操作。MCP 调用失败必须返回直观、可解释的错误信息。
- 启动时处于锁定状态，除非用户操作或明确允许，AI 不能调用 MCP；恢复启动密码认证。
- 自动锁定可由用户按“次数”或“时长”配置，锁定后需要密码解锁；时长按 **AI 无任务持续时间** 与 **虚拟屏采集停止时间** 计算。次数阈值的具体计数对象需在实现前细化。
- 镜像实现策略：**软件镜像仅在使用 GPU 采集时采用**；否则使用 Windows 原生镜像；若得不到权限，则回退到用户手动切换。
- 保密模式先作为 TODO：主屏不显示任何内容（黑屏）、断开鼠标输入、键盘只允许输入密码，密码正确后回到镜像模式；该模式未完善，只用于虚拟机测试，设置中不允许开启。
- watch 模式不再限定只能在混合模式使用，镜像模式下也应可用（例如用户需要记录内容时）。
- 设置窗口不得被 AI 通过 MCP 操控；技术隔离实现简单就做，否则在提示词中明确禁止 AI 操作设置窗口。
- 任务目标/时间线、倒计时和 HUD 暂不实现，先保留 TODO。倒计时 HUD 参考 QQ 音乐桌面歌词，可移动、可锁定。目前任务交互只做“人类独占”和“AI 独占”，混合打断在操作面板上标注“（维护中）”且不可选择。

**2026-12-29 补充与修正（优先于上述旧描述，来自用户 m05218）：**

- 虚拟显示器**绝不能且绝不能被设为 Windows 主显示器**。此前“去掉 primary_fallback 后把 VDD 当主屏”的实现已废弃：`display.set_primary` 对虚拟屏返回 `forbidden`，daemon 启动时校验 `mode=mirror` 且 `is_primary=false`，否则拒绝启动。
- 当前阶段**只实现并验收 mirror（镜像）模式**，不再使用/验收“副屏模式”。实现方式为：VDD 作为非主屏扩展桌面存在，物理主屏保持主屏；独立托盘镜像控制面板必须在物理主屏的窗口中渲染虚拟屏内容（两边都要有输出）。只要虚拟屏开着，这个镜像窗口必须存在。
- 虚拟屏必须能“收起来/拔下来”：通过 `display.release` 发送 `SETDISPLAYCOUNT 0` 拔掉 VDD；关闭镜像窗口时自动收起 VDD（否则违反“开着必须有窗口”），但托盘图标保留；点击托盘图标重新拉起镜像窗口和虚拟屏。
- 镜像控制面板是独立进程，必须可关闭/可重新唤起：关闭窗口后进程不退出、托盘图标仍在；托盘菜单/点击可重新打开面板（并重新启用镜像）；另有退出控制面板入口，退出时先收起 VDD。
- 虚拟显示器命名（伪装成真实存在的显示器品牌）目前**尚未实现**，需要自定义 EDID/设备名称，列入 TODO。
- README 必须显著标出：本软件**几乎没有适配拥有一个以上显示屏的电脑**，这是明显影响正常使用且当前无法解决的严重缺陷。该警告已写入 README 顶部及已知限制。
- 每次测试前仍必须先显示由 `scripts/test_countdown.py` 提供的 10 秒置顶倒计时（用户 m03948 约定）。

**2026-12-30 显示后端分工（优先于前述默认显示模式描述）：**

- 显示后端职责分离：**只有 Watch 模式需要并创建 VDD 虚拟屏**（额外一块显示器）；普通、heavy-duty 及其他非 Watch 模式的视觉采集不再创建 VDD，统一使用显卡端采集当前 Windows 输出（DXGI Desktop Duplication；macOS 使用其原生采集）。
- Watch 退出、被取消、超时或收起时，必须立即停止采集并发送 `SETDISPLAYCOUNT 0` 收起 VDD；Watch 下“VDD 永不设为主屏、VDD 开着时必须有镜像窗口、托盘可重新拉起”的约束继续有效。
- 因此，此前“镜像模式是默认模式”“daemon 启动即自动创建 VDD”是阶段性历史描述；目标架构把 VDD 生命周期绑定到 Watch 会话，普通模式不依赖 VDD。**当前代码仍会在 daemon 启动时自动 `display.create`，且 DXGI 流只在 Windows clone 模式自动启动；该收敛与普通模式 GPU 采集尚未实现，列为待实现和测试项。**
- VDD 只解决“多一块独立显示器”，不保证规避反作弊或采集检测；GPU 采集同样不等同于不可检测，检测风险需按实际软件和安全模型验证（另见威胁分析相关文档）。

### 7.1 鼠标滚轮接口（已实现）

链路与接口：

- MCP 工具：`mouse_wheel`，参数 `delta_y`（默认 1，滚轮“格”数，正数向上/向前）和 `delta_x`（默认 0，横向滚轮，正数向右）。
- IPC 方法：`mouse.wheel`。`delta_y`/`delta_x` 同时为 0 会被拒绝。
- Python SDK：`Client.mouse_wheel(delta_y=1, delta_x=0)`；Node SDK：`client.mouseWheel(deltaY=1, deltaX=0)`；`SchedulerAPI.wheel(...)` 同步支持。
- Windows：`WindowsInputAdapter.mouse_wheel()` 用 `MOUSEEVENTF_WHEEL`（`0x0800`）和 `MOUSEEVENTF_HWHEEL`（`0x1000`）各发一个 `_INPUT`，`mouseData = delta * 120`（Win32 标准一格）。两轴同时非零时一次 `SendInput` 提交两个事件。
- macOS：`vscreen_input --wheel <dy> [--wheel-x <dx>]`；使用 `CGEvent(scrollWheelEvent2Source:units:.line,wheelCount:2,wheel1:dy,wheel2:dx,wheel3:0)`，支持 `--target-pid` 前台安全门。
- dry-run：内核返回 `status="dry_run"`、`injected=false`、计划中的 `delta_y`/`delta_x`，不调用平台注入。
- 测试：`test_windows_platform.py::TestWindowsInputAdapter.test_mouse_wheel_uses_send_input` 校验两个输入事件和零值拒绝；MCP 测试校验工具清单 24 个并且 dry-run 只返回计划值。完整测试 76 项（75 通过、1 个 macOS 跳过），含镜像模式平台测试、克隆拓扑、直连视频流与镜像面板 RPC/视图选项测试。

限制：

- 已在真机通过 Python SDK → live IPC 调用 `mouse.wheel(-3)`，VS Code 编辑器实际滚动且返回 `injected=true`；尚未通过重启后的 DSH MCP 工具列表做端到端验证（旧 bridge 进程仍缓存 18 工具，需重启/重载 MCP 客户端）。macOS Swift 代码尚未在 mac 上编译验证。
- 滚轮单位是“行/格”，不保证所有应用按相同像素滚动；需要应用按行滚动时的倍数由 UI/业务层决定。
- 横向滚轮在大量应用中无效，属于应用自身支持范围。
- 因为工具清单在 MCP 客户端启动时声明，已运行的 DSH MCP bridge 需要重启/重新加载后才会出现 `mouse_wheel` 工具；daemon 也需要重启加载新内核代码。

### 7.2 Windows 鼠标瞬移与 DPI 平滑移动

**状态：** 内核侧已完成统一平滑指针：`mouse.move`、`mouse.click`、`mouse.drag` 都走多帧路径，click/drag 会先平滑移动到目标/起点；新增配置 `mouse.motion_mode/speed_px_per_sec/min_duration_ms/max_duration_ms/steps_per_second` 与 MCP 可选 `motion_mode/steps` 参数；`mouse.motion_mode="instant"` 供确定性测试使用。已在重启后的 live daemon 上用可见测试窗验证平滑 click/drag（click 走 137 点/约 2.59 秒，drag 先走 28 点接近、再 49 点拖动/约 1.12 秒，`injected=true`）。Windows Per-Monitor DPI 感知、`timeBeginPeriod(1)` 定时精度和 macOS 真机验证仍未实现。

**实现前的问题（历史记录）：**


- `mouse.move` 已经使用 `behavior/bezier.py` 的 Bezier 路径（`kernel.py` 生成本地路径，Windows 通过 `WindowsInputAdapter.mouse_move_path()` 逐点 `SendInput` 绝对坐标并 sleep），这条路径本身是分步的。
- 但 `mouse.click` 是瞬移：内核直接调用 `bridge.inject_click(x, y)`；Windows `mouse_click()` 在点击前调用一次 `mouse_move(x,y)`（单次绝对坐标 SendInput），macOS `--click` 用 `CGWarpMouseCursorPosition` 直接挪到坐标再点击。用户看到的“瞬移”主要来自点击以及拖拽起点。
- `mouse.drag(from_x, from_y, to_x, to_y)` 虽然生成了路径，但第一个点是调用方指定的 `(from_x, from_y)`；如果当前指针不在该点，第一帧仍然会跳过去。随后才按下左键并移动。
- Windows 坐标与 DPI 相关：当前 `input_win.py` 通过 `GetSystemMetrics(SM_XVIRTUALSCREEN/SM_CXVIRTUALSCREEN ...)` 做虚拟桌面绝对坐标归一化，但进程没有显式设置 Per-Monitor DPI 感知。进程若是 DPI-unaware，系统会对坐标/度量做虚拟化，在混合 DPI 多显示器下可能出现偏移；这一点目前没有实机矩阵测试。
- macOS `CGEvent`/`CGWarp` 使用屏幕“点（point）”坐标；Retina 物理像素是点的 2 倍。API 对外应明确各平台坐标单位，不能把 Windows 物理像素和 macOS point 混为一谈。
- “鼠标 DPI”通常指物理鼠标传感器 dpi，Windows 没有稳定的公开 API 读取具体硬件 dpi；系统提供的是指针速度/加速（`SPI_GETMOUSESPEED`、`SystemParametersInfo`）与显示器 DPI。实现时建议把“参考 DPI”解释为 **显示器 DPI + 可配置的屏幕空间速度基准**，不要把物理 dpi 当作可读取值。

**实现方案（1–3、8 已落地，4–7 待做）：**

1. 在平台层统一指针运动路径，所有会改变指针位置的语义都经过同一个平滑移动器：`move`、`click(x,y)`、`drag(from,to)`、`wheel` 前定位、watch 模式指针迁移。
2. `click`/`drag` 先沿 Bezier 路径把指针从当前位置移动到目标（至少 N 个中间点；按 60–120Hz 或 `mouse.speed_px_per_sec` 决定总时长，默认最小 ~80ms；极短距离可少于 80ms 但仍至少 2 帧），再按下/抬起；不可在 `mouse_click` 内偷偷调用单帧 `mouse_move`。
3. `drag` 的 `from_x/from_y` 若存在，应先平滑移到起点；若调用方没有提供 from，可从当前位置开始。鼠标按下后即使异常也必须 `finally` 释放。
4. Windows 设置进程级 Per-Monitor V2 DPI 感知（`SetProcessDpiAwarenessContext`，兼容旧系统的回退方案），所有布局/截图/输入统一使用物理像素，并在文档和 MCP schema 中声明。macOS 使用 point 坐标并注明 Retina 关系。多显示器不同缩放需要实机测试坐标映射。
5. 改善 Windows 定时精度：默认 `time.sleep(0.001)` 在 Windows 上可能因 15.6ms 定时器粒度变成更长的间隔，导致轨迹不均；运动期间可短时使用 `timeBeginPeriod(1)`，结束后恢复，或使用高分辨率等待。需要在笔记本电源模式下测试性能影响。
6. 轨迹速度/时长可读取 `behavior/kinematics.py` 的用户画像（速度均值/方差、加速曲线、Bezier 控制点偏移），并乘以显示器 DPI 比例；DPI 比例只改变屏幕像素速度，不改变逻辑时长/人类化随机性的含义。
7. Windows 绝对坐标 SendInput 是否受系统“提高指针精确度”影响、以及与硬件 dpi 无关这一点，需要实机录制轨迹验证；若绝对模式仍产生非线性，可改用相对移动事件并做终点校正。
8. 提供配置项：`mouse.motion_mode = "human" | "instant"`（默认 human）、`mouse.speed_px_per_sec`、`mouse.min_duration_ms`、`mouse.max_duration_ms`、`mouse.steps_per_second`，供自动化和测试选择可重复的 deterministic 模式。

**本次落地（2026-12-28）：**

- `behavior/bezier.py` 新增 `generate_motion_path(...)`：支持 `human`/`instant` 两种 motion_mode、`bezier`/`linear` 两种 style、显式 `steps` 或 `steps_per_second`、按像素速度缩放总时长、最短/最长时长限制；旧 `generate_mouse_path` 保留。
- `mouse.move`、`mouse.click`、`mouse.drag` 在内核全部统一经过该平滑路径：click 先平滑到目标再点击，drag 先平滑到 `from` 再按下移动；instant 模式跳过前置路径。修复了 dry-run 提前修改 cursor 的问题。
- 配置增加 `mouse.*` 五项（`config.py`、`config.example.yaml`），MCP schema 为 move/click/drag 增加可选 `motion_mode`、`steps`；`tests/test_core.py` 和 `tests/test_lifecycle.py` 新增路径/配置/生命周期测试，全量 76 项（75 通过、1 个 macOS 跳过）。
- 已重启 live daemon 并完成真机平滑指针验证：测试窗位于屏幕中央，先显示 10 秒置顶测试倒计时；随后 `mouse.click(1128,555)` 生成 137 个路径点、耗时约 2.59 秒，`mouse.drag(948,655→1308,655)` 生成 28 点接近 + 49 点拖动、耗时约 1.12 秒，均返回 `injected=true`，最终 cursor 位于拖拽终点 `(1308,655)`。测试倒计时工具为 `scripts/test_countdown.py`，可作为后续真机测试前的固定前置步骤。

**仍未落地（4–7）：** Per-Monitor V2 DPI 感知、高精度定时器、Kinematics 速度与 DPI 比例结合、绝对坐标/相对坐标实机轨迹验证与最终验收。

验收：录制每次指针事件的时间戳/坐标序列，断言相邻帧最大位移不超过阈值（除非显式 instant）；在 100%/125%/150% 多显示器上验证点击/拖拽落点误差 ≤1px；在远程桌面/虚拟机等环境做降级验证。

### 7.3 “正在虚拟屏上操作”的屏幕状态标识

**目标：** 用户必须随时知道 AI 是否在查看/操控虚拟屏、何时在等待授权，而不是只在日志里可见。

**候选技术栈：**

| 方案 | 优点 | 缺点 |
|---|---|---|
| .NET 8 WPF / WinForms（Windows 优先） | 原生托盘/顶层窗口/DPI/多显示器支持成熟；与命名管道、UAC helper 配合好；现有机器已装 .NET | 引入 .NET 运行时或 self-contained 发布；Windows-only |
| .NET Avalonia | 同一套 C# 可跨 Windows/macOS | 额外框架依赖；Windows 透明点击穿透/镜像性能需验证 |
| Dear ImGui + GLFW/D3D11（Win）/Metal（macOS） | 轻量、绘制 overlay 快、跨平台 | 需要 C++ 工具链与原生代码维护；托盘/无障碍/输入法/系统对话框都要自己补；高 DPI 与 IME 细节多 |
| Python Tkinter | 零额外依赖 | 透明/置顶点击穿透/高帧率渲染/系统集成都弱；仅适合原型 |
| Electron/Web | UI 开发快 | 用户明确要求非 Web GUI；包体/内存/攻击面偏大，排除 |

**建议：** 优先 .NET 8 的原生桌面方案（WPF 负责 overlay/混合模式预览窗口，WinForms 或 WPF 控制中心），若要求 Windows/macOS 同一套 UI 代码再选 Avalonia。Dear ImGui 仅在需要高性能游戏式 overlay 时作为可选补充，不建议作为权限弹窗/系统托盘的唯一实现。

**状态标识设计：**

- 独立 UI 进程（见 7.7），不由 daemon 在自身线程里画窗口；通过 IPC 订阅/轮询 daemon 状态。状态至少区分：`idle`、`screen_viewing`（只截屏/OCR）、`pointer_control`、`keyboard_control`、`watch`、`awaiting_permission`、`locked`、`virtual_display_on`。
- 浮层窗口属性：`WS_EX_LAYERED` + `WS_EX_TRANSPARENT`（鼠标穿透）+ `WS_EX_NOACTIVATE`；置顶、不抢焦点、不出现在任务栏；按显示器 DPI 缩放；位置可配置（默认主屏顶部中央或右下角）。
- 窗口使用 `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)`（Windows 10 2004+）尽量从本项目自己的截图/OCR/关键帧管线中隐藏，避免“AI 看到自己的状态标识”影响识别；若驱动/系统不支持则记录并降级。混合模式预览窗口若需要向用户显示标识，应在预览窗口的 UI 层单独叠加，而不是依赖被排除的桌面浮层。
- 需要显示角色/来源（MCP/脚本/UI）、目标显示器、会话时长和当前权限范围。普通状态变化可淡出，授权等待/watch 必须持续显示。
- 提权与遮挡限制：普通完整性级别的置顶窗口会被更高完整性级别窗口覆盖（例如以管理员运行的终端）；若必须覆盖所有窗口，需要签名并使用 `uiAccess=true` 的 UIAccess 进程或其它更高权限组件，这属于后续签名/部署工作，当前不默认启用。
- 安全：标识/控制中心不通过 MCP 暴露关闭接口；AI 的工具只能读状态，不能自行隐藏标识或批准权限。UI 进程崩溃时 daemon 仍应保留授权状态；UI 恢复后重新显示。
- 与显示模式的配合：镜像模式下主屏全屏显示镜像内容，状态标识/HUD/授权弹窗必须由独立 UI 叠加在物理主屏上，并通过 `WDA_EXCLUDEFROMCAPTURE` 等手段避免被虚拟屏采集/镜像到自身画面中；混合模式下标识显示在物理主屏。**保密模式要求主屏完全黑屏，不显示状态标识、预览或 HUD**；该模式下用户如何感知状态并输入密码需要实现前设计（TODO）。watch/等待授权状态必须持续可见，混合/镜像模式下不能只靠日志。

**待确认：** 标识是固定在主屏，还是同时出现在虚拟屏上；需要哪些视觉样式（文字/图标/颜色/透明度）；是否要求覆盖管理员窗口。建议 v1 固定主屏、不覆盖管理员窗口、文字+颜色状态。

### 7.4 屏幕使用授权、启动锁定与自动锁

**现状：**

- IPC 的角色（`gui`/`mcp`/`script`）决定了可调用方法，`core/session.py` 黑白名单区分只读与修改；MCP 的 `mcp` 角色 token 在 live 模式下可以直接调用 `screen.screenshot`、`screen.ocr`、`mouse.*`、`key.*`（受 `target_pid` 与限流约束），没有逐次用户同意。
- `dry_run` 是运维配置，不是用户授权；`security.*` 默认被 MCP 禁止，退出/改密码要密码；热键密码框不是独立签名进程（已知限制）。
- 启动时当前不验证密码（见 7.9），也没有“每次屏幕操作都要授权”的流程。`_load_password_config()` 在 auth 文件异常时会回退默认 PIN `0000`，不能作为生产安全默认值。
- Windows 本身没有类似 macOS TCC 的“屏幕录制授权”弹窗；应用层同意属于软件策略，不是操作系统安全边界。

**已确认的授权策略：**

1. **启动锁定**：live daemon 启动后默认处于锁定状态；在用户通过本机原生 UI/CLI 输入密码解锁，或用户明确允许之前，AI/MCP 不能调用屏幕与输入能力（至少拒绝截图/OCR/镜像、指针移动/点击/滚轮、键盘注入、显示模式切换）。除非用户操作或明确允许，AI 不能自行调用 MCP。dry-run 可免锁，但不得作为 live 默认。
2. **逐次屏幕操作授权**：解锁不等于永久授权。每次 AI/MCP 需要操作屏幕（截屏、OCR、预览/镜像采集、指针移动、点击、拖拽、滚轮、键盘输入、显示模式切换）都必须通过本机 UI 发起授权请求并获得用户批准；不能用会话级一次性 grant 覆盖后续操作。用户直接在 UI 中的操作可按 UI 自身权限处理，不走 AI 的 MCP 授权。
3. **逐次请求流程**：AI 通过新 IPC（如 `permission.request`）提交请求并只得到 `pending` 状态，不能自动批准。独立原生 UI 在主屏弹出确认（显示调用方/会话、scope、目标显示器、持续时间/次数），用户点击同意或拒绝后 daemon 才执行该次操作或建立限时上下文。
4. **审批防自批准**：审批提示出现期间暂停或拒绝所有 AI 向审批 UI 的输入注入；审批 UI 放在物理主屏/受保护窗口，而不是可能被 AI 控制的虚拟屏。审批由独立 UI 进程负责，daemon/MCP 不能调用 `permission.grant` 或伪造用户同意。更强的隔离需要签名 UIAccess/特权 helper 或 macOS TCC，仍需声明“本授权是软件策略，不是内核级隔离”。
5. **自动锁定**：用户可设置“多少次”或“多长时间”后自动锁定；锁定后必须输入密码才能继续。时长阈值按两类空闲计时：**AI 无任务持续时间**、**虚拟屏采集停止时间**。次数阈值的计数对象（屏幕操作次数、AI 任务次数等）和两类时间是否任一触发需在实现前固定。触发后立即停止采集/输入并清除临时授权；解锁后仍需逐次授权。
6. **结构化错误**：MCP 调用因锁定/授权失败时必须返回直观、可解释的错误，方便 AI 第一时间理解原因。建议字段：`status`/`code`、面向 AI 的说明（`message`）、`hint`、`retryable`、`state`；示例错误码：`startup_locked`、`auth_required`、`permission_required`、`user_denied`、`permission_expired`、`display_mode_requires_approval`、`settings_ui_locked`。不要把授权拒绝伪装成工具网络错误。
7. **watch 等连续会话**：每次开始 watch / 持续采集都需审批；授权应限定会话 id、显示器/模式、scope 与有效期，停止/超时/切模式后失效。连续采集不能借一次批准无限续期。
8. **身份与安全边界**：当前 MCP 所有 DSH 工具共用一个 `mcp` token；至少记录/显示 MCP bridge PID、cwd、connection/session id，并在授权中绑定会话。Windows 没有 TCC 等价保护，以上只是软件策略；退出/改密码继续要求密码验证，失败锁定复用 `security/password.py`。
9. **存储与审计**：授权/拒绝/撤销/自动锁状态存于受当前用户 ACL 保护的状态文件（不放明文密码）；每次决策写日志，UI 可查看并撤销。macOS 保留系统 TCC（Screen Recording / Accessibility）作为真正的 OS 边界，应用层授权只作为额外提示。
10. **设置窗口隔离**：AI 不得通过 MCP 操控设置窗口。优先做最小技术隔离：设置窗口不暴露 MCP 方法、只能在物理主屏由真实用户输入打开、设置/授权/密码窗口打开时暂停 AI 注入；技术隔离如果实现复杂就放弃该部分，改为在提示词中明确禁止 AI 操作设置窗口。

**实现落点（尚未实现）：** 在 `core/session.py` 增加 scope/session 集合与检查；`AgentKernel` 分发前校验启动锁、自动锁与授权；新增原生 UI 角色（如 `ui`）与 `permission.*` / `lock.*` IPC；为 24 个 MCP 工具标注所需 scope。记录授权记录、过期与撤销的审计日志。错误码集合在实现阶段固定并在 MCP schema/文档同步。

### 7.5 watch 模式

**已确认范围：**

- watch 由 AI 申请，经用户逐次授权后开始；**不再限定仅混合模式，混合模式与镜像模式均可使用**（例如用户需要记录内容时）；保密模式不可用。
- v1 采用观察模式语义（A）：AI 只获取虚拟屏画面/OCR/关键帧并保持状态标识，不自动点击或键入；鼠标权限仅用于把指针平滑迁移到虚拟屏或窗口（需单独授权）。用户保持物理鼠标，自行把目标窗口拖入虚拟屏；watch 期间不启用低级输入拦截，避免抢走用户输入。
- 进入、退出和每次屏幕操作都要经过 7.4 的授权流程；watch 是一个有会话 id、目标模式/显示器、scope 与超时的会话状态，不能一次性长期授权。
- **显示后端（2026-12-30）：** Watch 是唯一需要 VDD 的模式。进入 Watch 时按需启用 VDD 虚拟屏（仍绝不设为主屏，必须有镜像窗口）；退出、撤销或超时立即收起 VDD。非 Watch 模式不创建 VDD，直接使用显卡端采集现有显示输出。

**v1 流程草案：**

1. AI 调用 `watch.request`（或 MCP `watch_start`），声明目标模式/显示器、只读/需要指针、超时。daemon 创建待审批请求，不能自动开始。
2. UI 请求权限：至少 `screen.capture` + `watch`；如需指针迁移再加 `pointer.move`。用户逐次批准后进入 watch。
3. daemon 将截屏/OCR 目标绑定到虚拟屏（而不是 `primary_fallback`），状态标识常亮；如授予 `pointer.move`，把指针用平滑轨迹移动到虚拟屏指定位置/中心，不发送按键/点击。
4. 用户用物理鼠标把目标窗口拖入虚拟屏；混合模式下也可使用预览窗口。daemon 可通过 Windows `EnumWindows` + `MonitorFromWindow` 检测落在目标虚拟屏上的新窗口，记录 pid/hwnd 供状态显示或可选按窗口截屏；不自动移动用户窗口。
5. watch 默认不启用 `input.intercept_on`；若后续要 AI 控制，再通过单独逐次授权进入控制能力（B 模式不在本阶段范围）。
6. 退出/撤销/超时：停止采集循环、收起由 Watch 创建的 VDD（发送 `SETDISPLAYCOUNT 0`）、隐藏镜像窗口（托盘保留）、恢复先前截屏目标、若之前移动了指针且用户同意则平滑移回原位置、清理 watch 状态并记录日志。
7. 数据：新增 `watch.start/stop/status`（或使用通用 permission + session），UI/MCP 读取状态；返回结构化状态和错误（见 7.4）。

**镜像模式下的注意事项：** 物理屏显示镜像内容，AI 从虚拟屏采集；必须避免 AI 的输出/状态信息覆盖用户正在查看或记录的内容。**风险：** 物理用户和 AI 同时操作指针会发生冲突，watch 期间 AI 不注入按钮/键盘；窗口检测需要排除项目自己的 UI/预览窗/不可见窗口。macOS 无 VDD 时无法把窗口拖入独立虚拟屏，跨平台实现后续补充。

### 7.6 显示模式：混合、镜像与保密模式

用户已确认删除旧的“主屏独占模式”解释。当前实现状态：镜像模式已按 2026-12-29 补充要求实现为“虚拟屏非主屏 + 物理主屏上的独立镜像窗口 + 托盘控制面板”；混合模式与保密模式仍为设计/TODO。**按 2026-12-30 决定，VDD/镜像显示形态只保留给 Watch 模式；非 Watch 模式不创建 VDD，直接使用 GPU 采集现有输出。**三种 VDD 显示模式定义如下：

| 模式 | 画面关系 | 预览窗口 | watch | 状态 |
|---|---|---|---|---|
| 混合模式 | 虚拟屏作为独立显示器；主屏打开预览窗口 | 显示 | 支持 | 设计，未实现/未验收 |
| 镜像模式 | 虚拟屏永不设为主屏，物理主屏保持主屏；独立托盘镜像窗口将虚拟屏内容渲染到物理主屏 | 独立镜像窗口（必须显示，非全屏系统镜像） | 支持 | **Watch 模式下使用 VDD；已部分实现并验收（非 Watch 模式不默认启用 VDD）** |
| 保密模式 | 主屏不显示任何内容（黑屏）；断开鼠标；键盘只允许输入密码，密码后回到镜像模式 | 不显示 | 不支持 | 未完善 TODO，仅 VM，设置中不可开启 |

- 配置/界面优先使用名称“镜像模式”，描述为“主显示器显示信息，同时ai使用虚拟屏采集数据流”。原“主屏独占模式”名称废弃。
- **模式切换**：AI 必须向用户请求并在获得逐次授权后才能切换；用户可以直接在本机 UI 切换。切换完成前后由状态标识和 UI 明确显示当前模式。
- **旧“主屏独占”的风险**：如果只是把虚拟屏设为 Windows 主显示器，物理屏可能失去可见桌面、难以切回。因此虚拟屏**绝不能设为主屏**；当前实现始终让物理主屏保持 `(0,0)` 主屏，并有明确、始终可用的收起（`display.release`）和托盘重新拉起入口。
- **当前实现路径（2026-12-29）**：镜像模式现在有两条采集路径。1）扩展模式下 `platform/windows/displayconfig_win.py` 把虚拟屏放在物理主屏右侧副屏，`entrypoints/gui/mirror_panel.py` 在该情况下回退 `screen.screenshot(virtual=True)` 轮询虚拟屏画面；2）Windows 用户切换为“复制/全镜像”时，VDD 成为共享输出的克隆目标（`VDD by MTT` / `DISPLAY#MTT1337`），daemon 在 `display.create` 中自动启动 DXGI Desktop Duplication 视频流，面板改用 `screen.stream_frame` 取帧。两条路径都在主屏独立窗口中渲染；虚拟屏开着时窗口必须存在，关闭窗口会调用 `display.release` 拔掉 VDD 并隐藏到托盘，托盘点击重新拉起。此前设想的“GPU 采集软件镜像 / Windows 原生全屏镜像”尚未作为软件功能实现，Windows 复制模式本身由系统/用户配置，不得宣称软件自己实现了全屏系统级镜像。**待修正（2026-12-30）：** 目前 daemon 启动仍自动调用 `display.create` 并拉起镜像/VDD，这与“仅 Watch 使用 VDD”的目标冲突；后续必须将 VDD 的创建/释放收敛到 Watch 生命周期，普通模式不创建 VDD。
- **镜像内容与限制**：当前镜像窗口是普通窗口，不是全屏系统级复制。Windows 复制/全镜像（clone）模式下，窗口内容来自 DXGI Desktop Duplication 直连视频流（15fps 环形缓冲、全分辨率关键帧 OCR、前台窗口/输入事件），不是截图轮询；扩展模式仍回退 GDI 截屏。混合模式才规划为“独立虚拟屏 + 主屏预览窗口”，尚未实现；全屏原生镜像/GPU 合成、预览窗口交互、音频/光标显示等仍属后续任务。
- **混合模式预览技术说明**：Windows 复制/全镜像模式已通过 DXGI Desktop Duplication 直连流实现高帧率采集（`screen.stream_*`，不依赖截屏轮询）；扩展模式仍使用 GDI 截屏，混合模式的独立虚拟屏 + 主屏预览窗尚未实现。预览窗口只采集虚拟屏，虚拟屏不存在/关闭时应显示未连接状态并停止 worker。
- **输入与坐标**：当前镜像窗口只负责渲染展示，不接收/转发鼠标键盘输入；AI 的注入目标仍是虚拟屏坐标。混合模式预览窗是否允许用户直接操作虚拟屏、是否显示光标/音频等交互细节属于后续待定项；如支持，坐标需按缩放/黑边换算并区分用户操作与 AI 注入。
- **保密模式（TODO）**：主屏黑屏、鼠标输入断开、键盘只能向密码框输入，正确输入密码后回到镜像模式；当前不完善，只作为 TODO/实验设计，不提供在设置中开启，仅虚拟机验证。普通用户态输入钩子无法可靠拦截 Ctrl+Alt+Del，不能把该模式当作 OS 级安全边界。是否允许 AI 在保密模式下继续采集/操作仍待实现前明确。
- **无 VDD 时**：目标架构下非 Watch 模式不需要 VDD，直接使用 GPU 采集现有输出；Watch 模式若无可用 VDD/虚拟屏，必须返回明确错误并停止，不能宣称已建立独立虚拟屏。现有 `primary_fallback` 仅为旧实现/采集回退语义，需随 Watch 化调整。
- **授权**：镜像预览/采集、镜像模式切换以及每个屏幕操作都纳入 7.4 的逐次授权；设置窗口、状态标识、密码框只在物理主屏由独立 UI 显示。

### 7.7 非 Web 桌面 GUI 与虚拟屏开关

**当前已实现 v0（2026-12-29）：**

- `entrypoints/gui/mirror_panel.py` 是当前独立控制面板进程：Tkinter 镜像窗口 + Win32 托盘图标；通过 `gui` token 连接 daemon，调用 `display.status` 并优先用 `screen.stream_frame` 读取 DXGI 视频流帧，流未运行时回退 `screen.screenshot(virtual=True)` 轮询，并用 `display.release` 收起虚拟屏。
- 关闭窗口时会先收起虚拟屏（`display.release`）再隐藏到托盘，进程和托盘图标保留；点击托盘图标会重新拉起镜像窗口并恢复镜像（`display.create`）。托盘菜单还提供“退出控制面板”，退出前同样先收起虚拟屏。
- 当前面板窗口支持自由调整大小，预览画面使用 Pillow 按 Canvas 尺寸等比缩放；工具栏“画面来源”可选择“15fps 实时视频”（`screen.stream_frame`）或“仅显示事件抓取”（`screen.stream_keyframes` 最新关键帧，显示关键帧原因、窗口标题与 OCR 文本）。事件模式没有新关键帧时保持等待提示，不会重复渲染同一事件。
- live daemon 准备完成后会自动以 detached 子进程拉起该面板；设置环境变量 `VINPUT_NO_MIRROR_PANEL=1` 可禁用它，也可手动运行 `python -m entrypoints.cli.main panel --socket-path ... --token-dir ...`。当前面板只覆盖镜像模式、虚拟屏开关/收起、托盘图标与退出；下列完整 UI 规划（权限、模式切换、设置窗口、自动锁等）尚未实现。
- 已实测：关闭镜像窗口会调用 `display.release` 收起 VDD、模式回到 `primary_fallback`、托盘图标保留；点击托盘可重新拉起镜像并恢复 VDD 副屏；`Shell_NotifyIconGetRect` 验证托盘图标可见（矩形 `2271,1392–2303,1440`）。
- **2026-12-30 目标调整（尚未实现）：** 上述“daemon 启动自动拉起面板并创建 VDD/进入镜像”的流程属于 v0 现状；按最新分工，VDD 只在 Watch 会话中创建/启用，非 Watch 模式不创建 VDD，直接使用 GPU 采集。托盘进程是否常驻、镜像窗口何时显示需随 Watch 生命周期重新设计。

**完整 UI 进程模型（规划，尚未实现）：**

- 新增独立 `vinput-ui` 原生桌面进程（而非 WebView/Electron），通过本地 IPC 连接 daemon。daemon 仍是唯一拥有内核/输入/显示状态的进程；UI 不直接调用 Win32 驱动控制。
- 需要新增 UI 专用角色（例如 `ui`）及受限方法集：读取/订阅状态、请求虚拟屏开关与模式切换（`display.create`/`destroy`/`restore_primary`）、`permission.*` 的 UI 侧批准（仅 UI 进程有的权限）、watch 开关/状态、安全解锁（密码）、自动锁配置。不要把通用输入/安全 exit 权限授予 UI 以外的新角色；`gui` 是现有网页面板角色，可保留但默认仅 localhost。当前 mirror panel v0 仍使用现有 `gui` token，尚未引入 `ui` 角色。
- UI 与 daemon 之间的连接必须校验本机用户（命名管道 ACL、Unix socket 0600 等），token 文件仅当前用户可读；MCP 客户端不能冒充 UI。UI 到 daemon 的连接失败时显示只读离线状态，不自动提权/自动安装驱动。
- 设置窗口只接受物理用户的真实输入，不向 MCP 暴露设置方法；设置/授权/密码窗口打开时暂停 AI 注入（技术隔离能简单实现就做，否则在提示词中明确禁止 AI 操作设置窗口，见 7.4）。

**虚拟屏开关：**

- 开：用户点击「开启虚拟屏」→ UI 调 `display.create`（或新的受控 `display.set_enabled(true)`）→ daemon 使用 VDD 管道/平台适配器创建监视器；等待 `ready`，若失败显示明确错误（驱动缺失/管道不可用/模式被拒绝）。成功后按模式进入：默认镜像模式；若用户选择混合模式，则自动打开预览窗口（预览窗口只在混合模式可用）。
- 关：当前 mirror 模式的收起由镜像面板调用 `display.release`（daemon → bridge → `SETDISPLAYCOUNT 0` 移除 VDD，并清除虚拟屏状态），窗口隐藏到托盘，进程和托盘图标保留；完整的 v1 方案还应停止 watch/AI 会话、恢复拓扑、关闭混合预览窗口并记录日志。
- 如果 daemon 未运行，UI 不偷偷启动管理员驱动安装；可以提示用户或提供“启动 daemon（普通权限）”按钮。
- 当前 `display.create` 状态不持久化；daemon 启动时自动创建镜像并拉起面板，是否记住上次状态与默认模式、是否开机自启 daemon/UI 等需要后续配置项（默认模式为镜像模式）。
- 关闭虚拟屏会改变全系统显示拓扑；UI 必须在有活动窗口/全屏应用时给出明确警告并尽量平滑切换；切换模式/关闭前若存在 AI 会话必须走授权流程。

**UI 功能清单（建议 v1）：**

- 顶栏/托盘状态：daemon 连接状态、live/dry-run、虚拟屏状态（mode/resolution/is_virtual）、当前显示模式（混合/镜像；保密模式不可用）、安全锁定/解锁与自动锁倒计时、当前 watch/AI 操作状态。
- 主区：虚拟屏开关、显示模式选择（默认镜像；混合可选；保密不可选）、显示目标/分辨率信息、混合模式预览窗口开关、权限中心（待审批/已授权、撤销、到期时间）、watch 控制、自动锁设置、密码解锁/退出。
- 模式限制：镜像模式当前通过独立镜像窗口渲染虚拟屏内容（不是全屏系统级镜像），窗口在虚拟屏开着时必须存在；混合模式预览窗尚未实现；保密模式与任务面板的“混合打断”显示“（维护中）”且不可选，不允许开启。模式切换、watch 和其他屏幕操作都需要用户逐次授权（规划）。
- 托盘：当前 v0 已有托盘图标（显示/隐藏/退出控制面板/重新拉起镜像）；图标随状态变化、悬停提示等属于规划 v1。
- 通知：权限请求、watch 进入/退出、虚拟屏创建失败、daemon 掉线。
- 日志/诊断：最近错误、VDD 是否安装/管道是否可用、复制诊断信息（不泄露 token/PIN）。
- 可访问性与 DPI：原生控件可键盘操作；不要在 UI 中显示 token 明文；密码框使用安全输入（至少 PasswordBox 掩码/清空剪贴板等）。

**技术栈选择：** 推荐 Windows 优先 .NET 8 WPF/WinForms；若要求同一套 UI 同时支持 Windows/macOS，选 Avalonia；macOS 原生也可用 Swift/AppKit 后续实现。Dear ImGui 如坚持使用，应仅用于 overlay/镜像渲染，并另行实现托盘/弹窗/权限交互，但工程成本更高。最终取决于是否需要 mac 同步 UI、是否引入 .NET 运行时、团队熟悉度。当前已实现的镜像面板 v0 使用 Python Tkinter + Win32 `Shell_NotifyIconW`，未引入 .NET 运行时；完整 v1 控制中心再按上述技术栈另行选型。

### 7.8 进程级管理员权限（只让必要的进程提权）

**原则：**

- 不给 daemon、MCP stdio bridge、GUI 主进程、Python SDK 加 `requireAdministrator`/UAC manifest；这些进程保持当前用户中等完整性（Medium IL）。整体提权会扩大攻击面、让输入注入到高完整性窗口有失效/绕过 UIPI 的复杂行为，并破坏非管理员自启动。
- 管理员权限只用于：安装/卸载 VDD 驱动、可能需要修改 VDD 配置（`C:\VirtualDisplayDriver\vdd_settings.xml`）、若证实 `SETDISPLAYCOUNT` 管道需要管理员则用于虚拟屏数量切换。是否需要管理员控制管道必须实机验证，不能凭文档假设。

**建议方案：**

1. **一次性安装 helper**：一个独立签名可执行程序/脚本（`vinput-vdd-helper`）仅在用户于 UI 明确点击“安装虚拟显示驱动”时通过 `ShellExecute(..., "runas", ...)` 触发一次 UAC。它只接受固定命令（安装/卸载/检查），必须校验驱动包路径/签名/哈希，不允许 AI 传入任意路径执行。
2. **日常控制**：若 VDD 命名管道对当前用户开放且 `SETDISPLAYCOUNT` 不需要管理员，daemon 保持普通权限即可，无需常驻提权服务；若实测需要管理员，则增加一个受管道 ACL 限制的 Windows 服务或仅暴露固定命令的 elevated broker（不要通过 `mcp` 会话直接暴露），并严格校验调用者 SID/管道客户端、命令白名单、参数范围（0–99）。
3. **UI 提权**：UI 主进程不要 always-elevated；仅由用户点击安装时拉起 helper。UI 的“开启虚拟屏”如果只是 `SETDISPLAYCOUNT` 且不需要管理员就直接 IPC 请求 daemon；需要管理员时才显式弹 UAC。
4. **安全边界**：UAC 安全桌面提示只能由用户点击；我们的输入注入工具同样不能操作它。helper 的通信接口不能接受“任意 CLI/任意二进制”或写任意文件，日志要审计。若未来做签名 UIAccess 浮层，需要单独签名/证书流程。
5. **macOS 对照**：`CGVirtualDisplay` 不需要 root；App 仍需 TCC Screen Recording/Accessibility 权限。未来若需要安装系统级 helper（例如特权驱动服务），需用签名/Authorization Services/SMJobBless 类方案，不要复用 Windows 设计假设。
6. **测试策略**：管理员行为不能自动化在低权限 CI 上完整测试；使用 mock/单测覆盖命令校验，真机 UAC 作为人工验收项。测试中若临时提权，不改变仓库/运行时代码的 manifest。

**待确认：** 是否允许用户从本项目 UI 下载并安装驱动（还是仅给出链接让用户手动安装）；是否需要常驻提权 service；签名计划和发布渠道。

### 7.9 启动密码、锁定与自动锁

**现状：**

- `security/password.py` 有 `PasswordConfig`、PBKDF2/HMAC-SHA256 哈希、失败计数与锁定；`auth.json` 由 `--pin` 在 live daemon 首次启动时创建（4 位 PIN，默认 `iterations=50000`、`fail_limit=5`、`lock_seconds=60`、退出热键 Shift+Delete）。
- `core/kernel.py::_start_hotkey()`：auth 文件不存在且未提供 `--pin` 时启动失败（`auth_file_missing`）；存在则加载，仅启动热键。当前**启动阶段不验证 PIN**；密码验证只用于退出热键/`security.exit_request` 和改密码。
- `_load_password_config()` 在文件不存在/加载异常时回退到默认 PIN `0000`（iterations=1000），这是初始化时的兜底，不应在 live 启动且无 auth 时作为安全默认值。
- Windows 退出密码框是 Tk 对话框，与 daemon 同进程/同权限，安全边界较弱；macOS 有独立 `password_dialog`/`hotkey_daemon`。

**已确认的目标行为：**

1. **启动锁定**：为 live daemon 增加“启动锁定”状态；daemon 可加载配置、校验基线和连接 IPC，但在用户通过本机 UI/CLI 输入正确密码并 `security.unlock` 之前，拒绝或限制屏幕/输入/MCP 操作（返回 `locked`/`auth_required`），至少拒绝注入、采集和模式切换。除非用户操作或明确允许，AI 不能自行调用 MCP；dry-run 可跳过启动锁，但 live 不得默认解锁。
2. **解锁入口**：只允许本机：原生 UI 密码框（推荐，独立 UI 进程，减少 Tk 同进程问题）或 `python -m entrypoints.cli.main ... unlock` 交互式终端；不接受 MCP/网络明文密码。密码验证复用现有 `PasswordConfig.verify_password`、失败锁定和 rate limit。
3. **启动参数**：`--pin` 仅用于首次初始化；之后不再把 PIN 作为普通命令行参数明文显示在进程列表（可改用交互式首次设置/环境变量仅用于受控脚本，文档警告）。配置增加 `security.require_password_on_start`（建议 live 默认 true，dry-run false）。
4. **自动锁定（已确认）**：用户可按“次数”或“时长”配置自动锁，锁定后必须输入密码解锁。时长口径包括 **AI 无任务持续时间** 和 **虚拟屏采集停止时间**；次数阈值的计数对象（屏幕操作次数/任务次数等）以及两个时长触发条件需在实现前固定。锁定/闲置超时、锁屏事件、daemon 重启时的重新锁定行为也归入此机制。
5. **解锁与屏幕授权分离**：启动解锁只解开 daemon 锁定，不等于 blanket 屏幕授权；之后每次屏幕操作仍需按 7.4 逐次获得用户批准。退出/改密码继续要求密码验证。
6. **安全边界与清理**：4 位 PIN 空间小（1 万），需速率限制/失败锁定；不能防止拿到 `auth.json` 的离线破解，不能替代 OS 级保护。清理默认 `0000` fallback 风险；可兼容支持更长 PIN/密码及更高迭代参数，但要兼容现有 auth 文件/迁移。
7. **测试**：启动无 auth 时 live 拒绝；有 auth 但未解锁时 blocked；正确密码解锁后工作；错误密码计入 fail tracker；自动锁在无任务/采集停止达到阈值后触发；解锁后仍需逐次授权；dry-run 不需要解锁；热键退出仍验证；重启 daemon 后状态复位。

**待确认：** 解锁界面是否就是拟新增桌面 UI 的首屏；MCP 自动拉起 daemon 时如何解锁（建议交互式 UI，而不是把 PIN 写在 bundle config 中）；是否保留 4 位 PIN 还是升级为更长密码；自动锁“次数”的具体口径。

### 7.10 VDD 下载与安装

- 开源项目 Virtual Display Driver（MttVDD / IddCx）：
  - 项目主页：https://github.com/VirtualDrivers/Virtual-Display-Driver
  - 最新版下载：https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/latest
  - 控制/管理程序源码：https://github.com/VirtualDrivers/Virtual-Driver-Control
  - WinGet 包 ID：`VirtualDrivers.Virtual-Display-Driver`（本机清单版本 25.7.23；可能落后于 GitHub 最新 release）。
- 官方 README 的推荐下载：
  - x64 Windows + Control app：`VirtualDriverControl` portable `.exe`；
  - x64 Windows 手动安装：`VirtualDisplayDriver-x64.Driver.Only.zip`；
  - ARM64 Windows 手动安装：`VirtualDisplayDriver-ARM64.Driver.Only.zip`。
- 安装需要管理员权限（UAC）；Control app 内可完成驱动安装和设置。本机已于 2026-12-29 通过 UAC 提权脚本 + nefcon 完成安装，设备 `ROOT\DISPLAY\0000`（Virtual Display Driver）状态正常，`\\.\pipe\MTTVirtualDisplayPipe` 存在，驱动版本 26.12.3.103；当时的 live daemon 以 `mirror` 模式运行，物理主屏保持在 `(0,0)` 且仍为主屏，VDD 位于其右侧副屏，不再是主屏。**2026-12-30 起该验证流程需改为仅由 Watch 会话触发，普通模式不再自动创建 VDD。**
- 本适配器按 MttVDD 的控制接口实现（`\\.\pipe\MTTVirtualDisplayPipe`、`SETDISPLAYCOUNT` 等，硬件 ID `Root\MttVDD`），不是对所有 IddCx 驱动的通用控制协议；Parsec VDD 等其他虚拟显示驱动即使被关键字探测到，也不一定支持本项目的 create 路径。
- **显示器命名（TODO，尚未实现）**：当前虚拟屏在系统中显示为 `Generic PnP Monitor`（设备 `Root\MttVDD`，Monitor ID `MONITOR\MTT1337`）。`C:\VirtualDisplayDriver\vdd_settings.xml` 目前只有分辨率/刷新率、monitor 数量/GPU、`customEdid`、`edidIntegration` 等字段，没有简单的“名称/品牌”配置。要伪装成真实显示器品牌，需要生成自定义 EDID（例如使用 Control app 的 EDID Lab，设置厂商/产品/名称字符串，启用 `customEdid` 和 user_edid.bin）；需要谨慎验证，避免与真实显示器 EDID 冲突。本需求目前只写入 TODO，尚未实现。
- 安装后验证：
  1. `Get-PnpDevice -PresentOnly | ? { $_.FriendlyName -match 'Virtual Display' -or $_.InstanceId -match 'MttVDD' }` 可见设备；
  2. `\\.\pipe\MTTVirtualDisplayPipe` 存在；
  3. 在 Watch 会话（或专门验证脚本）中触发 VDD 创建（目标架构中仅 Watch 使用 VDD），确认 `display.create` 返回 `mode="mirror"`、`is_virtual=true`、`is_primary=false`；普通模式不应自动创建 VDD；
  4. 再验证 `display.status`、`screen.screenshot`、`display.release` 重新拉起、`display.destroy`，并确认物理主屏始终是主屏；`display.set_primary` 对虚拟屏必须返回 `forbidden`。
- 本项目不打包也不静默安装第三方驱动；建议用户自行从官方 release 安装，或在 UI 中明确提示后由用户通过 UAC 安装（见 7.8）。

### 7.11 实现顺序与仍待确定项

**实现顺序（建议，按已确认决策调整）：**

1. **文档与规格定稿**：按 7.4～7.12 固定模式名（混合/镜像/保密）、授权流程、错误结构和 TODO 边界。
2. **安全与授权基线**：启动锁定 + 本机密码解锁/自动锁（7.9）；逐次屏幕操作授权与审批 UI；设置窗口隔离；MCP 结构化错误；清理默认 `0000` fallback 风险；新增 `ui` 角色权限模型。
3. **显示模式与采集**：Windows `mirror` 模式已实机验收（虚拟屏永不主屏、物理主屏保持 `(0,0)`、独立镜像窗口 + 托盘面板、`display.release` 收起/拉起）；Windows 复制/全镜像（clone）模式下已实现 DXGI Desktop Duplication 直连视频流（15fps 环形缓冲、关键帧 OCR、事件与活动摘要，面板优先取流帧）；混合模式（独立虚拟屏 + 主屏预览窗）与保密模式尚未实现；全屏系统级镜像/GPU 合成方案未实现，后续另行评估；无 VDD 时保持 `primary_fallback` 诚实语义；VDD 自定义显示名称（仿真实品牌 EDID）列为 TODO。**2026-12-30 调整：VDD 生命周期绑定 Watch 会话，非 Watch 模式不自动创建 VDD；普通/扩展模式的 GPU/DXGI 采集接入与测试待实现。**
4. **平滑指针与 DPI**：统一指针运动器，修复 click/drag 瞬移（内核侧 `move/click/drag` 平滑路径、配置与 MCP 参数已完成）；Windows Per-Monitor V2、时间精度与多 DPI 验证，再扩展 macOS。
5. **原生 UI**：当前已落地 Tkinter 镜像控制面板 v0（托盘/镜像窗口/虚拟屏开关/关闭收起）；完整的 v1 控制中心技术栈仍待选定（.NET/Avalonia/ImGui），还要补齐模式选择、权限审批、密码解锁、自动锁配置、状态标识和事件订阅。
6. **watch 模式**：在授权 + UI + 平滑指针基础上实现 7.5 的观察模式；同时支持混合和镜像模式，窗口检测与光标恢复；混合预览窗输入转发按需实现。**VDD 仅在 Watch 会话内按需创建，退出/取消/超时立即 `SETDISPLAYCOUNT 0` 收起；非 Watch 模式不创建 VDD。**
7. **提权 helper**：评估实测 VDD 管道是否需要管理员；实现一次性安装 helper 或受控 service；UAC 人工验收。
8. **平台对齐**：macOS 对应的 UI/TCC/权限/平滑移动/watch 适配；跨平台测试矩阵。
9. **打包/签名**：Python wheel、Node 包、原生 UI/helper 发布流程；签名/安装说明；`.NET` 或 ImGui 产物分发方式。
10. **延期项**：任务目标/时间线、定时任务、倒计时 HUD、保密模式实现等按 7.12 处理。

> 2026-12-29 进度：7.1 滚轮、7.2 内核侧平滑指针、7.6 Windows `mirror` 模式（VDD 非主屏 + 独立镜像窗口；复制/全镜像 clone 模式下 DXGI Desktop Duplication 直连视频流、15fps 环形缓冲、关键帧 OCR、窗口/输入事件与活动摘要）和 7.7 v0 托盘镜像控制面板已实现并实测；全量 76 项测试（75 通过、1 个 macOS 跳过）；VDD 已安装、可用 UAC 提权脚本管理；VDD 自定义品牌显示名称尚未实现。下一步按顺序推进第 2 项安全与授权基线。
>
> **2026-12-30 规格更新：** VDD 仅用于 Watch 模式，其他模式全部使用显卡端采集现有输出；当前代码仍自动创建 VDD/仅在 clone 模式启动 DXGI 流，需按此目标重构并验证普通模式 GPU 采集。

**仍待实现前确定/细化的项目：**

- 桌面 UI 技术栈选 .NET（WPF/WinForms）/Avalonia/Dear ImGui 中哪一个；是否必须 Windows+macOS 共用同一套 UI 代码。
- 自动锁“次数”的计数对象；两类空闲时长（AI 无任务、虚拟屏采集停止）是任一触发还是组合触发。
- 当前扩展模式 mirror 仍回退 Tkinter 窗口轮询 `screen.screenshot(virtual=True)`；Windows 复制/全镜像 clone 模式已用 DXGI 直连视频流取帧。全屏系统级镜像、非 clone 拓扑的 GPU 采集方案、混合预览窗交互、设置窗口技术隔离范围，仍待确定。**按 2026-12-30 决定：非 Watch 模式的 GPU/DXGI 采集（含普通/扩展模式）必须替代 VDD；Watch 专用 VDD 生命周期、镜像窗口/托盘与 Watch 的联动尚未实现。**
- watch 会话细节：退出/超时是否恢复原光标位置；被拖入窗口的检测与可选按窗口截屏；混合预览窗内是否允许用户直接操作虚拟屏。
- VDD 是仅给链接由用户手动安装，还是由 UI 引导通过 UAC helper 安装；是否需要常驻提权 service；签名计划和发布渠道。
- 虚拟显示器真实品牌命名：自定义 EDID 的厂商/产品/名称字符串、`customEdid` 启用方式、`user_edid.bin` 部署及与真实显示器 EDID 的冲突验证；当前未实现。
- 启动密码是否保留 4 位 PIN 或升级为更长密码；MCP 自动拉起 daemon 时的本机解锁交互方式。

### 7.12 暂不实现（TODO）

- **任务目标与时间线/定时任务**：用户已有方案但尚不成熟，本阶段不实现、不接入；只在文档/配置中预留边界。后续流程包括 AI 任务目标、定时执行、顶层倒计时窗口显示“AI 还有多久要使用鼠标”、结束前约 3 秒提示，然后快速将鼠标移动到目标屏/位置；具体接口和权限流程另定。
- **倒计时 HUD**：参考 QQ 音乐桌面歌词样式，透明/置顶、尽量不抢焦点；支持用户拖动位置并可锁定；位置/DPI 配置可持久化。HUD 属于延期任务，暂不编码。
- **任务面板交互**：目前只做 **人类独占** 和 **AI 独占**；混合打断功能在操作面板上显示“（维护中）”且不可选中。
- **保密模式**：按 7.6 的描述作为未完善实验功能保留；只在虚拟机验证，设置界面不提供开启入口，具体实现排后续任务。
- **其他仍未实现**：任务目标/时间线相关 UI、AI 快速跨屏切换流程、视觉分层/ROI（仍是预留配置；DXGI `stream_fps` 只覆盖 Windows 复制/全镜像模式）、VDD 显示器真实品牌命名（自定义 EDID / 设备名称）。**2026-12-30 新增待办：非 Watch 模式普通/扩展输出的 GPU 采集接入；VDD 生命周期改为仅 Watch 创建/收起，daemon 启动不再自动建 VDD。**

**本轮已完成的代码变更**（其余均未实现）：鼠标滚轮接口；`mouse.move/click/drag` 统一平滑指针（`generate_motion_path`、`mouse.*` 配置和 MCP 可选 `motion_mode/steps`）；Windows VDD 安装与 `mirror` 模式（虚拟屏永不设为 Windows 主屏、物理主屏保持在 `(0,0)`、VDD 放右侧副屏、`display.set_primary` 对虚拟屏返回 `forbidden`、`display.release` 收起；SetDisplayConfig 拓扑修复）；独立镜像控制面板 `entrypoints/gui/mirror_panel.py`（托盘图标、镜像窗口、关闭窗口自动收起 VDD、点击托盘重新拉起、可单进程退出；优先 `screen.stream_frame` 取 DXGI 流帧，扩展模式回退截图轮询）；Windows 复制/全镜像 clone 拓扑识别与 `core/video_stream.py` / `platform/windows/dxgi_capture.py`（`dxcam` DXGI Desktop Duplication 直连视频流、15fps 环形缓冲、关键帧、全分辨率 OCR、前台窗口/输入事件、活动摘要；MCP 新增 5 个只读流工具，共 24 个）；server/session 对 `display.release` 的 MCP 限制；Python/Node/SDK/MCP/内核测试适配；`tests/test_windows_platform.py`、`tests/test_lifecycle.py`、`tests/test_mirror_panel.py`、`tests/test_video_stream.py` 新增测试；文档/README 的 19→24 工具、68→76 项测试（75 通过、1 个 macOS 跳过）、多显示器严重限制警告与 VDD 命名 TODO；镜像面板增加窗口等比缩放、“15fps 实时视频/仅显示事件抓取”来源切换及对应测试。仍待：逐次授权/启动锁/自动锁安全基线、完整 v1 UI、VDD 命名、全屏/GPU 镜像与混合模式、watch、提权 helper、macOS 同步，以及平滑指针的 Windows Per-Monitor DPI/高精度定时和 macOS 真机验证。
