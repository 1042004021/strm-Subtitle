"""伪射手熔断冻结（连续失败 3 次冻结 24 小时）与中文简繁互为替代相关测试。"""
from __future__ import annotations

import logging
import tempfile
import time
import unittest
from pathlib import Path

from app import manual
from app.breaker import ASSRT_FREEZE_SECONDS, ASSRT_FAILURE_THRESHOLD, assrt_breaker
from app.config import Config
from app.engine import SyncEngine
from app.http import HttpClient
from app.models import (
    MediaItem,
    ProviderFrozenError,
    SubtitleCandidate,
    SubtitleProviderError,
)
from app.providers import create_providers
from app.providers.assrt import AssrtProvider
from app.settings import SettingsStore
from app.state import State
from tests.helpers import FakeHttpServer

LOG = logging.getLogger("test.assrt_freeze")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False

MOVIE = MediaItem(
    path="/media/movies/Dune (2021)/Dune (2021).strm",
    kind="movie", title="Dune", year=2021,
)


def http_client() -> HttpClient:
    return HttpClient(sleep=lambda s: None, backoff=0)


class TestAssrtBreaker(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="emsub-freeze-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db = str(self.tmp / "state.db")
        self.state = State(self.db).init()
        self.addCleanup(self.state.close)
        self.clock = {"t": 10_000.0}

    def _provider(self, url: str, state=None, clock=None) -> AssrtProvider:
        clock = clock or self.clock
        breaker = assrt_breaker(state if state is not None else self.state, LOG, now_fn=lambda: clock["t"])
        return AssrtProvider(
            "tok-test", http_client(), LOG, api_base=url + "/v1",
            requests_per_minute=0, breaker=breaker,
        )

    def test_freezes_after_three_consecutive_failures_for_24h(self):
        srv = FakeHttpServer(lambda req: (500, {}, "upstream boom"))
        self.addCleanup(srv.stop)
        p = self._provider(srv.url)
        for i in range(ASSRT_FAILURE_THRESHOLD):
            with self.assertRaises(SubtitleProviderError):
                p.search(MOVIE, "zh-cn")
            data = self.state.get_provider_state("assrt")
            self.assertEqual(data["consecutive_failures"], i + 1)
            if i + 1 < ASSRT_FAILURE_THRESHOLD:
                self.assertEqual(data["frozen_until"], 0.0)
        data = self.state.get_provider_state("assrt")
        self.assertAlmostEqual(data["frozen_until"], self.clock["t"] + ASSRT_FREEZE_SECONDS)
        requests_before = len(srv.requests)
        self.assertGreater(requests_before, 0)

        # 冻结期内不再发起 HTTP 请求，直接抛 ProviderFrozenError
        with self.assertRaises(ProviderFrozenError) as ctx:
            p.search(MOVIE, "zh-cn")
        self.assertIn("冻结", str(ctx.exception))
        self.assertEqual(len(srv.requests), requests_before)

        # 重启/新实例/新的一轮仍然读取持久化冻结状态
        p2 = self._provider(srv.url)
        with self.assertRaises(ProviderFrozenError):
            p2.search(MOVIE, "zh-cn")
        with self.assertRaises(ProviderFrozenError):
            p2.download(SubtitleCandidate(provider="assrt", candidate_id="1", language="zh-cn"))
        self.assertEqual(len(srv.requests), requests_before)

        # 1 小时后仍冻结
        self.clock["t"] += 3600
        with self.assertRaises(ProviderFrozenError):
            p.search(MOVIE, "zh-cn")
        self.assertEqual(len(srv.requests), requests_before)

        # 满 24 小时后允许尝试一次；仍失败则立即再次冻结 24 小时
        self.clock["t"] += ASSRT_FREEZE_SECONDS - 3600 + 1
        with self.assertRaises(SubtitleProviderError):
            p.search(MOVIE, "zh-cn")
        self.assertGreater(len(srv.requests), requests_before)
        data = self.state.get_provider_state("assrt")
        self.assertEqual(data["consecutive_failures"], ASSRT_FAILURE_THRESHOLD + 1)
        self.assertAlmostEqual(data["frozen_until"], self.clock["t"] + ASSRT_FREEZE_SECONDS)
        requests_after_probe = len(srv.requests)
        with self.assertRaises(ProviderFrozenError):
            p.search(MOVIE, "zh-cn")
        self.assertEqual(len(srv.requests), requests_after_probe)

    def test_success_resets_failure_count_and_no_result_is_not_failure(self):
        mode = {"status": 500}
        srv = FakeHttpServer(lambda req: (200, {}, {"status": 0, "sub": {"subs": []}}) if mode["status"] == 0 else (500, {}, "boom"))
        self.addCleanup(srv.stop)
        p = self._provider(srv.url)
        # 2 次失败后再成功（空结果也算服务可达）→ 连续失败清零
        for _ in range(2):
            with self.assertRaises(SubtitleProviderError):
                p.search(MOVIE, "zh-cn")
        self.assertEqual(self.state.get_provider_state("assrt")["consecutive_failures"], 2)
        mode["status"] = 0
        self.assertEqual(p.search(MOVIE, "zh-cn"), [])
        data = self.state.get_provider_state("assrt")
        self.assertEqual((data["consecutive_failures"], data["frozen_until"], data["last_error"]), (0, 0.0, ""))

        # 空结果/20900 未找到属于正常响应：重复多次也不会冻结
        mode["status"] = 0
        for _ in range(5):
            self.assertEqual(p.search(MOVIE, "zh-cn"), [])
        self.assertEqual(self.state.get_provider_state("assrt")["consecutive_failures"], 0)
        self.assertIsNone(p.freeze_reason())

    def test_quota_and_auth_failures_count_toward_freeze(self):
        # 配额超限与 Token 无效也算失败；连续 3 次后冻结
        mode = {"kind": "quota"}
        def handler(req):
            if mode["kind"] == "quota":
                return 200, {}, {"status": 30900, "errmsg": "exceed request limits"}
            return 400, {}, {"status": 20001, "errmsg": "invalid token"}
        srv = FakeHttpServer(handler)
        self.addCleanup(srv.stop)
        p = self._provider(srv.url)
        with self.assertRaises(SubtitleProviderError):
            p.search(MOVIE, "zh-cn")
        mode["kind"] = "auth"
        with self.assertRaises(SubtitleProviderError):
            p.search(MOVIE, "zh-cn")
        mode["kind"] = "quota"
        with self.assertRaises(SubtitleProviderError):
            p.search(MOVIE, "zh-cn")
        data = self.state.get_provider_state("assrt")
        self.assertEqual(data["consecutive_failures"], 3)
        self.assertAlmostEqual(data["frozen_until"], self.clock["t"] + ASSRT_FREEZE_SECONDS)
        self.assertIsNotNone(p.freeze_reason())

    def test_memory_breaker_without_state(self):
        # 没有 State（DRY-RUN / 测试直连）时在内存中熔断
        clock = {"t": 1000.0}
        breaker = assrt_breaker(None, LOG, now_fn=lambda: clock["t"])
        for _ in range(3):
            breaker.record_failure("network down")
        self.assertIsNotNone(breaker.frozen_reason())
        with self.assertRaises(ProviderFrozenError):
            breaker.ensure_available()
        clock["t"] += ASSRT_FREEZE_SECONDS + 1
        self.assertIsNone(breaker.frozen_reason())
        breaker.record_success()
        self.assertEqual(breaker.status()["failures"], 0)


class TestFreezeInEngineAndManual(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="emsub-freeze-engine-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.media = self.tmp / "media"
        self.media.mkdir(parents=True)
        self.db = str(self.tmp / "state.db")
        # 与 manual.search_item 内部默认 time.time 一致
        self.clock = {"t": time.time()}

    def _write(self, name: str) -> Path:
        p = self.media / "movies" / f"{name} (2020)" / f"{name} (2020).mkv"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        return p

    def test_engine_stops_calling_assrt_after_freeze_and_persists(self):
        files = [self._write(f"M{i}") for i in range(1, 5)]
        xl = FakeHttpServer(lambda req: (200, {}, {"code": 0, "data": []}))
        ar = FakeHttpServer(lambda req: (500, {}, "assrt down"))
        self.addCleanup(xl.stop)
        self.addCleanup(ar.stop)
        cfg = Config.from_env({
            "MEDIA_PATHS": str(self.media),
            "SUBTITLE_LANGS": "zh-cn",
            "SUBTITLE_PROVIDERS": "xunlei,assrt",
            "XUNLEI_API_URL": xl.url + "/oracle/subtitle",
            "ASSRT_TOKEN": "tok-test",
            "ASSRT_API_BASE": ar.url + "/v1",
            "ASSRT_REQUESTS_PER_MINUTE": "6000",
            "DB_PATH": self.db,
        })
        st = State(self.db).init()
        now_fn = lambda: self.clock["t"]
        http = http_client()
        providers = create_providers(cfg, http, LOG, state=st, now_fn=now_fn)
        engine = SyncEngine(cfg, providers, None, st, LOG, now_fn=now_fn)
        stats = engine.run()
        # 前 3 个条目各失败 1 次触发冻结；第 3 条触发熔断后本轮立即停用伪射手，
        # 第 4 条不再调用伪射手，但迅雷无结果仍记录 no_result（下轮跳过，不再反复搜）
        self.assertEqual(stats.failed, 3)
        self.assertEqual(stats.no_result, 1)
        self.assertEqual(stats.deferred, 0)
        self.assertEqual(stats.provider_errors, 1)
        assrt_search_before = len(ar.requests_for("/v1/sub/search"))
        self.assertGreater(assrt_search_before, 0)
        data = st.get_provider_state("assrt")
        self.assertEqual(data["consecutive_failures"], 3)
        self.assertAlmostEqual(data["frozen_until"], self.clock["t"] + ASSRT_FREEZE_SECONDS)

        # 下一轮（新 providers/engine）：冻结状态持久化，启动即禁用伪射手，0 次伪射手 HTTP 请求
        providers2 = create_providers(cfg, http, LOG, state=st, now_fn=now_fn)
        engine2 = SyncEngine(cfg, providers2, None, st, LOG, now_fn=now_fn)
        stats2 = engine2.run()
        self.assertEqual(len(ar.requests_for("/v1/sub/search")), assrt_search_before)
        self.assertEqual(stats2.failed, 0)
        # 4 条都已在等待期（前 3 条 failed 30 分钟，第 4 条 no_result 24 小时），直接跳过
        self.assertEqual((stats2.retry_later, stats2.deferred), (4, 0))
        self.assertEqual(stats2.provider_errors, 1)

        # 冻结期内手动搜索：伪射手直接报冻结错误且不发 HTTP 请求（迅雷仍可用）
        res = manual.search_item(cfg, LOG, str(files[0]), "zh-cn")
        self.assertTrue(res["ok"])
        self.assertEqual(res["candidates"], [])
        self.assertTrue(any("冻结" in e["message"] for e in res["errors"]), res["errors"])
        self.assertEqual(len(ar.requests_for("/v1/sub/search")), assrt_search_before)

        # 冻结到期后自动恢复调用；成功一次清零失败并解除冻结
        self.clock["t"] += ASSRT_FREEZE_SECONDS + 1
        ok_ar = FakeHttpServer(lambda req: (200, {}, {"status": 0, "sub": {"subs": []}}))
        self.addCleanup(ok_ar.stop)
        cfg2 = Config.from_env({
            "MEDIA_PATHS": str(self.media), "SUBTITLE_LANGS": "zh-cn",
            "SUBTITLE_PROVIDERS": "assrt", "ASSRT_TOKEN": "tok-test",
            "ASSRT_API_BASE": ok_ar.url + "/v1", "ASSRT_REQUESTS_PER_MINUTE": "6000",
            "DB_PATH": self.db,
        })
        providers3 = create_providers(cfg2, http, LOG, state=st, now_fn=now_fn)
        engine3 = SyncEngine(cfg2, providers3, None, st, LOG, now_fn=now_fn)
        engine3.run()
        data = st.get_provider_state("assrt")
        self.assertEqual((data["consecutive_failures"], data["frozen_until"]), (0, 0.0))
        st.close()

    def test_settings_assrt_change_clears_freeze(self):
        st = State(self.db).init()
        now = self.clock["t"]
        for _ in range(3):
            st.record_provider_failure("assrt", now, "boom", threshold=3, freeze_seconds=ASSRT_FREEZE_SECONDS)
        self.assertGreater(st.get_provider_state("assrt")["frozen_until"], now)
        st.close()
        base = Config.from_env({"MEDIA_PATHS": str(self.media), "DB_PATH": self.db})
        store = SettingsStore(self.db, base, LOG)
        payload = {"media_paths": [str(self.media)], "primary_provider": "xunlei", "backup_provider": "assrt",
                   "assrt_token": "new-token"}
        saved = store.update(payload)
        self.assertTrue(saved["assrt_token_set"])
        st2 = State(self.db).init()
        data = st2.get_provider_state("assrt")
        self.assertEqual((data["consecutive_failures"], data["frozen_until"]), (0, 0.0))
        st2.close()


if __name__ == "__main__":
    unittest.main()
