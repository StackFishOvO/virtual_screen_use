"""Background runtime workers started during daemon startup.

- KeyframePipeline: periodic real screen capture → frame-diff gating → OCR →
  RAG indexing, reusing ocr.KeyframeExtractor and rag.RAGIndex.
- KinematicsWorker: consumes real intercept events from the native input adapter
  and feeds behavior.KinematicsRecorder on a background thread.

Both workers are intentionally honest: when capture/OCR fails they record an
error status and never synthesize frames or events.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path
import queue
import threading
import time
from typing import Any, Callable

from behavior.kinematics import InputSample, KinematicsRecorder
from ocr import KeyframeExtractor, OCRResult, run_ocr
from rag import RAGIndex


def compute_frame_diff(previous: bytes | None, current: bytes | None) -> float:
    """Normalized changed-pixel ratio for 8-bit gray thumbnails.

    Falls back to a byte-identity comparison when thumbnails are unavailable.
    Returns 1.0 for the first frame.
    """
    if previous is None or current is None or len(previous) == 0 or len(current) == 0:
        return 1.0
    if len(previous) != len(current):
        return 1.0
    if previous == current:
        return 0.0
    total = len(current)
    # Subsample very large buffers to keep per-tick cost bounded.
    stride = max(1, total // 20000)
    changed = 0
    checked = 0
    for i in range(0, total, stride):
        checked += 1
        if abs(current[i] - previous[i]) > 16:
            changed += 1
    return changed / checked if checked else 0.0


class KeyframePipeline:
    """Periodic capture → keyframe decision → OCR → RAG worker."""

    def __init__(
        self,
        capture_fn: Callable[[], dict[str, Any]],
        keyframe: KeyframeExtractor,
        rag: RAGIndex,
        *,
        rag_lock: threading.RLock | None = None,
        sample_rate_hz: int = 2,
        frame_diff_threshold: float = 0.05,
        max_interval_ms: int = 5000,
        ocr_runner: Callable[[bytes], OCRResult] = run_ocr,
        log_fn: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.capture_fn = capture_fn
        self.keyframe = keyframe
        self.rag = rag
        self.rag_lock = rag_lock or threading.RLock()
        self.sample_rate_hz = max(1, int(sample_rate_hz))
        self.interval_s = 1.0 / self.sample_rate_hz
        self.frame_diff_threshold = float(frame_diff_threshold)
        self.max_interval_ms = int(max_interval_ms)
        self.ocr_runner = ocr_runner
        self.log_fn = log_fn

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._prev_frame: bytes | None = None
        self._last_ocr_monotonic: float | None = None
        self._last_keyframe_ms: int | None = None
        self._lock = threading.RLock()

        # Observable real status
        self.samples = 0
        self.capture_failures = 0
        self.ocr_runs = 0
        self.ocr_failures = 0
        self.keyframes = 0
        self.last_error: str | None = None
        self.last_capture_ts: float | None = None
        self.last_keyframe_ts: float | None = None
        self.last_decision: dict[str, Any] | None = None
        self.last_ocr_status: str | None = None
        self.recent_events: deque[dict[str, Any]] = deque(maxlen=20)

    # -- lifecycle -----------------------------------------------------
    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="vscreen-keyframe-pipeline", daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._thread = None

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _record(self, event: str, **extra: Any) -> None:
        item = {"ts": round(time.time(), 3), "event": event, **extra}
        self.recent_events.append(item)
        if self.log_fn is not None:
            try:
                self.log_fn(f"pipeline.{event}", extra)
            except Exception:
                pass

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self.sample_once()
            except Exception as exc:  # keep the worker alive, record the real error
                with self._lock:
                    self.last_error = str(exc)
                self._record("sample_exception", error=str(exc))
            elapsed = time.monotonic() - started
            wait_s = max(0.05, self.interval_s - elapsed)
            self._stop.wait(wait_s)

    # -- single iteration ----------------------------------------------
    def sample_once(self) -> dict[str, Any]:
        """Capture one real frame and possibly emit a keyframe. Returns decision info."""
        with self._lock:
            self.samples += 1
        res = self.capture_fn()
        if not res.get("ok"):
            status = str(res.get("status", "error"))
            err = f"capture failed ({status}): {res.get('error')}"
            with self._lock:
                self.capture_failures += 1
                self.last_error = err
            self._record("capture_failed", status=status, error=res.get("error"))
            return {"ok": False, "status": status, "error": err}

        png = bytes(res.get("png_bytes") or b"")
        thumb = res.get("thumb_bytes")
        frame_for_diff = thumb if isinstance(thumb, (bytes, bytearray)) and thumb else png
        prev = self._prev_frame
        self._prev_frame = bytes(frame_for_diff)
        diff = compute_frame_diff(prev, frame_for_diff)
        now_mono = time.monotonic()
        now_ms = int(time.time() * 1000)

        with self._lock:
            self.last_capture_ts = time.time()
            self.last_error = None

        due_forced = (
            self._last_keyframe_ms is not None
            and (now_ms - self._last_keyframe_ms) >= self.max_interval_ms
        )
        need_ocr = (
            prev is None
            or diff > self.frame_diff_threshold
            or due_forced
        )
        if not need_ocr:
            return {"ok": True, "status": "skip", "is_keyframe": False, "frame_diff": round(diff, 4)}

        ocr_res = self.ocr_runner(png) if png else OCRResult(False, "error", "none", "", 0.0, [], error="empty frame")
        with self._lock:
            self.ocr_runs += 1
            self._last_ocr_monotonic = now_mono
            self.last_ocr_status = ocr_res.status
        if not ocr_res.ok:
            with self._lock:
                self.ocr_failures += 1
                self.last_error = f"OCR failed ({ocr_res.status}): {ocr_res.error}"
            self._record("ocr_failed", status=ocr_res.status, error=ocr_res.error)
            # Still advance the keyframe state machine so the same frame is not
            # re-OCRed on every tick when OCR itself is broken.
            decision = self.keyframe.evaluate(now_ms, diff, "")
            self._record("ocr_failed_decision", reason=decision.reason, frame_diff=round(diff, 4))
            return {
                "ok": False,
                "status": "ocr_failed",
                "ocr_status": ocr_res.status,
                "error": ocr_res.error,
                "frame_diff": round(diff, 4),
            }

        decision = self.keyframe.evaluate(now_ms, diff, ocr_res.text)
        info = {
            "ok": True,
            "status": "keyframe" if decision.is_keyframe else "skip",
            "is_keyframe": decision.is_keyframe,
            "reason": decision.reason,
            "frame_diff": round(decision.frame_diff, 4),
            "text_diff": round(decision.text_diff, 4),
            "frame_id": None,
        }
        with self._lock:
            self.last_decision = info
        if decision.is_keyframe or self._last_keyframe_ms is None:
            self._last_keyframe_ms = now_ms
        if decision.is_keyframe:
            with self.rag_lock:
                rec = self.rag.add_keyframe(
                    now_ms,
                    ocr_res.text,
                    ocr_res.confidence,
                    decision.reason,
                    frame_png=png,
                )
            with self._lock:
                self.keyframes += 1
                self.last_keyframe_ts = time.time()
            info["frame_id"] = rec.frame_id
            self._record(
                "keyframe",
                frame_id=rec.frame_id,
                reason=decision.reason,
                frame_diff=round(diff, 4),
                text_len=len(ocr_res.text),
                confidence=round(ocr_res.confidence, 4),
            )
        return info

    def status_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running(),
                "sample_rate_hz": self.sample_rate_hz,
                "samples": self.samples,
                "capture_failures": self.capture_failures,
                "ocr_runs": self.ocr_runs,
                "ocr_failures": self.ocr_failures,
                "keyframes": self.keyframes,
                "last_error": self.last_error,
                "last_capture_ts": self.last_capture_ts,
                "last_keyframe_ts": self.last_keyframe_ts,
                "last_decision": self.last_decision,
                "last_ocr_status": self.last_ocr_status,
                "recent_events": list(self.recent_events),
            }


def sample_from_intercept_event(ev: dict[str, Any]) -> InputSample | None:
    """Convert a native intercept event dict into a kinematics InputSample."""
    kind = ev.get("kind")
    ts = float(ev.get("ts", time.time() * 1000.0))
    if kind in ("mouse_move", "mouse_drag"):
        return InputSample(
            timestamp_ms=ts,
            kind="mouse_move",
            x=float(ev.get("x", 0.0)),
            y=float(ev.get("y", 0.0)),
        )
    if kind == "mouse_click" and ev.get("down"):
        return InputSample(
            timestamp_ms=ts,
            kind="mouse_click",
            x=float(ev.get("x", 0.0)),
            y=float(ev.get("y", 0.0)),
        )
    if kind in ("key_down", "key_up"):
        return InputSample(timestamp_ms=ts, kind=str(kind), code=int(ev.get("code", 0)))
    return None


class KinematicsWorker:
    """Background thread consuming real intercept events into KinematicsRecorder."""

    def __init__(self, recorder: KinematicsRecorder, *, max_queue: int = 2000) -> None:
        self.recorder = recorder
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=max_queue)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.consumed = 0
        self.dropped = 0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="vscreen-kinematics-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._thread = None

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def submit(self, ev: dict[str, Any]) -> None:
        try:
            self._queue.put_nowait(ev)
        except queue.Full:
            with self._lock:
                self.dropped += 1

    def _run(self) -> None:
        while not self._stop.is_set() or not self._queue.empty():
            try:
                ev = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            sample = sample_from_intercept_event(ev)
            if sample is None:
                continue
            self.recorder.record(sample)
            with self._lock:
                self.consumed += 1

    def status_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running(),
                "consumed": self.consumed,
                "dropped": self.dropped,
                "queued": self._queue.qsize(),
            }
