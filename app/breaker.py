"""字幕源熔断器：连续失败达到阈值后冻结一段时间，避免反复调用故障源。

伪射手（assrt）默认：连续失败 3 次 → 冻结 24 小时（持久化在 SQLite provider_state 表，
重启/下一轮同步仍然生效）；调用成功（包括正常返回无结果）会清零连续失败次数。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from .models import ProviderFrozenError
from .state import State

ASSRT_PROVIDER = "assrt"
ASSRT_DISPLAY_NAME = "伪射手"
ASSRT_FAILURE_THRESHOLD = 3
ASSRT_FREEZE_SECONDS = 24 * 3600.0


def format_duration_zh(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


class ProviderBreaker:
    def __init__(
        self,
        provider: str,
        *,
        display_name: Optional[str] = None,
        state: Optional[State] = None,
        logger: Optional[logging.Logger] = None,
        threshold: int = ASSRT_FAILURE_THRESHOLD,
        freeze_seconds: float = ASSRT_FREEZE_SECONDS,
        now_fn: Callable[[], float] = time.time,
    ):
        self.provider = provider
        self.display_name = display_name or provider
        self.state = state
        self.logger = logger or logging.getLogger(__name__)
        self.threshold = max(1, int(threshold))
        self.freeze_seconds = float(freeze_seconds)
        self._now = now_fn
        self._lock = threading.RLock()
        # 没有 State（伪造/测试/DRY-RUN）时的内存状态
        self._mem_failures = 0
        self._mem_frozen_until = 0.0
        self._mem_last_error = ""

    def _read(self) -> dict:
        if self.state is not None:
            return self.state.get_provider_state(self.provider)
        return {
            "consecutive_failures": self._mem_failures,
            "frozen_until": self._mem_frozen_until,
            "last_error": self._mem_last_error,
        }

    def status(self) -> dict:
        with self._lock:
            data = self._read()
            now = self._now()
            frozen_until = float(data.get("frozen_until") or 0.0)
            return {
                "provider": self.provider,
                "failures": int(data.get("consecutive_failures") or 0),
                "frozen": frozen_until > now,
                "frozen_until": frozen_until,
                "remaining_s": max(0.0, frozen_until - now),
                "last_error": str(data.get("last_error") or ""),
            }

    def frozen_reason(self) -> Optional[str]:
        st = self.status()
        if not st["frozen"]:
            return None
        until = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st["frozen_until"]))
        err = st["last_error"] or "未知错误"
        return (
            f"连续失败 {st['failures']} 次，已冻结至 {until}"
            f"（剩余 {format_duration_zh(st['remaining_s'])}；最近错误: {err}）"
        )

    def ensure_available(self) -> None:
        reason = self.frozen_reason()
        if reason:
            raise ProviderFrozenError(f"{self.display_name}已临时冻结：{reason}")

    def record_success(self) -> None:
        with self._lock:
            prev = self._read()
            if int(prev.get("consecutive_failures") or 0) == 0 and float(prev.get("frozen_until") or 0.0) == 0.0:
                return
            now = self._now()
            if self.state is not None:
                self.state.record_provider_success(self.provider, now)
            else:
                self._mem_failures = 0
                self._mem_frozen_until = 0.0
                self._mem_last_error = ""

    def record_failure(self, error: object) -> dict:
        with self._lock:
            prev = self._read()
            prev_frozen_until = float(prev.get("frozen_until") or 0.0)
            now = self._now()
            msg = str(error or "未知错误")[:500]
            if self.state is not None:
                data = self.state.record_provider_failure(
                    self.provider, now, msg,
                    threshold=self.threshold, freeze_seconds=self.freeze_seconds,
                )
                failures = int(data["consecutive_failures"])
                frozen_until = float(data["frozen_until"])
            else:
                self._mem_failures += 1
                self._mem_last_error = msg
                if self._mem_failures >= self.threshold:
                    self._mem_frozen_until = now + self.freeze_seconds
                failures = self._mem_failures
                frozen_until = self._mem_frozen_until
            newly_frozen = frozen_until > now and frozen_until != prev_frozen_until
            if newly_frozen:
                until_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(frozen_until))
                self.logger.warning(
                    "%s连续失败 %d 次，已临时冻结 %.1f 小时（至 %s）：%s",
                    self.display_name, failures, self.freeze_seconds / 3600.0, until_text, msg,
                )
            return {"failures": failures, "frozen_until": frozen_until, "frozen": frozen_until > now}


def assrt_breaker(
    state: Optional[State], logger: Optional[logging.Logger] = None,
    *, now_fn: Callable[[], float] = time.time,
) -> ProviderBreaker:
    return ProviderBreaker(
        ASSRT_PROVIDER,
        display_name=ASSRT_DISPLAY_NAME,
        state=state,
        logger=logger,
        threshold=ASSRT_FAILURE_THRESHOLD,
        freeze_seconds=ASSRT_FREEZE_SECONDS,
        now_fn=now_fn,
    )
