# installer/ — 安装器与自清除

本目录提供三个平台的安装包构建脚本与**自清除**安装入口。所有安装器遵循同一流程：

1. 安装文件到 `/opt/vinput-agent`（macOS / Linux）或 `%ProgramFiles%\vinput-agent`（Windows）
2. 注册服务 / 自启动（macOS `LaunchDaemon`、Linux `systemd`、Windows Service）
3. 首次启动时写入机器码绑定：`vscreen_cli.py init-baseline <install_dir>/baseline.json`（已存在则不覆盖）
4. **安装完成后删除安装包自身**（`rm -f -- "$PKG"` / `rm -f -- "$SELF"` / `Remove-Item $MyInvocation.MyCommand.Path`）

## 目录

| 文件 | 用途 |
|---|---|
| `common/self_delete.sh` | POSIX 自清除辅助脚本（删除安装包与自身） |
| `macos/build_pkg.sh` | 用 `pkgbuild` + `productbuild` 构建 `installer/dist/vinput-agent-<ver>.pkg`（可选 `SIGN_IDENTITY` 签名） |
| `macos/scripts/postinstall` | pkg 安装后脚本：生成 `config.yaml`、写 `baseline.json`、注册并启动 `com.vinput.agent` LaunchDaemon |
| `macos/com.vinput.agent.plist` | LaunchDaemon 定义（`daemon` 入口，默认 dry-run） |
| `macos/install.sh` | **自清除入口**：`installer -pkg` 安装后删除 `.pkg` 与脚本自身 |
| `linux/build_deb.sh` | 用 `dpkg-deb` 构建 `installer/dist/vinput-agent_<ver>_all.deb` |
| `linux/vinput-agent.service` | systemd 服务单元 |
| `linux/install.sh` | **自清除入口**：`dpkg -i` 安装后删除 `.deb` 与脚本自身 |
| `windows/build_msi.ps1` | 用 WiX v3（`heat`/`candle`/`light`）构建 `installer/dist/vinput-agent-<ver>.msi` |
| `windows/vinput-agent.wxs` | WiX 源文件（`%ProgramFiles%\vinput-agent` + Windows Service） |
| `windows/install.ps1` | **自清除入口**：`msiexec /i` 安装后 `Remove-Item` 删除 MSI 与脚本自身 |

## 使用

```bash
# macOS
bash installer/macos/build_pkg.sh 1.0.0
bash installer/macos/install.sh installer/dist/vinput-agent-1.0.0.pkg

# Linux (Debian/Ubuntu)
bash installer/linux/build_deb.sh 1.0.0
bash installer/linux/install.sh installer/dist/vinput-agent_1.0.0_all.deb

# Windows (elevated PowerShell, WiX v3 on PATH)
powershell -ExecutionPolicy Bypass -File installer\windows\build_msi.ps1 -Version 1.0.0
powershell -ExecutionPolicy Bypass -File installer\windows\install.ps1 installer\dist\vinput-agent-1.0.0.msi
```

安装后服务默认以 **dry-run** 启动（`config.example.yaml` 中 `dry_run: true`）。启用 live 模式需编辑
`/opt/vinput-agent/config.yaml`（或 `%ProgramFiles%\vinput-agent\config.yaml`）将 `dry_run` 改为 `false`，
并在首次启动时提供 `--pin <4 位数字>` 生成 `auth.json`（只保存加盐迭代哈希，不保存明文）。

## 自清除的局限（必须阅读）

- **用户可先复制安装包再运行**：自清除只能删除“正在被执行的这一份安装包”，无法阻止用户事先把安装包复制到
  其他位置后再运行。机器码绑定（`baseline.json`）用于降低换机/复制运行的风险，但不能从根本上阻止复制。
- **macOS `.pkg` 本身无法删除原始下载文件**：`postinstall` 脚本拿不到 `.pkg` 的原始路径，因此自清除由
  `installer/macos/install.sh` 包装脚本完成（安装成功后删除 `.pkg` 与脚本自身）。直接双击 `.pkg` 安装时
  原始 `.pkg` 会保留在下载目录。
- **Windows MSI**：`msiexec` 不提供安装后删除源 MSI 的机制，自清除由 `install.ps1` 包装脚本完成。
- **代码签名**：macOS 未提供 `SIGN_IDENTITY` 时构建的是未签名包；Windows MSI 未签名。生产分发需自行配置签名证书。
- **平台验证状态**：macOS `pkg` 可在 macOS 上构建，但安装流程未在开发机上执行；Linux `.deb` 与 Windows MSI
  的构建/安装脚本需在对应平台执行，尚未实际运行验证。
