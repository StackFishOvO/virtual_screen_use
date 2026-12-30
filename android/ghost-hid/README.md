# GhostHID

This directory intentionally contains only this redirect. vinput-agent no longer vendors the GhostHID Android source.

GhostHID is an independent, MIT-licensed project by Shubham Jha and contributors. The upstream repository and license are here:

- <https://github.com/ShubhamJ010/ghost-hid>

vinput builds from a pinned upstream commit and applies its own changes as a patch:

- Pinned upstream commit: `7d45b80217274087afe85760fb0fc50560004d38`
- vinput patch: [`../ghost-hid-vinput.patch`](../ghost-hid-vinput.patch)
- Build helper: [`../../scripts/fetch_ghost_hid.py`](../../scripts/fetch_ghost_hid.py)

The helper downloads the upstream source into `build/ghost-hid-src`, applies the patch, and is called automatically by `scripts/build_windows.ps1` (which also builds the debug APK unless `-SkipAndroid` is passed). From the repository root:

```powershell
# Download/patch only
python scripts/fetch_ghost_hid.py

# Full Windows build (downloads GhostHID and builds build\ghost-hid-src\...\app-debug.apk)
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1
```

Manual Android build after the fetch step:

```powershell
cd build/ghost-hid-src
$env:JAVA_HOME = "C:\Program Files (x86)\Android_studio\jbr"
.\gradlew.bat :app:assembleDebug
```

See [`docs/windows_dev.md`](../../docs/windows_dev.md) for the phone HID setup and the vinput fork's added `move` / `move_path` / `button` ADB commands and anti-burn-in ambient screen.
