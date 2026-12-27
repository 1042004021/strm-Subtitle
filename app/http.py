"""极简 HTTP 客户端（仅标准库），带重试、超时与统一错误类型。"""
from __future__ import annotations

import gzip
import http.client
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from . import USER_AGENT

MAX_RESPONSE_BYTES = 80 * 1024 * 1024  # 单次响应上限，防止异常大文件撑爆内存
_RETRY_STATUS = {429, 500, 502, 503, 504}


class HttpError(Exception):
    """HTTP 请求失败（status=0 表示网络 / 超时错误）。"""

    def __init__(self, status: int, body: bytes = b"", headers: Optional[dict[str, str]] = None, url: str = "", message: str = ""):
        self.status = status
        self.body = body or b""
        self.headers = headers or {}
        self.url = url
        self.message = message
        super().__init__(self._describe())

    def _describe(self) -> str:
        if self.message:
            return f"HTTP {self.status}: {self.message}" if self.status else self.message
        if self.status:
            return f"HTTP {self.status}"
        return "网络错误"


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        text = self.body.decode("utf-8-sig", errors="replace")
        return json.loads(text)


class HttpClient:
    """基于 urllib 的同步 HTTP 客户端。线程安全性：无共享可变状态，每次请求独立。"""

    def __init__(
        self,
        *,
        timeout: float = 25.0,
        retries: int = 2,
        backoff: float = 1.0,
        user_agent: str = USER_AGENT,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.user_agent = user_agent
        self._sleep = sleep
        self._opener = urllib.request.build_opener()

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        json_body: Any = None,
        retries: Optional[int] = None,
        timeout: Optional[float] = None,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> HttpResponse:
        """发送请求。GET 的 params 会按键名排序（部分 API 要求避免重定向）；None 值自动忽略。"""
        if params:
            clean = [(str(k), str(v)) for k, v in params.items() if v is not None]
            clean.sort(key=lambda kv: kv[0])
            query = urllib.parse.urlencode(clean, quote_via=urllib.parse.quote)
            sep = "&" if "?" in url else "?"
            full_url = f"{url}{sep}{query}" if query else url
        else:
            full_url = url

        req_headers: dict[str, str] = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if headers:
            req_headers.update({k: v for k, v in headers.items() if v is not None})
        data: Optional[bytes] = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        elif method.upper() in ("POST", "PUT", "PATCH"):
            data = b""

        attempts = self.retries if retries is None else max(0, int(retries))
        last_exc: Optional[Exception] = None
        for attempt in range(attempts + 1):
            req = urllib.request.Request(full_url, data=data, headers=req_headers, method=method.upper())
            try:
                with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                    body = resp.read(max_bytes + 1)
                    if len(body) > max_bytes:
                        raise HttpError(resp.status, b"", dict(resp.headers), full_url, f"响应超过 {max_bytes} 字节上限")
                    hdrs = {k.lower(): v for k, v in resp.headers.items()}
                    body = self._decompress(body, hdrs)
                    return HttpResponse(status=resp.status, headers=hdrs, body=body)
            except urllib.error.HTTPError as e:
                status = e.code
                try:
                    err_body = e.read(max_bytes) or b""
                except Exception:
                    err_body = b""
                finally:
                    try:
                        e.close()
                    except Exception:
                        pass
                err_headers = {k.lower(): v for k, v in (e.headers or {}).items()}
                err_body = self._safe_decompress(err_body, err_headers)
                if status in _RETRY_STATUS and attempt < attempts:
                    delay = self._retry_delay(attempt, err_headers)
                    if delay is not None:
                        self._sleep(delay)
                        continue
                raise HttpError(status, err_body, err_headers, full_url) from None
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException, OSError) as e:
                last_exc = e
                if attempt < attempts:
                    self._sleep(self.backoff * (2 ** attempt))
                    continue
                reason = getattr(e, "reason", None) or str(e)
                raise HttpError(0, b"", {}, full_url, f"网络请求失败: {reason}") from e
        raise HttpError(0, b"", {}, full_url, f"网络请求失败: {last_exc}")

    @staticmethod
    def _retry_delay(attempt: int, headers: Mapping[str, str]) -> Optional[float]:
        ra = headers.get("retry-after")
        if ra:
            try:
                return min(max(float(ra), 0.0), 30.0)
            except ValueError:
                pass
        return min(2.0 * (2 ** attempt), 10.0)

    @staticmethod
    def _decompress(body: bytes, headers: Mapping[str, str]) -> bytes:
        enc = (headers.get("content-encoding") or "").lower()
        if "gzip" in enc:
            try:
                return gzip.decompress(body)
            except OSError:
                return body
        if "deflate" in enc:
            try:
                return zlib.decompress(body)
            except zlib.error:
                try:
                    return zlib.decompress(body, -zlib.MAX_WBITS)
                except zlib.error:
                    return body
        # 有些 CDN 下载的字幕本身是 gzip 压缩内容但没有 Content-Encoding
        if body.startswith(b"\x1f\x8b"):
            try:
                return gzip.decompress(body)
            except OSError:
                return body
        return body

    def _safe_decompress(self, body: bytes, headers: Mapping[str, str]) -> bytes:
        try:
            return self._decompress(body, headers)
        except Exception:
            return body
