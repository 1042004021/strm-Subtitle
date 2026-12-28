"""NFO 国内影视识别测试。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.nfo import is_chinese_title, is_domestic_media


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestNfoDomestic(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="emsub-nfo-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_chinese_title(self):
        self.assertTrue(is_chinese_title("相爱穿梭千年"))
        self.assertTrue(is_chinese_title("山河令"))
        self.assertFalse(is_chinese_title("The Big Bang Theory"))
        self.assertFalse(is_chinese_title("仮面ライダー"))
        self.assertFalse(is_chinese_title("무브 투 헤븐"))
        self.assertFalse(is_chinese_title(""))

    def test_movie_country(self):
        for idx, (country, expected) in enumerate([
            ("China", True), ("Hong Kong SAR China", True), ("Taiwan", True),
            ("United States", False), ("", False),
        ]):
            with self.subTest(country=country):
                d = self.root / f"m{idx}" / "Movie (2020)"
                media = d / "Movie (2020).strm"
                write(media, "http://example.invalid/x")
                if country:
                    write(d / "Movie (2020).nfo", f"<movie><title>M</title><country>{country}</country></movie>")
                else:
                    write(d / "Movie (2020).nfo", "<movie><title>M</title></movie>")
                self.assertEqual(is_domestic_media(str(media), "movie"), expected)

        # 没有 NFO 不跳过
        media = self.root / "no_nfo" / "Film (2021)" / "Film (2021).strm"
        write(media, "x")
        self.assertFalse(is_domestic_media(str(media), "movie"))

    def test_series_original_title_and_fallback(self):
        cases = [
            ("cn", "<tvshow><title>山河令</title><originaltitle>山河令</originaltitle></tvshow>", True),
            ("tw", "<tvshow><title>流星花園</title><originaltitle>流星花園</originaltitle></tvshow>", True),
            ("fallback_cn", "<tvshow><title>相爱穿梭千年</title></tvshow>", True),
            ("fallback_en", "<tvshow><title>English Show</title></tvshow>", False),
            ("us", "<tvshow><title>生活大爆炸</title><originaltitle>The Big Bang Theory</originaltitle></tvshow>", False),
            ("jp", "<tvshow><title>假面骑士</title><originaltitle>仮面ライダー</originaltitle></tvshow>", False),
            ("kr", "<tvshow><title>王国</title><originaltitle>킹덤</originaltitle></tvshow>", False),
        ]
        for idx, (name, nfo, expected) in enumerate(cases):
            with self.subTest(name=name):
                show = self.root / f"s{idx}" / "Show (2020)"
                media = show / "Season 1" / "Show.S01E01.strm"
                write(media, "x")
                write(show / "tvshow.nfo", nfo)
                self.assertEqual(is_domestic_media(str(media), "episode"), expected)

        # 没有 tvshow.nfo 不跳过
        media = self.root / "no_nfo" / "Show (2020)" / "Season 1" / "Show.S01E01.strm"
        write(media, "x")
        self.assertFalse(is_domestic_media(str(media), "episode"))

    def test_cache(self):
        show = self.root / "cached" / "Show (2020)"
        media = show / "Season 1" / "Show.S01E01.strm"
        write(media, "x")
        write(show / "tvshow.nfo", "<tvshow><title>中文剧</title><originaltitle>中文剧</originaltitle></tvshow>")
        cache: dict = {}
        self.assertTrue(is_domestic_media(str(media), "episode", cache))
        self.assertTrue(cache)


if __name__ == "__main__":
    unittest.main()
