"""Direct video-stream buffer, keyframes, events, and activity summary.

The service is intentionally independent from the capture API: callers pass a
``capture_fn`` (DXGI duplication in production, a fake in tests).  A capture
thread ingests frames at the target fps, keeps an in-memory ring buffer of
JPEG previews, detects keyframes from gray-thumbnail differences, runs OCR on
keyframes in a small serial worker, and records foreground-window and input
events for later activity summaries.
"""

from __future__ import annotations

import base64
from collections import deque
from io import BytesIO
from queue import Empty, Full, Queue
import threading
import time
from typing import Any, Callable

from .pipeline import compute_frame_diff

_MAX_EVENTS = 500
_MAX_KEYFRAMES = 200


def _clip(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class VideoStreamService:
    """Continuous DXGI/Duplication-style video stream with keyframe analysis."""

    def __init__(
        self,
        capture_fn: Callable[[], dict[str, Any]],
        *,
        fps: float = 15.0,
        buffer_frames: int = 30,
        buffer_width: int = 1280,
        buffer_height: int = 720,
        frame_diff_threshold: float = 0.05,
        max_interval_ms: int = 5000,
        min_keyframe_interval_ms: int = 250,
        ocr_fn: Callable[[bytes], Any] | None = None,
        rag: Any = None,
        rag_lock: threading.RLock | None = None,
        window_provider: Callable[[], dict[str, Any]] | None = None,
        window_poll_ms: int = 500,
        capture_desc: str = "dxgi",
        log_fn: Callable[[str, dict[str, Any] | None], None] | None = None,
    ) -> None:
        self.capture_fn = capture_fn
        self.fps = max(1.0, min(60.0, float(fps)))
        self.buffer_frames = max(1, int(buffer_frames))
        self.buffer_width = max(64, int(buffer_width))
        self.buffer_height = max(64, int(buffer_height))
        self.frame_diff_threshold = float(frame_diff_threshold)
        self.max_interval_ms = int(max_interval_ms)
        self.min_keyframe_interval_ms = int(min_keyframe_interval_ms)
        self.ocr_fn = ocr_fn
        self.rag = rag
        self.rag_lock = rag_lock or threading.RLock()
        self.window_provider = window_provider
        self.window_poll_ms = max(100, int(window_poll_ms))
        self.capture_desc = capture_desc
        self._log_fn = log_fn

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ocr_thread: threading.Thread | None = None
        self._ocr_queue: Queue[tuple[int, bytes] | None] = Queue(maxsize=16)

        self._frames: deque[dict[str, Any]] = deque(maxlen=self.buffer_frames)
        self._keyframes: deque[dict[str, Any]] = deque(maxlen=_MAX_KEYFRAMES)
        self._events: deque[dict[str, Any]] = deque(maxlen=_MAX_EVENTS)
        self._event_seq = 0
        self._frame_seq = 0
        self._previous_thumb: bytes | None = None
        self._last_keyframe_ts_ms: int | None = None
        self._last_window_key: tuple[str, str] | None = None
        self._last_window_poll = 0.0
        self._window: dict[str, Any] = {"title": "", "process": ""}

        self._started_ms: int | None = None
        self._last_frame_ms: int | None = None
        self._last_error: str | None = None
        self._frames_captured = 0
        self._frames_empty = 0
        self._frames_bad = 0
        self._frames_processed = 0
        self._keyframe_count = 0
        self._ocr_pending = 0
        self._ocr_done = 0
        self._ocr_failed = 0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def start(self) -> dict[str, Any]:
        if self.running:
            return {"ok": True, "status": "already_running"}
        self._stop.clear()
        self._started_ms = int(time.time() * 1000)
        self._thread = threading.Thread(target=self._capture_loop, name="vinput-video-stream", daemon=True)
        if self.ocr_fn is not None:
            self._ocr_thread = threading.Thread(target=self._ocr_loop, name="vinput-stream-ocr", daemon=True)
            self._ocr_thread.start()
        self._thread.start()
        self._add_event("stream_started", "", {"fps": self.fps, "desc": self.capture_desc})
        return {"ok": True, "status": "started"}

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None
        if self._ocr_thread is not None and self._ocr_thread.is_alive():
            try:
                self._ocr_queue.put_nowait(None)
            except Full:
                pass
            self._ocr_thread.join(timeout=5.0)
        self._ocr_thread = None
        self._add_event("stream_stopped", "", {})
        return {"ok": True, "status": "stopped"}

    # ------------------------------------------------------------------
    # Capture loop
    # ------------------------------------------------------------------
    def _capture_loop(self) -> None:
        period = 1.0 / self.fps
        next_tick = time.monotonic()
        while not self._stop.is_set():
            try:
                result = self.capture_fn()
            except Exception as exc:  # noqa: BLE001 - stream must survive capture errors
                self._record_error(f"capture exception: {type(exc).__name__}: {exc}")
                self._stop.wait(period)
                continue
            if not isinstance(result, dict):
                self._record_error(f"capture returned {type(result).__name__}, expected dict")
            elif not result.get("ok", False):
                err = str(result.get("error") or result.get("status") or "capture failed")
                if err != self._last_error:
                    self._record_error(err)
            elif result.get("image") is not None:
                ts_ms = int(result.get("ts_ms") or time.time() * 1000)
                try:
                    self._process_frame(result["image"], ts_ms)
                except Exception as exc:  # noqa: BLE001
                    self._frames_bad += 1
                    self._record_error(f"frame processing failed: {type(exc).__name__}: {exc}")
            else:
                self._frames_empty += 1

            next_tick += period
            sleep_s = next_tick - time.monotonic()
            if sleep_s < 0:
                next_tick = time.monotonic()
                sleep_s = 0
            if sleep_s > 0:
                self._stop.wait(sleep_s)

    def _record_error(self, message: str) -> None:
        self._last_error = message
        if self._log_fn is not None:
            try:
                self._log_fn("video_stream_error", {"error": message})
            except Exception:  # noqa: BLE001
                pass

    def _to_preview(self, image: Any) -> tuple[Any, Any, int, int, bytes]:
        from PIL import Image

        if isinstance(image, (bytes, bytearray, memoryview)):
            source = Image.open(BytesIO(bytes(image)))
            source.load()
        elif isinstance(image, Image.Image):
            source = image
        else:
            source = Image.fromarray(image)
        if source.mode != "RGB":
            source = source.convert("RGB")
        width, height = source.size
        scale = min(1.0, self.buffer_width / max(1, width), self.buffer_height / max(1, height))
        if scale < 1.0:
            preview = source.resize((max(1, int(width * scale)), max(1, int(height * scale))), Image.BILINEAR)
        else:
            preview = source
        gray = preview.convert("L").resize((160, 90)).tobytes()
        return preview, source, width, height, gray

    def _process_frame(self, image: Any, ts_ms: int) -> None:
        preview, source, width, height, thumb = self._to_preview(image)
        diff = compute_frame_diff(self._previous_thumb, thumb)
        self._previous_thumb = thumb

        window = self._poll_window(ts_ms)
        window_changed = self._update_window_event(window, ts_ms)

        now_ms = ts_ms
        last_kf = self._last_keyframe_ts_ms
        reason: str | None = None
        if last_kf is None:
            reason = "first"
        elif now_ms - last_kf >= self.max_interval_ms:
            reason = "max_interval"
        elif diff > self.frame_diff_threshold and now_ms - last_kf >= self.min_keyframe_interval_ms:
            reason = "frame_diff"
        elif window_changed and now_ms - last_kf >= self.min_keyframe_interval_ms:
            reason = "window_change"

        jpeg_buf = BytesIO()
        preview.save(jpeg_buf, format="JPEG", quality=70)
        jpeg = jpeg_buf.getvalue()

        with self._lock:
            self._frame_seq += 1
            frame_id = self._frame_seq
            is_keyframe = reason is not None
            frame: dict[str, Any] = {
                "frame_id": frame_id,
                "ts_ms": now_ms,
                "width": width,
                "height": height,
                "jpeg": jpeg,
                "frame_diff": round(diff, 4),
                "is_keyframe": is_keyframe,
                "keyframe_reason": reason,
                "ocr_status": "none" if not is_keyframe else ("pending" if self.ocr_fn else "skipped"),
                "ocr_text": "",
                "ocr_confidence": 0.0,
                "ocr_error": None,
                "window_title": window.get("title", ""),
                "process": window.get("process", ""),
                "event_id": None,
            }
            self._frames.append(frame)
            self._frames_processed += 1
            self._frames_captured += 1
            self._last_frame_ms = now_ms
            self._window = window
            if is_keyframe:
                self._keyframe_count += 1
                self._last_keyframe_ts_ms = now_ms
                self._keyframes.append(frame)

        if is_keyframe:
            event_id = self._add_event(
                "keyframe",
                f"画面变化（{reason}，差异 {diff:.2f}）",
                {"frame_id": frame_id, "reason": reason, "frame_diff": round(diff, 4)},
                ts_ms=now_ms,
            )
            with self._lock:
                frame["event_id"] = event_id
            if self.ocr_fn is not None:
                png_buf = BytesIO()
                source.save(png_buf, format="PNG")
                self._ocr_pending += 1
                try:
                    self._ocr_queue.put_nowait((frame_id, png_buf.getvalue()))
                except Full:
                    self._ocr_pending -= 1
                    with self._lock:
                        frame["ocr_status"] = "dropped"
                        frame["ocr_error"] = "ocr queue full"
                    self._update_keyframe_event(frame, "关键帧 OCR 队列已满，已跳过")
            else:
                self._update_keyframe_event(frame, f"画面变化（{reason}，差异 {diff:.2f}）")

    def _poll_window(self, now_ms: int) -> dict[str, Any]:
        if self.window_provider is None:
            return dict(self._window)
        now = time.monotonic() * 1000
        if now - self._last_window_poll < self.window_poll_ms and self._window:
            return dict(self._window)
        self._last_window_poll = now
        try:
            info = self.window_provider()
        except Exception:  # noqa: BLE001
            info = None
        if isinstance(info, dict) and info.get("ok"):
            return {
                "title": str(info.get("title") or ""),
                "process": str(info.get("process") or ""),
                "process_path": str(info.get("process_path") or ""),
                "pid": info.get("pid"),
                "hwnd": info.get("hwnd"),
            }
        return dict(self._window)

    def _update_window_event(self, window: dict[str, Any], ts_ms: int) -> bool:
        key = (str(window.get("title") or ""), str(window.get("process") or ""))
        if key == self._last_window_key:
            return False
        self._last_window_key = key
        if not key[0] and not key[1]:
            return False
        title = key[0] or "（无标题）"
        process = f" [{key[1]}]" if key[1] else ""
        self._add_event(
            "window_change",
            f"切换到前台窗口：{_clip(title, 100)}{process}",
            {"title": key[0], "process": key[1], "pid": window.get("pid")},
            ts_ms=ts_ms,
        )
        return True

    # ------------------------------------------------------------------
    # OCR worker
    # ------------------------------------------------------------------
    def _ocr_loop(self) -> None:
        while True:
            try:
                item = self._ocr_queue.get(timeout=0.2)
            except Empty:
                if self._stop.is_set():
                    return
                continue
            if item is None:
                return
            frame_id, png = item
            try:
                raw = self.ocr_fn(png) if self.ocr_fn is not None else None
                if hasattr(raw, "to_dict"):
                    raw = raw.to_dict()
                if not isinstance(raw, dict):
                    raise ValueError("ocr_fn returned non-dict result")
                text = str(raw.get("text") or "")
                confidence = float(raw.get("confidence") or 0.0)
                ok = bool(raw.get("ok"))
                frame = self._frame_by_id(frame_id)
                if frame is not None:
                    with self._lock:
                        frame["ocr_status"] = "ok" if ok else "failed"
                        frame["ocr_text"] = text
                        frame["ocr_confidence"] = confidence
                        frame["ocr_error"] = raw.get("error")
                    self._update_keyframe_event(frame, None)
                    if ok and self.rag is not None:
                        try:
                            with self.rag_lock:
                                self.rag.add_keyframe(
                                    timestamp_ms=int(frame["ts_ms"]),
                                    ocr_text=text,
                                    ocr_confidence=confidence,
                                    keyframe_reason=str(frame.get("keyframe_reason") or ""),
                                    window_title=str(frame.get("window_title") or ""),
                                    frame_png=None,
                                    frame_id=f"stream-{frame_id}",
                                )
                        except Exception as exc:  # noqa: BLE001
                            self._record_error(f"rag add_keyframe failed: {type(exc).__name__}: {exc}")
                with self._lock:
                    self._ocr_done += 1
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._ocr_failed += 1
                frame = self._frame_by_id(frame_id)
                if frame is not None:
                    with self._lock:
                        frame["ocr_status"] = "failed"
                        frame["ocr_error"] = f"{type(exc).__name__}: {exc}"
                    self._update_keyframe_event(frame, None)
            finally:
                with self._lock:
                    self._ocr_pending = max(0, self._ocr_pending - 1)

    def _frame_by_id(self, frame_id: int) -> dict[str, Any] | None:
        for frame in reversed(self._frames):
            if frame.get("frame_id") == frame_id:
                return frame
        for frame in reversed(self._keyframes):
            if frame.get("frame_id") == frame_id:
                return frame
        return None

    def _update_keyframe_event(self, frame: dict[str, Any], override_text: str | None) -> None:
        event_id = frame.get("event_id")
        if event_id is None:
            return
        text = override_text if override_text is not None else str(frame.get("ocr_text") or "")
        if not text:
            if frame.get("ocr_status") == "pending":
                text = "OCR 进行中"
            elif frame.get("ocr_status") in ("failed", "dropped"):
                text = f"OCR 不可用（{frame.get('ocr_error') or frame.get('ocr_status')}）"
            else:
                text = f"画面变化（{frame.get('keyframe_reason')}，差异 {float(frame.get('frame_diff') or 0):.2f}）"
        else:
            text = _clip(text, 160)
        with self._lock:
            for event in reversed(self._events):
                if event.get("id") == event_id:
                    event["summary"] = f"关键帧：{text}"
                    event["data"]["ocr_text"] = frame.get("ocr_text", "")
                    event["data"]["ocr_status"] = frame.get("ocr_status")
                    break

    # ------------------------------------------------------------------
    # Events / input
    # ------------------------------------------------------------------
    def _add_event(self, kind: str, summary: str, data: dict[str, Any] | None = None, *, ts_ms: int | None = None) -> int:
        with self._lock:
            self._event_seq += 1
            event_id = self._event_seq
            event = {
                "id": event_id,
                "ts_ms": int(ts_ms if ts_ms is not None else time.time() * 1000),
                "kind": kind,
                "summary": summary,
                "data": data or {},
            }
            self._events.append(event)
            return event_id

    def add_input_event(self, event: dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        kind = str(event.get("kind") or "")
        ts_ms = int(event.get("ts_ms") or event.get("ts") or time.time() * 1000)
        x = event.get("x")
        y = event.get("y")
        if kind in ("mouse_click", "mouse.click", "click"):
            button = event.get("button", "left")
            down = event.get("down")
            phase = "按下" if down is not False else "松开"
            summary = f"鼠标{phase}：{button}（{x}, {y}）"
        elif kind in ("mouse_wheel", "mouse.wheel", "wheel"):
            summary = f"鼠标滚轮：x={event.get('delta_x', 0)}，y={event.get('delta_y', 0)}"
        elif kind in ("key_down", "key.down", "key"):
            summary = f"键盘按键：{event.get('code', event.get('key', '?'))}"
        elif kind in ("key_up", "key.up"):
            return
        else:
            summary = f"输入事件：{kind}"
        self._add_event("input", summary, {"kind": kind, "x": x, "y": y, "button": event.get("button"), "code": event.get("code")}, ts_ms=ts_ms)

    # ------------------------------------------------------------------
    # Query APIs
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._lock:
            buf = len(self._frames)
            latest = self._frames[-1] if self._frames else None
            return {
                "ok": True,
                "status": "running" if self.running else "stopped",
                "running": self.running,
                "backend": self.capture_desc,
                "fps": self.fps,
                "buffer_max": self.buffer_frames,
                "buffer_len": buf,
                "buffer_width": self.buffer_width,
                "buffer_height": self.buffer_height,
                "frames_captured": self._frames_captured,
                "frames_processed": self._frames_processed,
                "frames_empty": self._frames_empty,
                "frames_bad": self._frames_bad,
                "keyframe_count": self._keyframe_count,
                "ocr_pending": self._ocr_pending,
                "ocr_done": self._ocr_done,
                "ocr_failed": self._ocr_failed,
                "events": len(self._events),
                "started_ms": self._started_ms,
                "uptime_ms": (int(time.time() * 1000) - self._started_ms) if self._started_ms else 0,
                "last_frame_ms": self._last_frame_ms,
                "latest_frame_id": latest.get("frame_id") if latest else None,
                "latest_frame_ts_ms": latest.get("ts_ms") if latest else None,
                "last_error": self._last_error,
            }

    def latest_frame(self, *, include_image: bool = True) -> dict[str, Any]:
        with self._lock:
            if not self._frames:
                return {"ok": False, "status": "no_frame", "error": "no frames captured yet"}
            frame = dict(self._frames[-1])
        return {"ok": True, "status": "ok", "frame": self._frame_payload(frame, include_image)}

    def _frame_payload(self, frame: dict[str, Any], include_image: bool) -> dict[str, Any]:
        payload = {
            "frame_id": frame.get("frame_id"),
            "ts_ms": frame.get("ts_ms"),
            "width": frame.get("width"),
            "height": frame.get("height"),
            "frame_diff": frame.get("frame_diff"),
            "is_keyframe": frame.get("is_keyframe"),
            "keyframe_reason": frame.get("keyframe_reason"),
            "ocr_status": frame.get("ocr_status"),
            "ocr_text": frame.get("ocr_text", ""),
            "ocr_confidence": frame.get("ocr_confidence", 0.0),
            "window_title": frame.get("window_title", ""),
            "process": frame.get("process", ""),
        }
        if include_image:
            payload["image_base64"] = base64.b64encode(bytes(frame.get("jpeg") or b"")).decode("ascii")
            payload["image_format"] = "jpeg"
        return payload

    def recent_keyframes(self, *, limit: int = 20, include_image: bool = False) -> dict[str, Any]:
        limit = max(1, min(200, int(limit)))
        with self._lock:
            frames = [dict(f) for f in list(self._keyframes)[-limit:]]
        return {"ok": True, "status": "ok", "keyframes": [self._frame_payload(f, include_image) for f in frames]}

    def recent_events(self, *, limit: int = 200, since_ms: int | None = None) -> dict[str, Any]:
        limit = max(1, min(_MAX_EVENTS, int(limit)))
        with self._lock:
            events = [dict(e) for e in self._events]
        if since_ms is not None:
            events = [e for e in events if int(e.get("ts_ms") or 0) >= int(since_ms)]
        return {"ok": True, "status": "ok", "events": events[-limit:]}

    def activity_report(self, *, since_ms: int | None = None, limit: int = 200) -> dict[str, Any]:
        limit = max(1, min(_MAX_EVENTS, int(limit)))
        with self._lock:
            events = [dict(e) for e in self._events]
            started = self._started_ms
            last_ms = self._last_frame_ms
            frames = self._frames_processed
            keyframes = self._keyframe_count
        if since_ms is not None:
            events = [e for e in events if int(e.get("ts_ms") or 0) >= int(since_ms)]
        events = events[-limit:]
        anchor = started or (events[0]["ts_ms"] if events else int(time.time() * 1000))

        def rel(ts_ms: int) -> str:
            sec = max(0.0, (int(ts_ms) - int(anchor)) / 1000.0)
            return f"+{int(sec // 60):02d}:{sec % 60:04.1f}"

        lines = [f"采集时长：{(max(0, (last_ms or anchor) - anchor) / 1000):.1f} 秒；帧 {frames}；关键帧 {keyframes}；事件 {len(events)}。"]
        for event in events:
            lines.append(f"[{rel(int(event.get('ts_ms') or anchor))}] {event.get('summary')}")
        if len(lines) == 1:
            lines.append("没有捕获到用户活动事件。")
        return {
            "ok": True,
            "status": "ok",
            "running": self.running,
            "since_ms": anchor,
            "frames": frames,
            "keyframes": keyframes,
            "events": len(events),
            "timeline": events,
            "summary": "\n".join(lines),
        }
