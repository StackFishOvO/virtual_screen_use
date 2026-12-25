#!/usr/bin/env bash
# Build the Linux .deb installer.
#
# Usage: bash installer/linux/build_deb.sh [version]
# Output: installer/dist/vinput-agent_<version>_all.deb
#
# Must run on Linux with dpkg-deb available. The package installs to
# /opt/vinput-agent, registers a systemd service, and writes the machine-code
# baseline on first start (postinst).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
VERSION="${1:-1.0.0}"
DIST_DIR="${REPO_ROOT}/installer/dist"
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "${WORK_DIR}"' EXIT

if ! command -v dpkg-deb >/dev/null 2>&1; then
    echo "[deb] dpkg-deb not found; this script must run on Linux (Debian/Ubuntu)" >&2
    exit 1
fi

STAGE="${WORK_DIR}/vinput-agent_${VERSION}_all"
INSTALL_DIR="${STAGE}/opt/vinput-agent"
mkdir -p "${INSTALL_DIR}" "${STAGE}/DEBIAN" "${STAGE}/lib/systemd/system"

echo "[deb] Staging payload into /opt/vinput-agent..."
for item in \
    core behavior ocr rag macro security platform_iface entrypoints sdk scheduler \
    platform installer; do
    if [ -d "${REPO_ROOT}/${item}" ]; then
        mkdir -p "${INSTALL_DIR}/${item}"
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
cp "${SCRIPT_DIR}/vinput-agent.service" "${STAGE}/lib/systemd/system/vinput-agent.service"

cat > "${STAGE}/DEBIAN/control" <<EOF
Package: vinput-agent
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Depends: python3 (>= 3.10)
Maintainer: vinput-agent <noreply@localhost>
Description: Virtual input layer AI desktop proxy
 Virtual display, input interception, Wubi/Bezier injection, keyframe OCR/RAG,
 MCP server, GUI control panel and script CLI sharing one kernel IPC bus.
EOF

cat > "${STAGE}/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
INSTALL_DIR="/opt/vinput-agent"
if [ ! -f "${INSTALL_DIR}/config.yaml" ] && [ -f "${INSTALL_DIR}/config.example.yaml" ]; then
    cp "${INSTALL_DIR}/config.example.yaml" "${INSTALL_DIR}/config.yaml"
    chmod 600 "${INSTALL_DIR}/config.yaml"
fi
if [ ! -f "${INSTALL_DIR}/baseline.json" ] && command -v python3 >/dev/null 2>&1; then
    (cd "${INSTALL_DIR}" && python3 vscreen_cli.py init-baseline "${INSTALL_DIR}/baseline.json") || \
        echo "[vinput-agent] WARNING: baseline initialization failed; daemon will refuse to start" >&2
    [ -f "${INSTALL_DIR}/baseline.json" ] && chmod 600 "${INSTALL_DIR}/baseline.json" || true
fi
if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
    systemctl enable vinput-agent.service || true
    systemctl start vinput-agent.service || true
fi
exit 0
EOF

cat > "${STAGE}/DEBIAN/prerm" <<'EOF'
#!/bin/sh
set -e
if command -v systemctl >/dev/null 2>&1; then
    systemctl stop vinput-agent.service || true
    systemctl disable vinput-agent.service || true
fi
exit 0
EOF

cat > "${STAGE}/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e
if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
fi
exit 0
EOF

chmod 755 "${STAGE}/DEBIAN/postinst" "${STAGE}/DEBIAN/prerm" "${STAGE}/DEBIAN/postrm"

mkdir -p "${DIST_DIR}"
OUT_DEB="${DIST_DIR}/vinput-agent_${VERSION}_all.deb"
echo "[deb] Running dpkg-deb..."
dpkg-deb --build --root-owner-group "${STAGE}" "${OUT_DEB}"
echo "[deb] Built ${OUT_DEB}"
echo "[deb] Install with the self-deleting wrapper: bash installer/linux/install.sh ${OUT_DEB}"
