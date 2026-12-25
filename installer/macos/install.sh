#!/usr/bin/env bash
# Self-deleting macOS installer wrapper.
#
# Usage: bash install.sh [path/to/vinput-agent-<version>.pkg]
#
# Installs the .pkg (payload → /opt/vinput-agent, postinstall registers the
# LaunchDaemon and writes the machine-code baseline on first start), then
# deletes the .pkg and this script itself.
#
# LIMITATION (README.md): a user can copy the installer before running it;
# self-deletion cannot prevent that.
set -euo pipefail

SELF="${BASH_SOURCE[0]}"
SCRIPT_DIR="$(cd "$(dirname "${SELF}")" && pwd)"
PKG="${1:-}"

if [ -z "${PKG}" ]; then
    PKG="$(ls -t "${SCRIPT_DIR}"/vinput-agent-*.pkg 2>/dev/null | head -n 1 || true)"
fi
if [ -z "${PKG}" ] || [ ! -f "${PKG}" ]; then
    echo "[install] package not found; build it with: bash installer/macos/build_pkg.sh" >&2
    exit 1
fi

echo "[install] Installing ${PKG} (sudo required)..."
if [ "$(id -u)" -eq 0 ]; then
    installer -pkg "${PKG}" -target /
else
    sudo installer -pkg "${PKG}" -target /
fi

echo "[install] Installed to /opt/vinput-agent; removing installer artifacts..."
rm -f -- "${PKG}"
if [ -f "${SELF}" ]; then
    rm -f -- "${SELF}"
fi
echo "[install] Done. Original installer path no longer exists: ${PKG}"
echo "[install] The service starts in dry-run mode (config.yaml dry_run: true)."
echo "[install] To enable live mode: edit /opt/vinput-agent/config.yaml, set dry_run: false,"
echo "[install] then run once: /opt/vinput-agent/vinput-agent --config /opt/vinput-agent/config.yaml daemon --live --pin <4-digit PIN>"
