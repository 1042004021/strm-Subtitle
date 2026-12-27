"""可选的在线接口测试（默认跳过）。

运行方式: RUN_LIVE_TESTS=1 python3 -m unittest tests.test_live -v
伪射手在线测试还需要设置环境变量 ASSRT_TOKEN。
"""
from __future__ import annotations

import logging
import os
import unittest

from app.http import HttpClient
from app.models import MediaItem
from app.providers.assrt import AssrtProvider
from app.providers.xunlei import XunleiProvider

RUN_LIVE = os.environ.get("RUN_LIVE_TESTS") == "1"
LOG = logging.getLogger("test.live")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False


@unittest.skipUnless(RUN_LIVE, "设置 RUN_LIVE_TESTS=1 才运行真实接口测试")
class TestLiveXunlei(unittest.TestCase):
    def test_check_search_download(self):
        p = XunleiProvider(HttpClient(), LOG)
        self.assertIn("可用", p.check())
        item = MediaItem(path="/media/movies/Inception (2010)/Inception (2010).strm", kind="movie", title="Inception", year=2010, duration_ms=8462776)
        cands = p.search(item, "zh-cn")
        self.assertTrue(cands)
        dl = p.download(cands[0])
        self.assertTrue(dl.content)


@unittest.skipUnless(RUN_LIVE and os.environ.get("ASSRT_TOKEN"), "设置 RUN_LIVE_TESTS=1 和 ASSRT_TOKEN 才运行伪射手在线测试")
class TestLiveAssrt(unittest.TestCase):
    def test_check(self):
        p = AssrtProvider(os.environ["ASSRT_TOKEN"], HttpClient(), LOG)
        self.assertIn("可用", p.check())


if __name__ == "__main__":
    unittest.main()
