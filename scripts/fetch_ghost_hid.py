#!/usr/bin/env python3
"""Download the pinned GhostHID Android source and apply vinput's patch.

The source is never vendored in this repository. Builds fetch the upstream
archive from GitHub into ``build/ghost-hid-src`` (gitignored), verify that it
is the pinned commit, and apply ``android/ghost-hid-vinput.patch`` on top.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

GHOST_HID_REPO_URL = "https://github.com/ShubhamJ010/ghost-hid"
GHOST_HID_COMMIT = "7d45b80217274087afe85760fb0fc50560004d38"
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DEST = REPO_ROOT / "build" / "ghost-hid-src"
DEFAULT_PATCH = REPO_ROOT / "android" / "ghost-hid-vinput.patch"
MARKER_NAME = ".vinput-ghost-hid.json"
ARCHIVE_RETRIES = 3
DOWNLOAD_TIMEOUT_SECONDS = 120


class GhostHidFetchError(RuntimeError):
    """Raised when GhostHID cannot be downloaded, extracted, or patched."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _archive_url(repo_url: str, commit: str) -> str:
    return f"{repo_url.rstrip('/')}/archive/{commit}.zip"


def _download_archive(url: str, target: Path) -> None:
    print(f"[ghosthid] downloading {url}")
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "vinput-agent-build/1.0",
            "Accept": "application/zip, application/octet-stream",
        },
    )
    last_error: BaseException | None = None
    for attempt in range(1, ARCHIVE_RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
                with target.open("wb") as handle:
                    shutil.copyfileobj(response, handle)
            return
        except (
            http.client.HTTPException,
            urllib.error.URLError,
            TimeoutError,
            OSError,
        ) as exc:
            last_error = exc
            if attempt == ARCHIVE_RETRIES:
                break
            wait = 2 * attempt
            print(f"[ghosthid] download attempt {attempt} failed ({exc}); retrying in {wait}s")
            time.sleep(wait)
    raise GhostHidFetchError(f"could not download {url}: {last_error}")


def _extract_safe(archive: Path, extract_root: Path) -> Path:
    extract_root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            posix_name = PurePosixPath(info.filename)
            if posix_name.is_absolute() or ".." in posix_name.parts:
                raise GhostHidFetchError(f"unsafe path in archive: {info.filename}")
            # Reject symlinks from third-party archives; the upstream archive
            # contains regular files only.
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise GhostHidFetchError(f"symlink in archive not supported: {info.filename}")
        bundle.extractall(extract_root)
    roots = [entry for entry in extract_root.iterdir() if entry.is_dir()]
    if len(roots) != 1:
        raise GhostHidFetchError(
            f"expected one root directory in archive, found {[entry.name for entry in roots]}"
        )
    source = roots[0]
    if not (source / "gradlew.bat").is_file() or not (source / "app" / "build.gradle.kts").is_file():
        raise GhostHidFetchError("download did not produce a GhostHID source tree")
    return source


def _resolve_patch(patch_path: Path | None) -> Path | None:
    if patch_path is None:
        return None
    patch = patch_path if patch_path.is_absolute() else REPO_ROOT / patch_path
    if not patch.is_file():
        raise GhostHidFetchError(f"patch file not found: {patch}")
    return patch


def _marker_payload(repo_url: str, commit: str, patch: Path | None) -> dict[str, object]:
    return {
        "repo": repo_url,
        "commit": commit,
        "patch": str(patch.relative_to(REPO_ROOT)) if patch and patch.is_relative_to(REPO_ROOT) else (str(patch) if patch else None),
        "patch_sha256": _sha256(patch) if patch else None,
    }


def _source_is_current(dest: Path, marker: dict[str, object]) -> bool:
    marker_path = dest / MARKER_NAME
    if not marker_path.is_file():
        return False
    try:
        existing = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return existing == marker and (dest / "gradlew").is_file()


def _run_patch_command(command: list[str], source: Path) -> None:
    env = os.environ.copy()
    # The fetched tree is normally nested inside the vinput git checkout. Stop
    # git from discovering that outer repository, otherwise git apply treats
    # the patch paths as repo-root paths and silently skips every file.
    env["GIT_CEILING_DIRECTORIES"] = str(source.resolve().parent)
    result = subprocess.run(command, cwd=source, capture_output=True, text=True, env=env)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise GhostHidFetchError(f"cannot apply GhostHID patch: {detail}")


def _apply_patch(source: Path, patch: Path) -> None:
    git = shutil.which("git")
    if git:
        _run_patch_command([git, "apply", "--check", str(patch)], source)
        _run_patch_command([git, "apply", str(patch)], source)
        return
    patch_exe = shutil.which("patch")
    if not patch_exe:
        raise GhostHidFetchError("Git or patch is required to apply GhostHID's vinput patch")
    _run_patch_command([patch_exe, "-p1", "-i", str(patch)], source)


def fetch_ghost_hid(
    dest: Path | None = None,
    *,
    repo_url: str = GHOST_HID_REPO_URL,
    commit: str = GHOST_HID_COMMIT,
    patch_path: Path | None = DEFAULT_PATCH,
    archive_path: Path | None = None,
    force: bool = False,
) -> Path:
    """Ensure ``dest`` contains the pinned, patched GhostHID source tree."""
    dest = Path(dest) if dest is not None else DEFAULT_DEST
    patch = _resolve_patch(patch_path)
    marker = _marker_payload(repo_url, commit, patch)
    if not force and _source_is_current(dest, marker):
        print(f"[ghosthid] reusing {dest}")
        return dest

    if dest.exists():
        print(f"[ghosthid] replacing existing {dest}")
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="vinput-ghost-hid-") as temp_name:
        temp = Path(temp_name)
        archive = Path(archive_path) if archive_path is not None else temp / "ghost-hid.zip"
        if archive_path is None:
            _download_archive(_archive_url(repo_url, commit), archive)
        else:
            archive = archive.resolve()
            if not archive.is_file():
                raise GhostHidFetchError(f"archive not found: {archive}")
        source = _extract_safe(archive, temp / "extract")
        shutil.copytree(source, dest)

    if patch is not None:
        print(f"[ghosthid] applying {patch.name}")
        _apply_patch(dest, patch)
    else:
        print("[ghosthid] no patch requested")
    (dest / MARKER_NAME).write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
    print(f"[ghosthid] source ready at {dest} (commit {commit})")
    return dest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST, help=f"target directory (default: {DEFAULT_DEST})")
    parser.add_argument("--repo-url", default=GHOST_HID_REPO_URL, help="upstream GitHub repository URL")
    parser.add_argument("--commit", default=GHOST_HID_COMMIT, help="upstream commit to download")
    parser.add_argument("--patch", type=Path, default=DEFAULT_PATCH, help="vinput patch to apply")
    parser.add_argument("--no-patch", action="store_true", help="skip the vinput patch")
    parser.add_argument("--archive", type=Path, help="use a local source zip instead of downloading")
    parser.add_argument("--force", action="store_true", help="ignore an existing checkout and refetch")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        fetch_ghost_hid(
            args.dest,
            repo_url=args.repo_url,
            commit=args.commit,
            patch_path=None if args.no_patch else args.patch,
            archive_path=args.archive,
            force=args.force,
        )
    except GhostHidFetchError as exc:
        print(f"[ghosthid] error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
