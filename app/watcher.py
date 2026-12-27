"""新片入库监听（无人值守）：轮询 MEDIA_PATHS 下的媒体文件集合变化，发现新增/删除媒体文件立即触发同步。

- 只关心“媒体文件集合”（视频 + .strm）的增删：程序自己写入的 .srt/.ass 等字幕文件不会触发同步，避免死循环
- 发现变化后会等下一轮检查确认稳定（防复制/批量入库时抖动），再调用 status.trigger_event 唤醒常驻循环立刻同步
- 目录看起来没有变化（例如网络/FUSE 挂载不更新目录信息）时，仍由 SCAN_INTERVAL_MINUTES 的定时全量同步兜底
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Iterable, Optional

from . import scanner
from .config import Config
from .web import LiveStatus

# 批量入库持续变化时，最长等待多久也强制触发一次同步（秒）
_MAX_DEFER_SECONDS = 60.0


class LibraryWatcher:
    def __init__(
        self,
        cfg: Config,
        status: LiveStatus,
        logger: logging.Logger,
        *,
        stop_event: Optional[threading.Event] = None,
        interval: Optional[float] = None,
    ):
        self.cfg = cfg
        self.status = status
        self.logger = logger
        self.interval = float(interval if interval is not None else cfg.watch_interval_seconds)
        # 独立停止事件：stop() 只停监听线程自身，避免误触发外部（主循环）的 stop_event
        self._stop = threading.Event()
        self._external_stop = stop_event
        self._thread: Optional[threading.Thread] = None
        self._paths = [os.path.abspath(os.path.expanduser(p)) for p in cfg.media_paths]
        self._known: set[str] = set()

    def _scan(self) -> set[str]:
        files: set[str] = set()
        for root in self._paths:
            if not os.path.isdir(root):
                continue
            try:
                files.update(scanner.scan_media_dir(root, skip_sample_files=self.cfg.skip_sample_files))
            except OSError as e:
                self.logger.debug("新片监听扫描目录失败 %s: %s", root, e)
        return files

    @property
    def known_media(self) -> set[str]:
        return set(self._known)

    def start(self) -> None:
        # 同步建立基线后再启动后台线程，避免启动竞态
        self._known = self._scan()
        self._thread = threading.Thread(target=self._run, name="library-watcher", daemon=True)
        self._thread.start()
        self.logger.info(
            "新片入库监听已启动: 每 %g 秒检查媒体文件变化（%s，当前 %d 个媒体文件）",
            self.interval, "; ".join(self._paths) or "-", len(self._known),
        )

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _fire(self, description: str) -> None:
        self.logger.info("检测到媒体库变化（%s），触发同步", description)
        try:
            self.status.watch_event(description)
        except Exception:
            pass
        self.status.trigger_event.set()

    def _run(self) -> None:
        pending = False
        pending_since = 0.0
        last_change_at = 0.0
        desc = ""
        while not self._stop.wait(self.interval):
            if self._external_stop is not None and self._external_stop.is_set():
                break
            try:
                current = self._scan()
            except Exception as e:  # 监听失败不影响主循环
                self.logger.debug("新片监听检查失败: %s", e)
                continue
            added = current - self._known
            removed = self._known - current
            self._known = current
            now = time.monotonic()
            if added or removed:
                if not pending:
                    pending = True
                    pending_since = now
                last_change_at = now
                parts: list[str] = []
                if added:
                    sample = os.path.basename(sorted(added)[0])
                    parts.append(f"新增 {len(added)} 个媒体文件（如 {sample}）")
                if removed:
                    parts.append(f"移除 {len(removed)} 个媒体文件")
                desc = "，".join(parts)
                self.logger.debug("新片监听检测到变化: %s", desc)
                # 批量入库持续变化超过阈值时也强制触发，避免一直等待
                if now - pending_since >= _MAX_DEFER_SECONDS:
                    self._fire(desc)
                    pending = False
                continue
            if pending and (now - last_change_at >= self.interval * 0.5 or now - pending_since >= _MAX_DEFER_SECONDS):
                # 变化后至少安静了一轮检查（或总等待超时），认为新文件已落盘稳定
                self._fire(desc)
                pending = False
