"""Local RAG index for keyframe OCR records."""

from .index import (
    RAGRecord,
    RAGIndex,
    compute_image_embedding,
    analyze_frame,
)

__all__ = [
    "RAGRecord",
    "RAGIndex",
    "compute_image_embedding",
    "analyze_frame",
]
