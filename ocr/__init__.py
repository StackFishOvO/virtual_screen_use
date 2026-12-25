"""Keyframe extraction and OCR abstraction."""

from .keyframe import (
    OCRResult,
    KeyframeDecision,
    KeyframeExtractor,
    edit_distance_ratio,
    run_ocr,
)

__all__ = [
    "OCRResult",
    "KeyframeDecision",
    "KeyframeExtractor",
    "edit_distance_ratio",
    "run_ocr",
]
