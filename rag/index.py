"""Lightweight local RAG index for keyframe OCR records.

Supports:
- Text retrieval over OCR output with confidence-based down-weighting
  (< 0.60 marked as `low_confidence`).
- Reserved `image_embedding` field (defaults to None / JSON null).
- Reserved `register_visual_token`, `compute_image_embedding`, and `analyze_frame`.
- `micro_model_enabled: bool = False` toggle.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any
import uuid


def compute_image_embedding(frame_png: bytes) -> list[float] | None:
    """Reserved image embedding interface. Returns None while micro_model is disabled."""
    _ = frame_png
    return None


def analyze_frame(frame_png: bytes) -> str:
    """Reserved frame understanding interface."""
    _ = frame_png
    return ""


@dataclass
class RAGRecord:
    frame_id: str
    timestamp_ms: int
    ocr_text: str
    ocr_confidence: float
    image_embedding: list[float] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def low_confidence(self) -> bool:
        return self.ocr_confidence < 0.60

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "timestamp_ms": self.timestamp_ms,
            "ocr_text": self.ocr_text,
            "ocr_confidence": round(self.ocr_confidence, 4),
            "image_embedding": self.image_embedding,
            "metadata": {
                **self.metadata,
                "low_confidence": self.low_confidence,
            },
        }


def _tokenize(text: str) -> set[str]:
    """Simple Unicode-friendly tokenizer (words + CJK bigrams/unigrams)."""
    lowered = text.lower()
    tokens: set[str] = set()
    for m in re.finditer(r"[a-z0-9_]+", lowered):
        tokens.add(m.group(0))
    cjk = re.findall(r"[\u4e00-\u9fff]", lowered)
    tokens.update(cjk)
    for i in range(len(cjk) - 1):
        tokens.add(cjk[i] + cjk[i + 1])
    return tokens


class RAGIndex:
    """In-memory RAG index for OCR keyframes and visual tokens."""

    def __init__(
        self,
        ocr_confidence_threshold: float = 0.60,
        micro_model_enabled: bool = False,
    ) -> None:
        self.ocr_confidence_threshold = ocr_confidence_threshold
        self.micro_model_enabled = micro_model_enabled
        self.records: list[RAGRecord] = []
        self.visual_tokens: dict[str, str] = {}

    def add_keyframe(
        self,
        timestamp_ms: int,
        ocr_text: str,
        ocr_confidence: float,
        keyframe_reason: str,
        window_title: str = "",
        url: str = "",
        frame_png: bytes | None = None,
        frame_id: str | None = None,
    ) -> RAGRecord:
        embedding = None
        if self.micro_model_enabled and frame_png is not None:
            embedding = compute_image_embedding(frame_png)
        record = RAGRecord(
            frame_id=frame_id or str(uuid.uuid4()).upper(),
            timestamp_ms=int(timestamp_ms),
            ocr_text=ocr_text,
            ocr_confidence=float(ocr_confidence),
            image_embedding=embedding,
            metadata={
                "window_title": window_title,
                "url": url,
                "keyframe_reason": keyframe_reason,
                "low_confidence": float(ocr_confidence) < self.ocr_confidence_threshold,
            },
        )
        self.records.append(record)
        return record

    def register_visual_token(
        self,
        token_id: str,
        image_bytes: bytes,
        ocr_text: str | None = None,
    ) -> None:
        """Store token_id → ocr_text mapping; image embedding stays reserved (None)."""
        _ = image_bytes
        self.visual_tokens[token_id] = ocr_text or ""

    def search(self, query: str, top_k: int = 5) -> list[dict[str, Any]]:
        """Rank keyframes by exact substring match, token overlap, and OCR confidence."""
        q = query.strip().lower()
        if not q:
            return []
        q_tokens = _tokenize(q)
        scored: list[tuple[float, RAGRecord]] = []
        for rec in self.records:
            text_low = rec.ocr_text.lower()
            score = 0.0
            if q in text_low:
                score += 1.0
            r_tokens = _tokenize(text_low)
            if q_tokens and r_tokens:
                overlap = len(q_tokens & r_tokens) / len(q_tokens)
                score += overlap
            if score <= 0.0:
                continue
            # Down-weight low-confidence OCR entries
            conf_weight = 0.4 if rec.ocr_confidence < self.ocr_confidence_threshold else max(0.6, rec.ocr_confidence)
            scored.append((score * conf_weight, rec))

        scored.sort(key=lambda item: (item[0], item[1].timestamp_ms), reverse=True)
        return [
            {"score": round(score, 4), "record": rec.to_dict()}
            for score, rec in scored[:top_k]
        ]
