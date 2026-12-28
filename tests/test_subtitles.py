"""字幕内容处理 / 压缩包 / HTTP 客户端测试。"""
from __future__ import annotations

import gzip
import io
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.archives import detect_archive_kind, extract_archive
from app.http import HttpClient, HttpError
from app.models import DownloadError
from app.subtitles import prepare_subtitle, prepare_subtitle_ex, resolve_ext, _zip_name
from tests.helpers import FakeHttpServer, make_srt


class TestPrepareSubtitle(unittest.TestCase):
    def test_srt_utf8_bom(self):
        raw = b"\xef\xbb\xbf" + make_srt(["你好世界"])
        out = prepare_subtitle(raw, "srt")
        self.assertTrue(out.startswith(b"1\n00:00:01,000 --> "))
        self.assertIn("你好世界".encode("utf-8"), out)
        self.assertNotIn(b"\xef\xbb\xbf", out)

    def test_srt_gbk_to_utf8(self):
        raw = make_srt(["中文字幕测试", "这是第二行"], encoding="gbk")
        out = prepare_subtitle(raw, "srt")
        self.assertIn("中文字幕测试".encode("utf-8"), out)
        self.assertIn("这是第二行".encode("utf-8"), out)

    def test_srt_gbk_with_html_font(self):
        raw = make_srt(['<font color="#4096d1">时代华纳电影公司</font>'], encoding="gbk")
        out = prepare_subtitle(raw, "srt")
        self.assertIn("时代华纳电影公司".encode("utf-8"), out)

    def test_srt_utf16_bom(self):
        text = make_srt(["你好世界"]).decode("utf-8")
        samples = [
            text.encode("utf-16"),                           # LE + BOM
            b"\xfe\xff" + text.encode("utf-16-be"),         # BE + BOM
            b"\xff\xfe" + text.encode("utf-16-le") + b"\x00",  # 奇数长度（末尾多一个字节）
        ]
        for raw in samples:
            with self.subTest(head=raw[:2], length=len(raw)):
                out = prepare_subtitle(raw, "srt")
                self.assertIn("你好世界".encode("utf-8"), out)

    def test_gzip_wrapped(self):
        raw = gzip.compress(make_srt(["压缩字幕"]))
        out = prepare_subtitle(raw, "srt")
        self.assertIn("压缩字幕".encode("utf-8"), out)

    def test_zip_single_subtitle(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("sub/电影.chs.srt", make_srt(["压缩包字幕"]))
            zf.writestr("sub/说明.txt", "readme")
        out = prepare_subtitle(buf.getvalue(), "srt")
        self.assertIn("压缩包字幕".encode("utf-8"), out)

    def test_zip_multiple_rejected(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a.srt", make_srt(["A"]))
            zf.writestr("b.srt", make_srt(["B"]))
        with self.assertRaises(DownloadError):
            prepare_subtitle(buf.getvalue(), "srt")

    def test_invalid_content(self):
        bad_samples = [
            b"<html><body>403 Forbidden</body></html>",
            b"<!DOCTYPE html><html></html>",
            b'{"code": 400, "message": "not found"}',
            b"",
            b"short",
            make_srt(["没有时间轴"]).replace(b"-->", b"->"),
        ]
        for raw in bad_samples:
            with self.subTest(raw=raw[:20]):
                with self.assertRaises(DownloadError):
                    prepare_subtitle(raw, "srt")

    def test_ass_validation(self):
        ass = ("[Script Info]\nTitle: test\n\n[Events]\n"
               "Dialogue: 0,0:00:01.00,0:00:02.00,Default,0,0,0,,你好\n").encode("utf-8")
        out = prepare_subtitle(ass, "ass")
        self.assertIn("Dialogue:".encode(), out)
        # 内容实际是 SRT 时按实际格式识别，不再因为声明 ext=ass 就误拒
        data, actual = prepare_subtitle_ex(make_srt(["这是 srt 不是 ass"]), "ass")
        self.assertEqual(actual, "srt")
        self.assertIn(b"-->", data)
        with self.assertRaises(DownloadError):
            prepare_subtitle(b"this is definitely not a subtitle", "ass")

    def test_ass_content_mislabeled_as_srt(self):
        ass = ("[Script Info]\nTitle: test\n\n[Events]\n"
               "Dialogue: 0,0:00:01.00,0:00:02.00,Default,0,0,0,,你好\n").encode("utf-8-sig")
        data, actual = prepare_subtitle_ex(ass, "srt")
        self.assertEqual(actual, "ass")
        out = data.decode("utf-8")
        self.assertIn("[Script Info]", out)
        self.assertIn("Dialogue:", out)

    def test_ass_trailing_nul_padding(self):
        ass = ("[Script Info]\nTitle: test\n\n[Events]\n"
               "Dialogue: 0,0:00:01.00,0:00:02.00,Default,0,0,0,,你好\n").encode("utf-8")
        for suffix in (b"\x00" * 600, b"\x00" * 600 + b"\n"):
            with self.subTest(suffix=suffix[-1:]):
                data, actual = prepare_subtitle_ex(ass + suffix, "ass")
                self.assertEqual(actual, "ass")
                self.assertNotIn(b"\x00", data)
                self.assertIn("你好".encode("utf-8"), data)
        with self.assertRaises(DownloadError):
            prepare_subtitle_ex(ass.replace("你好".encode("utf-8"), "你\x00好".encode("utf-8")), "ass")

    def test_srt_single_dash_timeline_normalized(self):
        raw = "1\r\n00:00:09,163-00:00:13,518\r\n不要问什么\r\n".encode("utf-8-sig")
        out = prepare_subtitle(raw, "srt")
        text = out.decode("utf-8")
        self.assertIn("00:00:09,163 --> 00:00:13,518", text)
        self.assertIn("不要问什么", text)

    def test_utf16_without_bom_and_corrupt_prefix(self):
        ssa = ("[Script Info]\nTitle: test\n\n[Events]\n"
               "Dialogue: Marked=0,0:00:01.00,0:00:02.00,Default,,0,0,0,,你好世界\n").encode("utf-16-le")
        # 部分迅雷字幕 BOM 被替换成了两个 UTF-8 替换字符，后面正文仍是 UTF-16LE
        data, actual = prepare_subtitle_ex(b"\xef\xbf\xbd\xef\xbf\xbd" + ssa, "ssa")
        self.assertIn(actual, ("ssa", "ass"))
        self.assertIn("你好世界".encode("utf-8"), data)
        # 无 BOM 的 UTF-16LE SRT
        srt = make_srt(["无 BOM 的 UTF16 字幕"]).decode("utf-8").encode("utf-16-le")
        out = prepare_subtitle(srt, "srt")
        self.assertIn("无 BOM 的 UTF16 字幕".encode("utf-8"), out)

    def test_dialogue_with_html_should_reject_html_top(self):
        with self.assertRaises(DownloadError):
            prepare_subtitle(b"<html><body>1\n00:00:01,000 --> 00:00:02,000\nhi</body></html>", "srt")

    def test_resolve_ext(self):
        self.assertEqual(resolve_ext("srt", "ass", "x.srt"), "ass")
        self.assertEqual(resolve_ext("srt", "", "x.ASS"), "ass")
        self.assertEqual(resolve_ext("ass", "", "x.unknown"), "ass")
        self.assertEqual(resolve_ext("exe", "", "x.exe"), "srt")
        self.assertEqual(resolve_ext("", "", ""), "srt")

    def test_zip_name_gbk_fix(self):
        info = zipfile.ZipInfo("Movie.chs.srt")
        info.filename = "电影.chs.srt".encode("gbk").decode("cp437")
        info.flag_bits = 0
        self.assertEqual(_zip_name(info), "电影.chs.srt")


class TestArchives(unittest.TestCase):
    def test_zip_extract_and_chinese_names(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Show.S01E02/", "")
            zf.writestr("Show.S01E02/Show.S01E02.chs.srt", make_srt(["第2集"]))
            zf.writestr("Show.S01E02/Show.S01E02.cht.srt", make_srt(["第2集繁"]))
            zf.writestr("__MACOSX/._foo.srt", b"junk")
        data = buf.getvalue()
        self.assertEqual(detect_archive_kind(data), "zip")
        files = extract_archive(data)
        names = [n for n, _ in files]
        self.assertIn("Show.S01E02/Show.S01E02.chs.srt", names)
        self.assertIn("Show.S01E02/Show.S01E02.cht.srt", names)
        self.assertNotIn("__MACOSX/._foo.srt", names)
        self.assertEqual(len(files), 2)

    def test_zip_bomb_member_skipped(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("big.srt", b"A" * (21 * 1024 * 1024))
            zf.writestr("ok.srt", make_srt(["ok"]))
        files = extract_archive(buf.getvalue())
        self.assertEqual([n for n, _ in files], ["ok.srt"])

    def test_corrupt_or_unknown(self):
        with self.assertRaises(DownloadError):
            extract_archive(b"not an archive")
        with self.assertRaises(DownloadError):
            extract_archive(b"PK\x03\x04" + b"garbage" * 10)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("readme.txt", "no subtitles")
        self.assertEqual([n for n, _ in extract_archive(buf.getvalue())], ["readme.txt"])  # 由上层按扩展名过滤


class TestHttpClient(unittest.TestCase):
    def test_get_params_sorted_and_json(self):
        def handler(req):
            self.assertEqual(req["raw_query"], "a=1&b=x%20y")
            self.assertEqual(req["headers"].get("x-test"), "yes")
            return 200, {}, {"items": [1, 2]}
        with FakeHttpServer(handler) as srv:
            client = HttpClient(sleep=lambda s: None)
            resp = client.request("GET", srv.url + "/api", params={"b": "x y", "a": "1", "skip": None}, headers={"X-Test": "yes"})
            self.assertEqual(resp.json(), {"items": [1, 2]})

    def test_retry_on_503_then_success(self):
        calls = {"n": 0}

        def handler(req):
            calls["n"] += 1
            if calls["n"] < 3:
                return 503, {}, "busy"
            return 200, {}, "ok"
        with FakeHttpServer(handler) as srv:
            client = HttpClient(sleep=lambda s: None, backoff=0)
            resp = client.request("GET", srv.url + "/x", retries=2)
            self.assertEqual(resp.body, b"ok")
            self.assertEqual(calls["n"], 3)

    def test_no_retry_on_404(self):
        calls = {"n": 0}

        def handler(req):
            calls["n"] += 1
            return 404, {}, {"error": "nope"}
        with FakeHttpServer(handler) as srv:
            client = HttpClient(sleep=lambda s: None, backoff=0)
            with self.assertRaises(HttpError) as ctx:
                client.request("GET", srv.url + "/x", retries=3)
            self.assertEqual(ctx.exception.status, 404)
            self.assertEqual(calls["n"], 1)
            self.assertEqual(ctx.exception.body, b'{"error": "nope"}')

    def test_gzip_content_encoding_and_raw_gzip(self):
        payload = make_srt(["gzip 字幕"])

        def handler(req):
            if req["path"] == "/enc":
                return 200, {"Content-Encoding": "gzip"}, gzip.compress(payload)
            return 200, {}, gzip.compress(payload)
        with FakeHttpServer(handler) as srv:
            client = HttpClient()
            self.assertEqual(client.request("GET", srv.url + "/enc").body, payload)
            self.assertEqual(client.request("GET", srv.url + "/raw").body, payload)

    def test_json_body_post(self):
        def handler(req):
            self.assertEqual(req["method"], "POST")
            self.assertIn(b'"file_id": 1', req["body"])
            return 200, {}, {"ok": True}
        with FakeHttpServer(handler) as srv:
            client = HttpClient()
            resp = client.request("POST", srv.url + "/p", json_body={"file_id": 1})
            self.assertTrue(resp.json()["ok"])


if __name__ == "__main__":
    unittest.main()
