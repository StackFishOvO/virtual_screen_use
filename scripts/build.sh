#!/usr/bin/env bash
set -euo pipefail

# Cross-platform build entrypoint.
# Builds only the native adapters appropriate for the current OS so that
# platform-specific APIs never block compilation on other platforms.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
OS_NAME="$(uname -s)"

echo "[build] Detected OS: ${OS_NAME}"

case "${OS_NAME}" in
    MINGW*|MSYS*|CYGWIN*)
        echo "[build] Building Windows Python and Node.js packages..."
        if ! command -v powershell.exe >/dev/null 2>&1; then
            echo "[build] powershell.exe not found; cannot build Windows packages." >&2
            exit 1
        fi
        PS_SCRIPT="${REPO_ROOT}/scripts/build_windows.ps1"
        if command -v cygpath >/dev/null 2>&1; then
            PS_SCRIPT="$(cygpath -w "${PS_SCRIPT}")"
        fi
        powershell.exe -NoProfile -ExecutionPolicy Bypass -File "${PS_SCRIPT}"
        ;;
    *)
        echo "[build] Fetching pinned GhostHID source from GitHub..."
        python3 "${SCRIPT_DIR}/fetch_ghost_hid.py"
        # Syntax-check the platform-independent Python core
        echo "[build] Checking Python core modules..."
        python3 -m py_compile \
            "${REPO_ROOT}/behavior/"*.py \
            "${REPO_ROOT}/ocr/"*.py \
            "${REPO_ROOT}/rag/"*.py \
            "${REPO_ROOT}/macro/"*.py \
            "${REPO_ROOT}/security/"*.py \
            "${REPO_ROOT}/core/"*.py \
            "${REPO_ROOT}/platform_iface/bridge.py" \
            "${REPO_ROOT}/entrypoints/cli/"*.py \
            "${REPO_ROOT}/entrypoints/gui/"*.py \
            "${REPO_ROOT}/entrypoints/mcp_server/"*.py \
            "${REPO_ROOT}/sdk/python/"*.py \
            "${REPO_ROOT}/scheduler/"*.py \
            "${REPO_ROOT}/vscreen_cli.py" \
            "${REPO_ROOT}/vinput-agent"

        case "${OS_NAME}" in
            Darwin)
                bash "${REPO_ROOT}/platform/apple/scripts/build_apple.sh"
                ;;
            Linux)
                echo "[build] Python core checked. Native Linux adapters are not included in this release."
                ;;
            *)
                echo "[build] Unknown OS '${OS_NAME}': Python core verified; native adapters skipped."
                ;;
        esac
        ;;
esac

echo "[build] Build complete."
