#!/usr/bin/env bash
set -euo pipefail

# Build production Apple (macOS) native adapters without requiring an Xcode project.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APPLE_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
OUT_DIR="${APPLE_DIR}/build"

if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "[build_apple] Skipping Apple native build on $(uname -s) (unsupported platform)"
    exit 0
fi

mkdir -p "${OUT_DIR}"
SWIFT_CACHE="/tmp/vscreen_swift_module_cache"
mkdir -p "${SWIFT_CACHE}"
SWIFT_FLAGS=(-O -module-cache-path "${SWIFT_CACHE}")

echo "[build_apple] Building vscreen_display..."
clang -fobjc-arc -O2 \
    -framework Foundation -framework CoreGraphics -framework AppKit \
    -framework ImageIO -framework UniformTypeIdentifiers \
    "${APPLE_DIR}/display/vscreen_display.m" \
    -o "${OUT_DIR}/vscreen_display"

echo "[build_apple] Building vscreen_input..."
swiftc "${SWIFT_FLAGS[@]}" \
    "${APPLE_DIR}/input/vscreen_input.swift" \
    -o "${OUT_DIR}/vscreen_input" \
    -framework AppKit -framework CoreGraphics -framework Carbon -framework ApplicationServices

echo "[build_apple] Building vscreen_ime..."
clang -fobjc-arc -O2 \
    -framework Foundation -framework Carbon -framework AppKit \
    "${APPLE_DIR}/ime/vscreen_ime.m" \
    -o "${OUT_DIR}/vscreen_ime"

echo "[build_apple] Building vscreen_machine_code..."
swiftc "${SWIFT_FLAGS[@]}" \
    "${APPLE_DIR}/security/vscreen_machine_code.swift" \
    -o "${OUT_DIR}/vscreen_machine_code" \
    -framework IOKit -framework CryptoKit -framework Foundation

echo "[build_apple] Building secure_exit helpers..."
swiftc "${SWIFT_FLAGS[@]}" \
    "${APPLE_DIR}/input/secure_exit/AuthCore.swift" \
    "${APPLE_DIR}/input/secure_exit/make_auth.swift" \
    -o "${OUT_DIR}/make_auth" \
    -framework Foundation -framework CryptoKit

swiftc "${SWIFT_FLAGS[@]}" \
    "${APPLE_DIR}/input/secure_exit/AuthCore.swift" \
    "${APPLE_DIR}/input/secure_exit/password_dialog.swift" \
    -o "${OUT_DIR}/password_dialog" \
    -framework AppKit -framework Foundation -framework CryptoKit

swiftc "${SWIFT_FLAGS[@]}" \
    "${APPLE_DIR}/input/secure_exit/AuthCore.swift" \
    "${APPLE_DIR}/input/secure_exit/hotkey_daemon.swift" \
    -o "${OUT_DIR}/hotkey_daemon" \
    -framework AppKit -framework Carbon -framework Foundation -framework CryptoKit

echo "[build_apple] Done. Artifacts in ${OUT_DIR}:"
ls -1 "${OUT_DIR}"
