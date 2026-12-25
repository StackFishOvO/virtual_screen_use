#!/usr/bin/env bash
# Self-delete helper for POSIX installers.
#
# Usage: self_delete.sh <installer-package-or-script> [more paths...]
#
# Deletes the given installer artifacts and then deletes this helper itself.
# On POSIX an executing script may unlink its own path safely (the inode stays
# open until the process exits).
#
# LIMITATION (documented in README.md): a user can copy the installer before
# running it; self-deletion cannot prevent that.
set -u

for target in "$@"; do
    [ -n "${target}" ] || continue
    if [ -e "${target}" ] || [ -L "${target}" ]; then
        rm -f -- "${target}" || true
    fi
done

self_path="${BASH_SOURCE[0]:-$0}"
if [ -f "${self_path}" ]; then
    rm -f -- "${self_path}" || true
fi
