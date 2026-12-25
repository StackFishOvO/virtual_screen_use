#!/usr/bin/env python3
"""OpenCV + ONNX Runtime (RapidOCR PP-OCRv4) OCR helper for platform/apple/ocr.

Models must be downloaded through Hugging Face Mirror (https://hf-mirror.com/SWHL/RapidOCR)
using download_models.py. OpenCV handles image I/O, color conversion, and box annotation.
Does NOT use Tesseract or Apple Vision.
"""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def fail(msg: str, rc: int = 1) -> int:
    print(f"OCR_HELPER_ERROR: {msg}", file=sys.stderr)
    return rc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--models-dir", default=str(ROOT / "models"), help="directory containing PP-OCRv4 & PP-OCRv1 ONNX files")
    ap.add_argument("--annotate", default=None, help="write an image with OCR boxes drawn by OpenCV")
    ap.add_argument("--json-out", default=None, help="also save the JSON result to this file")
    ap.add_argument("--quiet", action="store_true", help="do not print JSON to stdout")
    args = ap.parse_args()

    models_root = Path(args.models_dir)
    model_files = {
        "det": models_root / "PP-OCRv4/ch_PP-OCRv4_det_infer.onnx",
        "rec": models_root / "PP-OCRv4/ch_PP-OCRv4_rec_infer.onnx",
        "cls": models_root / "PP-OCRv1/ch_ppocr_mobile_v2.0_cls_infer.onnx",
    }
    missing = [str(p) for p in model_files.values() if not p.is_file()]
    if missing:
        return fail(
            "missing ONNX models: " + ", ".join(missing) + " (run download_models.py via hf-mirror.com)",
            rc=2,
        )

    try:
        import cv2
        import numpy as np
        import onnxruntime as ort
        from rapidocr_onnxruntime import RapidOCR
    except Exception as exc:
        return fail(f"python dependency import failed: {type(exc).__name__}: {exc}", rc=1)

    try:
        rapidocr_version = importlib.metadata.version("rapidocr_onnxruntime")
    except importlib.metadata.PackageNotFoundError:
        rapidocr_version = "unknown"
    engine_name = (
        f"OpenCV {cv2.__version__} + RapidOCR {rapidocr_version} "
        f"(onnxruntime {ort.__version__}, PP-OCRv4 det/rec + cls ONNX)"
    )

    img = cv2.imread(args.image, cv2.IMREAD_COLOR)
    if img is None:
        return fail(f"OpenCV could not read image: {args.image}", rc=1)
    height, width = img.shape[:2]
    _gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

    t0 = time.perf_counter()
    try:
        engine = RapidOCR(
            det_model_path=str(model_files["det"]),
            rec_model_path=str(model_files["rec"]),
            cls_model_path=str(model_files["cls"]),
        )
        res, _elapse = engine(img)
    except Exception as exc:
        return fail(f"RapidOCR inference failed: {type(exc).__name__}: {exc}", rc=1)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    lines = []
    for item in res or []:
        try:
            box, text, score = item[0], item[1], float(item[2])
        except Exception:
            continue
        if not str(text).strip():
            continue
        lines.append(
            {
                "text": str(text),
                "confidence": round(score, 4),
                "box": [[round(float(pt[0]), 1), round(float(pt[1]), 1)] for pt in box],
            }
        )

    text = "\n".join(line["text"] for line in lines)
    confidence = round(sum(line["confidence"] for line in lines) / len(lines), 4) if lines else 0.0
    payload = {
        "engine": engine_name,
        "image": args.image,
        "width": width,
        "height": height,
        "text": text,
        "confidence": confidence,
        "lines": lines,
        "elapsed_ms": elapsed_ms,
        "models_source": "https://hf-mirror.com/SWHL/RapidOCR",
    }

    if args.annotate:
        annotated = img.copy()
        for line in lines:
            pts = [[int(round(x)), int(round(y))] for x, y in line["box"]]
            cv2.polylines(annotated, [np.array(pts, dtype="int32")], True, (0, 220, 0), 3)
            x0, y0 = pts[0]
            cv2.putText(
                annotated,
                f"{line['confidence']:.2f}",
                (max(0, x0), max(24, y0 - 8)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.8,
                (0, 90, 255),
                2,
                cv2.LINE_AA,
            )
        if not cv2.imwrite(args.annotate, annotated):
            return fail(f"OpenCV could not write annotated image: {args.annotate}", rc=1)

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    if not args.quiet:
        print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
