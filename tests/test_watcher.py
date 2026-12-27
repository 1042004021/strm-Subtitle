"""新片入库监听（LibraryWatcher）测试。"""
from __future__ import annotations

import logging
import tempfile
import threading
import time
import unittest
from pathlib import Path

from app.config import Config
from app.main import _idle_wait
from app.watcher import LibraryWatcher
from app.web import LiveStatus

LOG = logging.getLogger("test.watcher")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False


class TestLibraryWatcher(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="emsub-watch-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.media = self.tmp / "media"
        (self.media / "movies/A").mkdir(parents=True)
        (self.media / "movies/A/A.strm").write_text("http://example.invalid/a.mkv\n", encoding="utf-8")
        self.cfg = Config.from_env({"MEDIA_PATHS": str(self.media), "WATCH_INTERVAL_SECONDS": "15"})

    def _start(self, interval: float = 0.08):
        status = LiveStatus()
        stop = threading.Event()
        w = LibraryWatcher(self.cfg, status, LOG, stop_event=stop, interval=interval)
        w.start()
        self.addCleanup(w.stop)
        return w, status, stop

    @staticmethod
    def _wait(cond, timeout: float = 4.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cond():
                return True
            time.sleep(0.02)
        return False

    def test_baseline_and_subtitle_or_other_files_do_not_trigger(self):
        w, status, _ = self._start()
        base = w.known_media
        self.assertEqual({Path(p).name for p in base}, {"A.strm"})

        # 程序写字幕 / 海报更新等非媒体文件变化不应触发同步（否则会死循环）
        (self.media / "movies/A/A.zh-CN.srt").write_text("subtitle", encoding="utf-8")
        (self.media / "movies/A/poster.jpg").write_bytes(b"x")
        (self.media / "movies/A/readme.txt").write_text("t", encoding="utf-8")
        time.sleep(0.45)
        self.assertFalse(status.trigger_event.is_set())
        self.assertEqual(w.known_media, base)
        self.assertIsNone(status.snapshot()["watch"]["last_event_at"])

    def test_new_media_file_triggers_once_and_records_event(self):
        w, status, _ = self._start()
        new_file = self.media / "movies/B/B.strm"
        new_file.parent.mkdir(parents=True)
        new_file.write_text("http://example.invalid/b.mkv\n", encoding="utf-8")
        self.assertTrue(self._wait(lambda: status.trigger_event.is_set()), "new .strm should trigger sync")
        self.assertIn(str(new_file), w.known_media)
        snap = status.snapshot()
        self.assertIsNotNone(snap["watch"]["last_event_at"])
        self.assertIn("新增 1 个媒体文件", snap["watch"]["last_event"])
        self.assertIn("B.strm", snap["watch"]["last_event"])

        # 一次变化只触发一次（事件被消费后不会反复触发）
        status.trigger_event.clear()
        time.sleep(0.35)
        self.assertFalse(status.trigger_event.is_set())

        # 新增剧集视频文件同样触发
        ep = self.media / "tv/Show/Season 1/Show.S01E01.mkv"
        ep.parent.mkdir(parents=True)
        ep.write_bytes(b"video")
        self.assertTrue(self._wait(lambda: status.trigger_event.is_set()))
        self.assertIn("Show.S01E01.mkv", status.snapshot()["watch"]["last_event"])

        # 删除媒体文件也触发（用于更新媒体库快照）
        status.trigger_event.clear()
        ep.unlink()
        self.assertTrue(self._wait(lambda: status.trigger_event.is_set()))
        self.assertIn("移除 1 个媒体文件", status.snapshot()["watch"]["last_event"])

        # 之后再无变化 → 不再触发
        status.trigger_event.clear()
        time.sleep(0.35)
        self.assertFalse(status.trigger_event.is_set())

    def test_stop_ends_thread(self):
        w, status, _ = self._start(interval=0.05)
        self.assertTrue(w._thread is not None and w._thread.is_alive())
        w.stop()
        self.assertFalse(w._thread.is_alive())
        # 停止后新增文件不会再触发
        (self.media / "movies/C.strm").write_text("http://x", encoding="utf-8")
        time.sleep(0.25)
        self.assertFalse(status.trigger_event.is_set())

    def test_watcher_stop_does_not_set_external_stop_event(self):
        # 主循环用同一个 stop_event 控制退出；保存设置时重启监听（调用 watcher.stop()）不能误停主进程
        external = threading.Event()
        w = LibraryWatcher(self.cfg, LiveStatus(), LOG, stop_event=external, interval=0.05)
        w.start()
        w.stop()
        self.assertFalse(external.is_set())
        # 外部 stop 置位后监听线程自行退出
        external.set()
        w2 = LibraryWatcher(self.cfg, LiveStatus(), LOG, stop_event=external, interval=0.05)
        w2.start()
        self.assertTrue(self._wait(lambda: not w2._thread.is_alive(), timeout=2.0))
        w2.stop()


class TestIdleWait(unittest.TestCase):
    def test_trigger_wakes_wait_and_is_consumed(self):
        stop = threading.Event()
        trigger = threading.Event()
        trigger.set()
        t0 = time.monotonic()
        self.assertTrue(_idle_wait(stop, trigger, 30.0, LOG))
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertFalse(trigger.is_set())

    def test_long_wait_without_trigger_times_out(self):
        stop = threading.Event()
        self.assertTrue(_idle_wait(stop, threading.Event(), 0.05, LOG))

    def test_stop_returns_false(self):
        stop = threading.Event()

        def _set():
            time.sleep(0.05)
            stop.set()

        threading.Thread(target=_set, daemon=True).start()
        self.assertFalse(_idle_wait(stop, threading.Event(), 30.0, LOG))


if __name__ == "__main__":
    unittest.main()
