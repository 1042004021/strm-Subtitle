"""测试辅助：本地假 HTTP 服务、SRT 生成等。"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlparse


class FakeHttpServer:
    """线程化的本地 HTTP 服务，handler(req) -> (status, headers, payload)。

    req 包含: method, path, query(list[(k,v)]), params(dict), headers(小写), body, raw_path
    payload 为 dict/list 时自动 JSON 编码；str 自动 UTF-8；bytes 原样返回。
    """

    def __init__(self, handler: Callable[[dict], tuple[int, Optional[dict], Any]]):
        self._handler = handler
        self.requests: list[dict] = []
        outer = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _dispatch(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                parsed = urlparse(self.path)
                pairs = parse_qsl(parsed.query, keep_blank_values=True)
                req = {
                    "method": self.command,
                    "path": parsed.path,
                    "query": pairs,
                    "params": dict(pairs),
                    "raw_query": parsed.query,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                    "raw_path": self.path,
                }
                outer.requests.append(req)
                try:
                    status, headers, payload = outer._handler(req)
                except Exception as e:  # pragma: no cover - 测试辅助
                    status, headers, payload = 500, {}, f"handler error: {e!r}".encode()
                if isinstance(payload, (dict, list)):
                    payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    headers = {"Content-Type": "application/json; charset=utf-8", **(headers or {})}
                elif isinstance(payload, str):
                    payload = payload.encode("utf-8")
                elif payload is None:
                    payload = b""
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, str(v))
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)

            do_GET = _dispatch
            do_POST = _dispatch

            def log_message(self, *args):  # noqa: A003
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self) -> None:
        if getattr(self, "_stopped", False):
            return
        self._stopped = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)

    def __enter__(self) -> "FakeHttpServer":
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def requests_for(self, path: str, method: Optional[str] = None) -> list[dict]:
        return [
            r for r in self.requests
            if r["path"] == path and (method is None or r["method"] == method)
        ]


def make_srt(lines: list[str] | None = None, *, encoding: str = "utf-8") -> bytes:
    """生成一段合法的 SRT 字幕字节。"""
    lines = lines or ["你好，世界", "这是测试字幕"]
    chunks = []
    for i, text in enumerate(lines, 1):
        chunks.append(f"{i}\n00:00:0{i},000 --> 00:00:0{i},900\n{text}\n")
    return "\n".join(chunks).encode(encoding)


def xunlei_row(
    *,
    name: str = "Movie.chs.srt",
    simple_name: str = "简体[SRT]电影",
    url: str,
    ext: str = "srt",
    languages: Optional[list[str]] = None,
    duration: Optional[int] = 7_200_000,
    cid: str = "CID1",
) -> dict:
    return {
        "gcid": cid,
        "cid": cid,
        "url": url,
        "ext": ext,
        "name": name,
        "simple_name": simple_name,
        "duration": duration,
        "languages": languages if languages is not None else ["简体"],
        "source": 0,
        "score": 0,
        "fingerprintf_score": 0,
        "mt": 5,
    }
