"""Direct video-stream buffer, keyframe, event and activity-report tests."""

from __future__ import annotations

from pathlib import Path
import sys
import threading
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from PIL import Image

from core.video_stream import VideoStreamService


def _wait_for(predicate, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class _FakeCapture:
    def __init__(self, colors=None):
        self.colors = list(colors or [(255, 255, 255), (0, 0, 0)])
        self.count = 0
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            color = self.colors[self.count % len(self.colors)]
            self.count += 1
        return {
            "ok": True,
            "status": "ok",
            "image": Image.new("RGB", (160, 90), color),
            "ts_ms": int(time.time() * 1000),
            "width": 160,
            "height": 90,
        }


class _FakeRag:
    def __init__(self):
        self.items = []

    def add_keyframe(self, **kwargs):
        self.items.append(kwargs)


class TestVideoStreamService(unittest.TestCase):
    def test_buffer_keyframes_input_events_and_report(self):
        capture = _FakeCapture()
        service = VideoStreamService(
            capture,
            fps=50,
            buffer_frames=4,
            buffer_width=160,
            buffer_height=90,
            frame_diff_threshold=0.01,
            max_interval_ms=100000,
            min_keyframe_interval_ms=0,
            capture_desc="fake-dxgi",
        )
        service.start()
        try:
            self.assertTrue(
                _wait_for(lambda: service.status()["frames_processed"] >= 10),
                service.status(),
            )
            status = service.status()
            self.assertTrue(status["running"])
            self.assertEqual(status["backend"], "fake-dxgi")
            self.assertLessEqual(status["buffer_len"], 4)
            self.assertGreaterEqual(status["keyframe_count"], 2)
            self.assertGreaterEqual(status["events"], 1)

            latest = service.latest_frame()
            self.assertTrue(latest["ok"])
            frame = latest["frame"]
            self.assertEqual(frame["width"], 160)
            self.assertEqual(frame["height"], 90)
            self.assertEqual(frame["image_format"], "jpeg")
            image_bytes = __import__("base64").b64decode(frame["image_base64"])
            self.assertTrue(image_bytes.startswith(b"\xff\xd8"))

            service.add_input_event(
                {"kind": "mouse_click", "ts": int(time.time() * 1000), "x": 12, "y": 34, "button": "left", "down": True}
            )
            service.add_input_event(
                {"kind": "mouse_wheel", "ts": int(time.time() * 1000), "delta_x": 0, "delta_y": -2}
            )
            service.add_input_event({"kind": "key_down", "ts": int(time.time() * 1000), "code": 65})
            report = service.activity_report()
            self.assertTrue(report["ok"])
            self.assertIn("鼠标按下", report["summary"])
            self.assertIn("鼠标滚轮", report["summary"])
            self.assertIn("键盘按键", report["summary"])
            self.assertGreater(report["events"], 3)
            self.assertTrue(report["timeline"])
        finally:
            service.stop()
        self.assertFalse(service.status()["running"])

    def test_keyframe_ocr_window_change_and_rag(self):
        capture = _FakeCapture([(255, 255, 255)])
        calls = {"n": 0}
        rag = _FakeRag()

        def window_provider():
            calls["n"] += 1
            title = "编辑器" if calls["n"] == 1 else "浏览器"
            return {"ok": True, "title": title, "process": "demo.exe", "pid": 123, "hwnd": 456}

        def fake_ocr(png):
            self.assertTrue(png.startswith(b"\x89PNG"))
            return {"ok": True, "text": "测试 OCR 文本", "confidence": 0.92}

        service = VideoStreamService(
            capture,
            fps=30,
            buffer_frames=8,
            buffer_width=160,
            buffer_height=90,
            frame_diff_threshold=0.5,
            max_interval_ms=100000,
            min_keyframe_interval_ms=0,
            ocr_fn=fake_ocr,
            rag=rag,
            rag_lock=threading.RLock(),
            window_provider=window_provider,
            window_poll_ms=100,
            capture_desc="fake-dxgi",
        )
        service.start()
        try:
            self.assertTrue(
                _wait_for(
                    lambda: service.status()["ocr_done"] >= 1
                    and any(e["kind"] == "window_change" for e in service.recent_events()["events"]),
                    timeout=5.0,
                ),
                (service.status(), service.recent_events()),
            )
            self.assertTrue(
                _wait_for(
                    lambda: any(e["summary"] == "切换到前台窗口：浏览器 [demo.exe]" for e in service.recent_events()["events"])
                    or any("浏览器" in e["summary"] for e in service.recent_events()["events"]),
                    timeout=3.0,
                ),
                service.recent_events(),
            )
            keyframes = service.recent_keyframes()["keyframes"]
            self.assertTrue(
                any(k["ocr_text"] == "测试 OCR 文本" and k["ocr_status"] == "ok" for k in keyframes),
                keyframes,
            )
            self.assertTrue(any(r.get("ocr_text") == "测试 OCR 文本" for r in rag.items), rag.items)
            events = service.recent_events()["events"]
            self.assertTrue(any(e["kind"] == "keyframe" for e in events))
            report = service.activity_report()
            self.assertIn("测试 OCR 文本", report["summary"])
            self.assertIn("浏览器", report["summary"])
        finally:
            service.stop()


if __name__ == "__main__":
    unittest.main()
