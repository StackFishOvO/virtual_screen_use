#!/usr/bin/env bash
# Build the macOS installer package.
#
# Usage: bash installer/macos/build_pkg.sh [version]
# Output: installer/dist/vinput-agent-<version>.pkg
#
# Requires macOS with pkgbuild/productbuild (Command Line Tools). The package is
# unsigned unless SIGN_IDENTITY is provided:
#   SIGN_IDENTITY="Developer ID Installer: ..." bash installer/macos/build_pkg.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
VERSION="${1:-1.0.0}"
DIST_DIR="${REPO_ROOT}/installer/dist"
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "${WORK_DIR}"' EXIT

if ! command -v pkgbuild >/dev/null 2>&1 || ! command -v productbuild >/dev/null 2>&1; then
    echo "[pkg] pkgbuild/productbuild not found; this script must run on macOS" >&2
    exit 1
fi

echo "[pkg] Building native helpers first..."
bash "${REPO_ROOT}/scripts/build.sh" >/dev/null

PAYLOAD_ROOT="${WORK_DIR}/root"
INSTALL_DIR="${PAYLOAD_ROOT}/opt/vinput-agent"
mkdir -p "${INSTALL_DIR}"

echo "[pkg] Staging payload into /opt/vinput-agent..."
for item in \
    core behavior ocr rag macro security platform_iface entrypoints sdk scheduler \
    platform installer; do
    if [ -d "${REPO_ROOT}/${item}" ]; then
        mkdir -p "${INSTALL_DIR}/${item}"
        # Skip caches, virtualenvs and build intermediates.
        rsync -a \
            --exclude '__pycache__' --exclude '*.pyc' --exclude '.venv' \
            --exclude 'models' --exclude 'dist' \
            "${REPO_ROOT}/${item}/" "${INSTALL_DIR}/${item}/"
    fi
done
for item in vinput-agent vscreen_cli.py config.example.yaml README.md; do
    if [ -f "${REPO_ROOT}/${item}" ]; then
        cp "${REPO_ROOT}/${item}" "${INSTALL_DIR}/${item}"
    fi
done
chmod +x "${INSTALL_DIR}/vinput-agent" "${INSTALL_DIR}/vscreen_cli.py" 2>/dev/null || true
chmod +x "${INSTALL_DIR}/installer/macos/scripts/postinstall" 2>/dev/null || true

echo "[pkg] Running pkgbuild..."
mkdir -p "${DIST_DIR}"
COMPONENT_PKG="${WORK_DIR}/vinput-agent-component.pkg"
pkgbuild \
    --root "${PAYLOAD_ROOT}" \
    --identifier "com.vinput.agent" \
    --version "${VERSION}" \
    --scripts "${SCRIPT_DIR}/scripts" \
    --install-location "/" \
    "${COMPONENT_PKG}"

OUT_PKG="${DIST_DIR}/vinput-agent-${VERSION}.pkg"
echo "[pkg] Running productbuild..."
if [ -n "${SIGN_IDENTITY:-}" ]; then
    productbuild --package "${COMPONENT_PKG}" --sign "${SIGN_IDENTITY}" "${OUT_PKG}"
else
    productbuild --package "${COMPONENT_PKG}" "${OUT_PKG}"
fi

echo "[pkg] Built ${OUT_PKG}"
echo "[pkg] Install with the self-deleting wrapper: bash installer/macos/install.sh ${OUT_PKG}"
