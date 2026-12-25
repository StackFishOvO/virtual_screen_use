#!/usr/bin/env python3
"""Download PP-OCRv4 ONNX models through Hugging Face Mirror (hf-mirror.com).

The models are hosted at https://hf-mirror.com/SWHL/RapidOCR (mirror of SWHL/RapidOCR).
Downloads always use HF_ENDPOINT=https://hf-mirror.com; each file is verified by
SHA-256 (LFS oid from the HF API) and size. Existing verified files are reused offline.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

HF_ENDPOINT = "https://hf-mirror.com"
REPO_ID = "SWHL/RapidOCR"
ROOT = Path(__file__).resolve().parent
MODELS_DIR = ROOT / "models"

# (remote path in repo, expected size, expected sha256 / HF LFS oid)
MODELS = [
    (
        "PP-OCRv4/ch_PP-OCRv4_det_infer.onnx",
        4745517,
        "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9",
    ),
    (
        "PP-OCRv4/ch_PP-OCRv4_rec_infer.onnx",
        10857958,
        "48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b",
    ),
    (
        "PP-OCRv1/ch_ppocr_mobile_v2.0_cls_infer.onnx",
        585532,
        "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c",
    ),
]


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify(path: Path, size: int, digest: str) -> bool:
    return path.is_file() and path.stat().st_size == size and sha256_of(path) == digest


def main() -> int:
    # Must be set before importing huggingface_hub so every HTTP request goes to hf-mirror.
    os.environ["HF_ENDPOINT"] = HF_ENDPOINT
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

    from huggingface_hub import hf_hub_download  # imported after HF_ENDPOINT is set

    print(f"INFO  hf_endpoint={os.environ['HF_ENDPOINT']}")
    print(f"INFO  hf_repo={REPO_ID}")
    MODELS_DIR.mkdir(parents=True, exist_ok=True)

    manifest = {
        "hf_endpoint": HF_ENDPOINT,
        "repo_id": REPO_ID,
        "repo_url": f"{HF_ENDPOINT}/{REPO_ID}",
        "downloaded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "models": [],
    }
    failed = False
    for remote, size, digest in MODELS:
        local = MODELS_DIR / remote
        cached = verify(local, size, digest)
        if cached:
            print(f"PASS  model_cached  {remote} size={size} sha256={digest[:16]}…")
        else:
            if local.exists():
                local.unlink()
            print(f"INFO  downloading  {HF_ENDPOINT}/{REPO_ID}/resolve/main/{remote}")
            try:
                got = Path(
                    hf_hub_download(
                        repo_id=REPO_ID,
                        filename=remote,
                        local_dir=str(MODELS_DIR),
                    )
                )
            except Exception as exc:  # network / mirror errors are reported, not hidden
                failed = True
                print(f"FAIL  model_download  {remote}: {type(exc).__name__}: {exc}")
                continue
            if got.resolve() != local.resolve() and got.is_file():
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_bytes(got.read_bytes())
            if not verify(local, size, digest):
                failed = True
                actual = sha256_of(local) if local.is_file() else "missing"
                print(f"FAIL  model_checksum  {remote} actual={actual} expected={digest}")
                continue
            print(f"PASS  model_downloaded  {remote} size={size} sha256={digest[:16]}…")

        manifest["models"].append(
            {
                "file": remote,
                "local_path": str(local.relative_to(ROOT)),
                "size": size,
                "sha256": digest,
                "source_url": f"{HF_ENDPOINT}/{REPO_ID}/resolve/main/{remote}",
            }
        )

    if not failed:
        (MODELS_DIR / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        )
        print(f"PASS  hf_models_ready  dir={MODELS_DIR.relative_to(ROOT)} count={len(manifest['models'])}")
        return 0
    print("RESULT: BLOCKED (HF Mirror model download failed)")
    return 2


if __name__ == "__main__":
    sys.exit(main())
