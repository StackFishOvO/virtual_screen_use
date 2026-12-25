#!/usr/bin/env bash
# Self-deleting Linux installer wrapper.
#
# Usage: bash install.sh [path/to/vinput-agent_<version>_all.deb]
#
# Installs the .deb (payload → /opt/vinput-agent, postinst registers the systemd
# service and writes the machine-code baseline on first start), then deletes the
# .deb and this script itself (`rm -- "$0"`).
#
# LIMITATION (README.md): a user can copy the installer before running it;
# self-deletion cannot prevent that.
set -euo pipefail

SELF="${BASH_SOURCE[0]}"
SCRIPT_DIR="$(cd "$(dirname "${SELF}")" && pwd)"
DEB="${1:-}"

if [ -z "${DEB}" ]; then
    DEB="$(ls -t "${SCRIPT_DIR}"/vinput-agent_*_all.deb 2>/dev/null | head -n 1 || true)"
fi
if [ -z "${DEB}" ] || [ ! -f "${DEB}" ]; then
    echo "[install] package not found; build it with: bash installer/linux/build_deb.sh" >&2
    exit 1
fi

echo "[install] Installing ${DEB} (sudo required)..."
if [ "$(id -u)" -eq 0 ]; then
    dpkg -i "${DEB}"
else
    sudo dpkg -i "${DEB}"
fi

echo "[install] Installed to /opt/vinput-agent; removing installer artifacts..."
rm -f -- "${DEB}"
rm -f -- "${SELF}"
echo "[install] Done. Original installer path no longer exists: ${DEB}"
echo "[install] The service starts in dry-run mode (config.yaml dry_run: true)."
