# vinput-agent — 虚拟输入层 AI 桌面代理

`vinput-agent` 是一个面向 AI 代理的桌面自动化内核：在 macOS 上创建虚拟显示器、拦截物理键鼠输入，并通过
贝塞尔鼠标移动、五笔/ASCII/Unicode 文本注入、截图、关键帧 OCR 与本地 RAG 索引提供统一的桌面控制能力。
MCP、GUI 控制面板、CLI、JSONL 脚本与 Python/Node SDK 全部通过同一条内核 IPC 总线（Unix socket + 角色 token）
调用同一个内核，共享状态与安全策略。

核心逻辑只依赖 Python 3.10+ 标准库；macOS 原生适配器由少量 Objective-C / Swift helper 组成。默认以
**dry-run** 模式运行：不执行任何真实硬件动作，也不会伪造成功结果；只有显式使用 `--live` 才会调用原生适配器。

> 当前状态：macOS 原生适配器（显示、输入、IME、截图、退出热键/密码框、机器码）已实现；Windows / Linux
> 的平台适配器尚未实现，详见[已知限制](#已知限制)。

---

## 功能概览

- **虚拟显示器**：基于 macOS 私有 `CGVirtualDisplay*` 创建 1920×1080（可配置）虚拟屏，通过
  `CGConfigureDisplayOrigin` 切换为主屏，退出或看门狗触发时恢复物理主屏。
- **输入拦截**：基于 `CGEventTap` 的常驻拦截进程，支持 `mouse` / `keyboard` / `both` 模式；检测到系统安全输入
  （Secure Input）时返回 `blocked`，绝不绕过系统密码框保护。
- **真实注入**：贝塞尔曲线鼠标移动/点击/拖拽、物理键码输入、组合键、ASCII/Unicode 文本；支持 `--target-pid`
  前台安全门（目标非前台应用时拒绝注入）。
- **中文五笔输入**：macOS 内置五笔（`com.apple.inputmethod.SCIM.WBX`）启用、切换、强制校验与还原；中文按五笔
  键码输入，英文直通；结束后恢复原输入法。
- **屏幕捕获与 OCR**：通过原生 helper 捕获真实帧，计算帧间差异触发关键帧，使用 OpenCV + RapidOCR ONNX
  （PP-OCRv4，模型来自 `hf-mirror.com` 并校验 SHA-256）识别文字；未安装 OCR 运行时明确返回 `blocked`。
- **本地 RAG**：对关键帧 OCR 文本建立轻量索引，支持按置信度降权与关键词检索。
- **安全机制**：机器码指纹基线（6 组件加盐 SHA-256，≤1 项变化允许，缺失/损坏/≥2 项变化拒绝启动）；
  退出热键 + 独立密码框（5 次错误锁定 60 秒）；独立看门狗进程。
- **多入口统一内核**：MCP（stdio / HTTP SSE）、本地 GUI 控制面板、单条 CLI、JSONL 批处理脚本、
  Python SDK、Node.js SDK。
- **安装器**：macOS `pkg`、Linux `deb`、Windows MSI 的构建脚本，以及带自清除的安装入口。

---

## 目录结构

```text
vinput-agent              可执行入口（daemon / cli / script / mcp / gui）
vscreen_cli.py            独立工具：能力探测、机器码基线、OCR、dry-run 演示
config.example.yaml       配置示例（默认 dry_run: true）
core/                     内核：生命周期、IPC 服务、token/角色白名单、配置、看门狗
entrypoints/              CLI、MCP Server、GUI 控制面板
platform_iface/bridge.py  平台能力探测与原生 helper 管理（macOS 适配器桥接）
platform/apple/           macOS 原生适配器与构建脚本
  display/                虚拟显示器（ObjC，常驻 --daemon JSON Lines 进程）
  input/                  注入/拦截 helper 与 secure_exit（热键、密码框、授权文件）
  ime/                    五笔输入源切换（ObjC + Carbon TIS）
  security/               机器码采集（Swift + IOKit / CryptoKit）
  ocr/                    RapidOCR helper、依赖清单与模型下载脚本
behavior/                 贝塞尔路径规划、五笔编码、输入行为统计
ocr/                      关键帧状态机与 OCR 调用封装
rag/                      本地文本 RAG 索引
macro/                    宏注册与展开
security/                 机器码指纹校验、密码哈希与失败锁定
scheduler/                高层调度 API
sdk/python/               Python SDK
sdk/node/                 Node.js SDK
scripts/build.sh          统一构建入口
installer/                三平台安装器构建脚本与自清除入口
tests/                    单元测试与集成测试（含 OCR 样例图）
```

---

## 环境要求

- **macOS**（原生适配器仅支持 macOS；已在 macOS 15.6.1 / Apple Silicon 上验证构建与测试）
- Python 3.10+
- Xcode Command Line Tools（`clang`、`swiftc`、`pkgbuild`、`productbuild`）
- 可选：OCR 运行时（见[OCR 运行时](#ocr-运行时可选)）

在“系统设置 → 隐私与安全性”中为运行守护进程的终端/宿主 App 授予所需权限：

| 权限 | 用途 |
|---|---|
| 辅助功能（Accessibility） | `CGEventTap` 拦截与键鼠注入 |
| 输入监控（Input Monitoring） | 监听物理输入事件 |
| PostEvent | `CGEventPost` 注入事件（如系统单独列出） |
| 屏幕捕获（Screen Recording） | 捕获真实屏幕帧 |

运行 `python3 vscreen_cli.py probe` 可检查当前平台能力与权限状态；缺失时返回 `permission_required` /
`blocked` / `unsupported`，不会崩溃或伪装可用。

---

## 构建

```bash
bash scripts/build.sh
```

该脚本会：

1. 对所有 Python 模块执行语法检查（`py_compile`）；
2. 在 macOS 上编译 7 个原生二进制到 `platform/apple/build/`：
   `vscreen_display`、`vscreen_input`、`vscreen_ime`、`vscreen_machine_code`、
   `make_auth`、`password_dialog`、`hotkey_daemon`；
3. 在其它系统上仅检查 Python 核心并跳过原生适配器。

---

## 快速开始

### 1. 准备配置与机器码基线

```bash
cp config.example.yaml config.yaml

# 采集机器码哈希（只输出摘要，不落盘原始序列号/UUID/MAC）
python3 vscreen_cli.py fingerprint

# 初始化基线（守护进程启动时校验；安装器会自动执行这一步）
python3 vscreen_cli.py init-baseline baseline.json
```

> 配置中的相对路径（`baseline.json`、`auth.json`）相对于守护进程的工作目录解析；建议在项目根目录或统一
> 的工作目录中启动，或直接写成绝对路径。

### 2. 启动守护进程

```bash
# 默认 dry-run：不操作真实硬件，所有硬件动作诚实返回 status=dry_run
./vinput-agent --config config.yaml daemon

# live 模式：真实创建虚拟屏、拦截输入与注入；首次启动用 --pin 生成 auth.json
./vinput-agent --config config.yaml daemon --live --pin 0000

# IPC + GUI 控制面板 + MCP SSE 一起启动
./vinput-agent --config config.yaml daemon --entry all

# 仅启动 MCP（stdio；由 MCP 客户端拉起进程时使用）
./vinput-agent --config config.yaml daemon --entry mcp --mcp-transport stdio
```

守护进程启动后会在 stdout 输出一行 `daemon_ready` JSON，包含各启动步骤状态、当前模式与看门狗信息；
`SIGINT` / `SIGTERM` 会触发优雅停止并输出 `daemon_stopped`。

| `--entry` | 行为 |
|---|---|
| `daemon`（默认） | 仅启动 IPC 服务并等待信号 |
| `cli` | 启动 IPC 并在当前终端提供交互式 REPL（`<method> [json-params]`） |
| `mcp` | 启动 IPC 并运行 MCP Server（`--mcp-transport stdio|sse`） |
| `gui` | 启动 IPC 并运行 GUI 控制面板（默认 `http://127.0.0.1:8766`） |
| `all` | 启动 IPC + GUI + MCP SSE（默认 MCP 端口 `8765`） |

启动流程：

1. 机器码基线校验（失败则拒绝启动，写日志并以退出码 2 结束）
2. 加载配置
3. `display.create`
4. `display.set_primary`
5. 启动关键帧 / OCR 后台线程
6. 启动输入事件统计线程
7. `input.intercept_on`
8. 注册退出热键（并在需要时生成 `auth.json`）
9. 启动 IPC 服务
10. 打开所选入口

live 模式下任一步失败都会回滚已启动的资源（卸载输入钩子、停止热键、恢复物理显示、停止后台线程与看门狗）
并拒绝启动。dry-run 模式下步骤 3–8 标记为 `dry_run`，IPC 正常提供只读与路径规划能力。

---

## dry-run 语义

`dry_run: true`（默认）时，所有硬件/平台动作**不会执行**，并返回：

```json
{"ok": false, "status": "dry_run", "...": "..."}
```

- IPC 响应外层 `ok` 为 `false`，`status` 为 `dry_run`；
- MCP `tools/call` 返回 `isError: true`，并在 content 中附带完整 JSON；
- CLI 退出码为 1，批处理脚本在当前步骤停止并返回非零；
- Python / Node SDK 抛出错误；
- 不会伪造截图 PNG、显示 ID、注入长度或状态变化；
- 纯计算路径规划（如 `mouse.move` 的 `path_len`、`key.type_text` 的 `planned_len` / `segments`）仍会返回，
  便于在 dry-run 下检查输入计划。

---

## 入口使用

### GUI 控制面板

```bash
./vinput-agent --config config.yaml gui            # 默认 http://127.0.0.1:8766
./vinput-agent --config config.yaml daemon --entry all
```

面板是零依赖的本机 HTTP 服务（Python 标准库），页面只通过 `/api/rpc` 以 `gui` 角色访问内核，不直接持有
驱动或钩子句柄，包含：

- **顶部状态栏**：内核状态、拦截状态、虚拟屏状态、安全校验、当前活跃入口、dry-run/live 模式
- **AI 控制区**：会话状态、最近指令日志、紧急停止（密码校验 → 卸载拦截 → 恢复物理输入）
- **安全区**：脱敏机器码指纹、强制退出热键（下次启动生效）、修改密码、摄像头校验开关（预留）
- **设置区**：白名单域名、限流（req/s，0 表示不限，作用于 script/mcp 角色）、OCR 语言包、
  采样率 / 帧差阈值 / 最大间隔、微模型开关；保存后持久化到当前配置文件
- **显示与拦截区**：创建虚拟屏、设为主屏、开启/关闭拦截

### CLI

```bash
# 单条命令（默认使用 script 角色；管理类操作加 --role gui）
./vinput-agent --config config.yaml cli system.status
./vinput-agent --config config.yaml cli mouse.move --x 500 --y 300 --style bezier
./vinput-agent --config config.yaml cli key.type_text --text "你好world"
./vinput-agent --config config.yaml cli screen.screenshot --out /tmp/shot.png
./vinput-agent --config config.yaml cli display.create --role gui
```

参数会自动转换类型（`true`/`false`、整数、浮点数、JSON 对象/数组）。命令失败时退出码为 1。

### JSONL 批处理脚本（`.vs`）

每行一条 JSON 命令，顺序执行；遇错默认停止，`--continue-on-error` 可继续：

```json
{"method":"screen.screenshot","out":"/tmp/s1.png"}
{"method":"ocr.latest"}
{"method":"mouse.click","x":320,"y":180}
{"method":"key.type_text","text":"admin"}
{"method":"key.combo","keys":["Ctrl","C"]}
{"method":"wait_ms","ms":500}
```

```bash
./vinput-agent --config config.yaml script run flow.vs
./vinput-agent --config config.yaml script run flow.vs --continue-on-error
```

### MCP Server

MCP 入口固定使用 `mcp` 角色 token，只暴露 14 个工具与 3 个只读资源，覆盖屏幕截图、OCR、关键帧查询、
RAG 检索、鼠标移动/点击/拖拽、文本输入、组合键、输入法切换、宏注册/执行与等待；不暴露 `input.intercept_*`、
`security.*`、`display.create`、`display.set_primary` 等管理接口。

stdio 模式有两种用法（路径替换为你的实际路径）：

1. **守护进程单独运行**（推荐，`daemon --live` 提供内核并保持状态），MCP 客户端只拉起 stdio 桥接进程：

```bash
./vinput-agent --config config.yaml daemon --live --pin 0000
```

```json
{
  "mcpServers": {
    "vinput-agent": {
      "command": "/path/to/virtual_screen/vinput-agent",
      "args": ["--config", "/path/to/virtual_screen/config.yaml", "mcp", "--transport", "stdio"]
    }
  }
}
```

2. **由 MCP 客户端直接拉起完整守护进程**（单进程；stdio 模式下 `daemon_ready` 等控制消息输出到 stderr，
   stdout 仅承载 JSON-RPC）：

```json
{
  "mcpServers": {
    "vinput-agent": {
      "command": "/path/to/virtual_screen/vinput-agent",
      "args": ["--config", "/path/to/virtual_screen/config.yaml", "daemon", "--live", "--pin", "0000", "--entry", "mcp", "--mcp-transport", "stdio"]
    }
  }
}
```

HTTP / SSE 模式：

```bash
./vinput-agent --config config.yaml mcp --transport sse --port 8765
# 或随守护进程一起启动
./vinput-agent --config config.yaml daemon --entry all
```

> 使用 `vinput-agent mcp` / `gui` 独立子命令前，需要已有 `vinput-agent daemon` 在运行并创建了 socket 与 token；
> 使用 `daemon --entry mcp|gui|all` 时由守护进程自动完成启动。`--pin` 仅在 `auth.json` 尚不存在时需要。

### Python SDK

```python
from sdk.python.vinput_agent import Client, VInputError

c = Client.connect(
    socket_path="/tmp/vinput-agent.sock",
    token_dir="/tmp/vinput-agent-tokens",
    role="script",
)
print(c.system_status())
c.mouse_move(500, 300, style="bezier")
c.key_type_text("你好")
shot = c.screen_screenshot()
```

IPC 返回 `ok: false`（包括 dry-run 的硬件动作）时 SDK 抛出 `VInputError`。

### Node.js SDK

```javascript
const { Client } = require("./sdk/node");

(async () => {
  const client = Client.connect({ role: "script" });
  console.log(await client.call("system.status"));
  await client.mouseMove(500, 300);
  await client.keyTypeText("你好");
})();
```

### Python 工具命令

```bash
# 平台能力与权限探测
python3 vscreen_cli.py probe

# 机器码与基线
python3 vscreen_cli.py fingerprint
python3 vscreen_cli.py init-baseline baseline.json
python3 vscreen_cli.py verify-baseline baseline.json

# 对图片执行本地 OCR
python3 vscreen_cli.py ocr tests/fixtures/login_sample.png

# 端到端 dry-run 演示（不向当前窗口发送真实键鼠事件）
python3 vscreen_cli.py demo --image tests/fixtures/login_sample.png
```

---

## 安全与生命周期

### 机器码绑定

- 采集 6 个硬件/系统组件并分别计算加盐 SHA-256，只保存哈希与脱敏摘要，不落盘原始序列号、UUID、MAC。
- 启动时校验 `baseline.json`：缺失 → `baseline_missing`；损坏 → `baseline_invalid`；变化组件数超过
  `security.fingerprint_tolerance`（默认 1）→ `rejected`，均拒绝启动并写日志。
- 重新初始化基线请显式运行 `python3 vscreen_cli.py init-baseline <path>`。

### 强制退出与密码

- live 模式下由独立 `hotkey_daemon` 注册全局热键（默认 `Shift+Delete`，可在配置或 GUI 中修改，下次启动生效）。
- 触发热键后启动独立 `password_dialog` 进程校验密码，不经过被拦截的输入通道。
- 密码以加盐迭代哈希保存在 `auth.json`（默认与 `baseline.json` 同目录），不保存明文；`auth.json` 权限为 0600。
- 连续输错 5 次锁定 60 秒。
- 密码正确后：卸载输入拦截 → 恢复物理主屏 → 内核进入 `idle`。
- GUI 的“紧急停止”与 `security.exit_request` 走同一套校验与清理流程；GUI 也可在校验旧密码后修改密码。

### 看门狗

- live 启动时以独立进程运行 `python3 -m core.watchdog`，内核通过状态文件定期写入心跳。
- 默认每秒检查一次；若拦截处于激活状态且输入钩子与退出热键心跳均超过
  `watchdog.unresponsive_timeout_seconds`（默认 8 秒）无响应，或内核进程已退出，则强制结束卡死 helper、
  卸载输入钩子并恢复物理显示（不依赖密码，安全优先）。
- 看门狗事件记录在守护进程日志与 `system.status` 中；`watchdog.enabled` 可关闭（不建议在 live 模式关闭）。

### 权限与边界

- 原生注入支持 `--target-pid <pid>`；目标不是当前前台应用时拒绝注入。
- 检测到 Secure Input 时拒绝拦截/注入并返回 `blocked`。
- IPC 使用 Unix socket + 每个角色独立的随机 token（token 文件与目录均为仅当前用户可读）；角色权限：
  - `gui`：完整权限；
  - `mcp`：只读查询与自动化操作，禁止拦截/安全/显示管理等接口；
  - `script`：按 `script.allowed_methods` 白名单放行；
  - `rate_limit.qps` 可限制 `script` / `mcp` 的请求速率，`gui` 不受限。

---

## OCR 运行时（可选）

macOS 默认优先使用 OpenCV + RapidOCR ONNX（不使用 Tesseract 或 Apple Vision）；没有安装时 OCR 返回
`blocked`，不会伪造文本。安装步骤：

```bash
python3 -m venv platform/apple/ocr/.venv
platform/apple/ocr/.venv/bin/pip install -r platform/apple/ocr/requirements.txt
platform/apple/ocr/.venv/bin/python platform/apple/ocr/download_models.py
```

- 模型从 `https://hf-mirror.com/SWHL/RapidOCR` 下载到 `platform/apple/ocr/models/`，每个文件校验 SHA-256。
- `ocr/keyframe.py` 会在 `platform/apple/ocr/.venv` 与 `platform/apple/ocr/models` 查找运行时与模型。
- Linux / Windows 未启用 macOS OCR 时使用系统 `tesseract`（`chi_sim+eng`）；缺失时返回 `unsupported`。

---

## 配置说明

完整字段与默认值见 [`config.example.yaml`](config.example.yaml)，常用项：

| 字段 | 说明 |
|---|---|
| `dry_run` | `true` 为 dry-run（默认），`false` 才执行真实硬件动作；`daemon --live` 会覆盖为 `false` |
| `ipc.socket_path` / `ipc.token_dir` | IPC Unix socket 与角色 token 目录 |
| `security.baseline_path` / `fingerprint_tolerance` | 机器码基线路径与允许变化组件数 |
| `security.auth_file` / `exit_hotkey` | 授权文件路径（空则用基线同目录 `auth.json`）与退出热键 |
| `display.virtual_width` / `virtual_height` / `refresh` | 虚拟显示器尺寸与刷新率 |
| `input.intercept_on_start` | 启动时是否开启输入拦截 |
| `ocr.engine` / `languages` / `confidence_threshold` | OCR 引擎、语言包与置信度阈值 |
| `keyframe.sample_rate_hz` / `frame_diff_threshold` / `max_interval_ms` | 关键帧采样与判定参数 |
| `micro_model.enabled` | 微模型开关（预留接口） |
| `mcp.transport` / `sse_port` | MCP 默认传输方式与 SSE 端口 |
| `rate_limit.qps` | `script` / `mcp` 角色限流（0 = 不限） |
| `whitelist.domains` | URL 白名单域名 |
| `watchdog.enabled` / `interval_seconds` / `unresponsive_timeout_seconds` | 看门狗开关与阈值 |
| `runtime.state_path` / `log_path` / `dialog_timeout` | 看门狗状态文件、日志文件与密码框超时 |

`config.update`（GUI 使用）可修改白名单、限流、OCR 语言包、微模型开关、退出热键、采样率、帧差阈值、
最大间隔等设置，并写回通过 `--config` 加载的配置文件（JSON 或两级 YAML）。

---

## 安装器与自清除

`installer/` 提供三平台安装包构建脚本与自清除安装入口，详见 [`installer/README.md`](installer/README.md)。

```bash
# macOS：构建未签名 pkg（可选 SIGN_IDENTITY="Developer ID Installer: ..."）
bash installer/macos/build_pkg.sh 1.0.0
bash installer/macos/install.sh installer/dist/vinput-agent-1.0.0.pkg

# Linux：构建 .deb（需要 dpkg-deb）并自清除安装
bash installer/linux/build_deb.sh 1.0.0
bash installer/linux/install.sh installer/dist/vinput-agent_1.0.0_all.deb

# Windows：构建 MSI（需要 WiX v3）并自清除安装
powershell -ExecutionPolicy Bypass -File installer\windows\build_msi.ps1 -Version 1.0.0
powershell -ExecutionPolicy Bypass -File installer\windows\install.ps1 installer\dist\vinput-agent-1.0.0.msi
```

安装器会安装到 `/opt/vinput-agent`（Windows 为 `%ProgramFiles%\vinput-agent`），注册服务 / 自启动，
首次安装时生成 `config.yaml` 与 `baseline.json`，随后删除安装包自身。服务默认以 dry-run 启动。

**自清除的固有局限**：如果用户先复制安装包到其他位置再运行，自清除只能删除正在被执行的这一份，
无法阻止事先复制。macOS `.pkg` 与 Windows MSI 的原始安装包路径对安装脚本不可见，因此自清除由包装脚本
`install.sh` / `install.ps1` 完成；直接双击 `.pkg` 安装不会删除原始下载文件。

---

## 测试

```bash
bash scripts/build.sh
python3 -m unittest discover -s tests -v
```

- 测试覆盖：行为规划、五笔编码、关键帧状态机、RAG、宏、密码/锁定、机器码容错、调度 API、IPC 认证与角色
  白名单、dry-run 诚实语义、MCP、脚本与 SDK、启动门禁、生命周期编排、看门狗强制恢复、GUI 面板结构、
  安装器自清除脚本等。
- macOS 原生测试会调用已构建的 `platform/apple/build/` 二进制；OCR 相关测试在未安装 OCR 运行时或缺少
  模型时跳过。
- `tests/fixtures/login_sample.png` 是 OCR 测试用的合成示例图。

---

## 已知限制

- **平台适配**：原生显示、输入、IME、退出热键/密码框、机器码 helper 仅 macOS 实现；Windows / Linux 上
  平台能力返回 `unsupported`，`scripts/build.sh` 仅检查 Python 核心。Windows / Linux 安装器脚本已提供，
  但未在对应平台实际构建或安装验证。
- **安装器验证**：macOS `pkg` 可在 macOS 上构建，但安装流程（写入 `/opt`、注册 LaunchDaemon）未在开发
  环境执行；未配置签名证书时 pkg 与 MSI 均为未签名包。
- **真实硬件验收**：虚拟屏创建/主屏切换、物理输入拦截、真实注入、五笔切换、热键密码框与看门狗恢复需要
  系统权限与可控桌面会话，自动化测试只覆盖编排与 dry-run/伪造拒绝语义，不替代真机验收。
- **摄像头校验**：`security.verify_face` 为预留接口，当前恒返回 `false`。
- **微模型**：`micro_model.enabled` 为预留开关，启用后仍不产生图像嵌入。
- **看门狗周期**：默认 1 秒轮询、8 秒无心跳判定，通过配置可调整。

---

## 安全声明

本项目仅用于在**已授权**的设备与桌面会话中执行自动化操作。请遵守目标系统与软件的使用条款，不要用于绕过
系统安全输入保护、锁屏、UAC/提权确认或他人设备。`dry_run` 是默认安全模式，启用 `--live` 前请确认配置、
退出热键与密码可用。


## Windows 支持与开发文档

- 新增 Windows 命名管道 IPC 与 Win32 适配器（`platform/windows/`），保留 `platform/apple/` 原版实现。
- 详细架构、视觉分层开关（ROI / 15fps）、拟人化输入与测试说明见 [docs/windows_dev.md](docs/windows_dev.md)。
- 运行 Windows 单元测试：
  ```powershell
  python -m unittest tests.test_windows_platform -v
  ```
