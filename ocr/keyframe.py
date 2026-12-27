"""Keyframe extraction state machine + cross-platform OCR runner.

- macOS OCR backend: OpenCV + RapidOCR ONNX (PP-OCRv4 det/rec + cls)
  with models fetched from HF Mirror (https://hf-mirror.com/SWHL/RapidOCR).
  Does NOT use Tesseract or Apple Vision on macOS.
- Windows OCR backend: built-in Windows.Media.Ocr (WinRT) via Windows
  PowerShell, with the local Tesseract CLI as a fallback.
- Linux baseline: Tesseract 5.x CLI (`chi_sim+eng`).
- Missing OCR runtime/models return status="unsupported" / "blocked" cleanly.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
APPLE_OCR_DIR = REPO_ROOT / "platform" / "apple" / "ocr"
WINDOWS_OCR_SCRIPT = REPO_ROOT / "platform" / "windows" / "ocr_win.ps1"


@dataclass
class OCRResult:
    ok: bool
    status: str  # "ok" | "unsupported" | "blocked" | "error"
    engine: str
    text: str
    confidence: float
    lines: list[dict[str, Any]]
    elapsed_ms: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "engine": self.engine,
            "text": self.text,
            "confidence": round(self.confidence, 4),
            "lines": self.lines,
            "elapsed_ms": self.elapsed_ms,
            "error": self.error,
        }


def edit_distance_ratio(a: str, b: str) -> float:
    """Normalized Levenshtein distance in [0.0, 1.0]."""
    if a == b:
        return 0.0
    if not a or not b:
        return 1.0
    m, n = len(a), len(b)
    prev = list(range(n + 1))
    for i in range(1, m + 1):
        cur = [i] + [0] * n
        ca = a[i - 1]
        for j in range(1, n + 1):
            cost = 0 if ca == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[n] / max(m, n)


@dataclass
class KeyframeDecision:
    is_keyframe: bool
    reason: str  # "forced" | "frame_diff" | "text_diff" | "skip"
    frame_diff: float
    text_diff: float
    dt_ms: int


class KeyframeExtractor:
    """Keyframe gating state machine."""

    def __init__(
        self,
        frame_diff_threshold: float = 0.05,
        text_diff_threshold: float = 0.10,
        max_interval_ms: int = 5000,
    ) -> None:
        self.frame_diff_threshold = frame_diff_threshold
        self.text_diff_threshold = text_diff_threshold
        self.max_interval_ms = max_interval_ms
        self._last_ts: int | None = None
        self._last_text: str = ""

    def evaluate(
        self,
        timestamp_ms: int,
        frame_diff: float,
        ocr_text: str = "",
    ) -> KeyframeDecision:
        if self._last_ts is None:
            self._last_ts = timestamp_ms
            self._last_text = ocr_text
            return KeyframeDecision(True, "forced", frame_diff, 0.0, 0)

        dt_ms = max(0, timestamp_ms - self._last_ts)
        text_diff = edit_distance_ratio(self._last_text, ocr_text) if ocr_text else 0.0

        if frame_diff > self.frame_diff_threshold:
            self._last_ts = timestamp_ms
            if ocr_text:
                self._last_text = ocr_text
            return KeyframeDecision(True, "frame_diff", frame_diff, text_diff, dt_ms)

        if text_diff > self.text_diff_threshold:
            self._last_ts = timestamp_ms
            self._last_text = ocr_text
            return KeyframeDecision(True, "text_diff", frame_diff, text_diff, dt_ms)

        if dt_ms >= self.max_interval_ms:
            self._last_ts = timestamp_ms
            if ocr_text:
                self._last_text = ocr_text
            return KeyframeDecision(True, "forced", frame_diff, text_diff, dt_ms)

        return KeyframeDecision(False, "skip", frame_diff, text_diff, dt_ms)


def _find_apple_ocr_runtime() -> tuple[Path, Path, Path] | None:
    """Locate (python_bin, helper_script, models_dir) for RapidOCR on macOS."""
    helper = APPLE_OCR_DIR / "ocr_openCV.py"
    if not helper.is_file():
        return None
    py_candidates = [
        APPLE_OCR_DIR / ".venv" / "bin" / "python",
    ]
    models_candidates = [
        APPLE_OCR_DIR / "models",
    ]
    py_bin = next((p for p in py_candidates if p.is_file()), None)
    models_dir = next(
        (m for m in models_candidates if (m / "PP-OCRv4" / "ch_PP-OCRv4_det_infer.onnx").is_file()),
        None,
    )
    if py_bin is None or models_dir is None:
        return None
    return py_bin, helper, models_dir


def _run_rapidocr(image_path: Path) -> OCRResult:
    rt = _find_apple_ocr_runtime()
    if rt is None:
        return OCRResult(
            ok=False,
            status="blocked",
            engine="OpenCV+RapidOCR",
            text="",
            confidence=0.0,
            lines=[],
            error="RapidOCR venv or ONNX models missing; run platform/apple/ocr/download_models.py",
        )
    py_bin, helper, models_dir = rt
    try:
        proc = subprocess.run(
            [str(py_bin), str(helper), str(image_path), "--models-dir", str(models_dir)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            return OCRResult(
                ok=False,
                status="error",
                engine="OpenCV+RapidOCR",
                text="",
                confidence=0.0,
                lines=[],
                error=proc.stderr.strip() or f"exit={proc.returncode}",
            )
        payload = json.loads(proc.stdout)
        return OCRResult(
            ok=True,
            status="ok",
            engine=str(payload.get("engine", "OpenCV+RapidOCR")),
            text=str(payload.get("text", "")),
            confidence=float(payload.get("confidence", 0.0)),
            lines=list(payload.get("lines", [])),
            elapsed_ms=float(payload.get("elapsed_ms", 0.0)),
        )
    except Exception as exc:
        return OCRResult(
            ok=False,
            status="error",
            engine="OpenCV+RapidOCR",
            text="",
            confidence=0.0,
            lines=[],
            error=str(exc),
        )


def _normalize_cjk_spacing(text: str) -> str:
    """Windows.Media.Ocr inserts spaces between CJK characters; collapse those."""
    return re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", text)


def _run_windows_ocr(image_path: Path) -> OCRResult:
    """Run the built-in Windows.Media.Ocr engine through Windows PowerShell."""
    ps = shutil.which("powershell.exe") or shutil.which("powershell")
    if not WINDOWS_OCR_SCRIPT.is_file():
        return OCRResult(
            ok=False,
            status="unsupported",
            engine="windows_media_ocr",
            text="",
            confidence=0.0,
            lines=[],
            error=f"Windows OCR helper missing: {WINDOWS_OCR_SCRIPT}",
        )
    if not ps:
        return OCRResult(
            ok=False,
            status="unsupported",
            engine="windows_media_ocr",
            text="",
            confidence=0.0,
            lines=[],
            error="Windows PowerShell not found",
        )
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            [
                ps,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(WINDOWS_OCR_SCRIPT),
                "-Path",
                str(image_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            status = "unsupported" if "No Windows OCR recognizer" in detail else "error"
            return OCRResult(
                ok=False,
                status=status,
                engine="windows_media_ocr",
                text="",
                confidence=0.0,
                lines=[],
                elapsed_ms=round(elapsed_ms, 2),
                error=detail or f"exit={proc.returncode}",
            )
        raw = proc.stdout.lstrip("\ufeff").strip()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            return OCRResult(
                ok=False,
                status="error",
                engine="windows_media_ocr",
                text="",
                confidence=0.0,
                lines=[],
                elapsed_ms=round(elapsed_ms, 2),
                error=f"invalid JSON from Windows OCR: {exc}",
            )
        lines = []
        for item in payload.get("lines", []):
            if isinstance(item, dict):
                normalized = dict(item)
                normalized["text"] = _normalize_cjk_spacing(str(item.get("text", "")))
                lines.append(normalized)
            else:
                lines.append(item)
        return OCRResult(
            ok=True,
            status="ok",
            engine=str(payload.get("engine", "windows_media_ocr")),
            text=_normalize_cjk_spacing(str(payload.get("text", ""))),
            confidence=float(payload.get("confidence", 0.85)),
            lines=lines,
            elapsed_ms=round(elapsed_ms, 2),
        )
    except Exception as exc:
        return OCRResult(
            ok=False,
            status="error",
            engine="windows_media_ocr",
            text="",
            confidence=0.0,
            lines=[],
            error=str(exc),
        )


def _run_tesseract(image_path: Path) -> OCRResult:
    exe = shutil.which("tesseract")
    if not exe:
        return OCRResult(
            ok=False,
            status="unsupported",
            engine="tesseract",
            text="",
            confidence=0.0,
            lines=[],
            error="tesseract binary not found in PATH",
        )
    try:
        proc = subprocess.run(
            [exe, str(image_path), "stdout", "-l", "chi_sim+eng"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            return OCRResult(
                ok=False,
                status="error",
                engine="tesseract",
                text="",
                confidence=0.0,
                lines=[],
                error=proc.stderr.strip() or f"exit={proc.returncode}",
            )
        text = proc.stdout.strip()
        return OCRResult(
            ok=True,
            status="ok",
            engine="tesseract",
            text=text,
            confidence=0.80 if text else 0.0,
            lines=[{"text": ln, "confidence": 0.80, "box": []} for ln in text.splitlines() if ln.strip()],
        )
    except Exception as exc:
        return OCRResult(
            ok=False,
            status="error",
            engine="tesseract",
            text="",
            confidence=0.0,
            lines=[],
            error=str(exc),
        )


def run_ocr(image: bytes | str | Path) -> OCRResult:
    """Run platform-appropriate local OCR on a PNG path or raw PNG bytes."""
    cleanup: Path | None = None
    if isinstance(image, (bytes, bytearray)):
        tf = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tf.write(image)
        tf.close()
        image_path = Path(tf.name)
        cleanup = image_path
    else:
        image_path = Path(image)

    try:
        if not image_path.is_file():
            return OCRResult(
                ok=False,
                status="error",
                engine="none",
                text="",
                confidence=0.0,
                lines=[],
                error=f"image not found: {image_path}",
            )
        if sys.platform == "darwin":
            return _run_rapidocr(image_path)
        if sys.platform == "win32":
            result = _run_windows_ocr(image_path)
            if result.ok or result.status != "unsupported":
                return result
            if shutil.which("tesseract"):
                return _run_tesseract(image_path)
            return result
        return _run_tesseract(image_path)
    finally:
        if cleanup is not None:
            cleanup.unlink(missing_ok=True)
