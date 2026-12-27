"""压缩包解压：ZIP 用标准库，RAR / 7z 调用 7z 或 bsdtar 命令。"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import tempfile
import zipfile

from .models import DownloadError

MAX_MEMBER_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024
MAX_MEMBERS = 300
_EXTERNAL_TIMEOUT = 90


def detect_archive_kind(data: bytes) -> str | None:
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "zip"
    if data.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if data.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    return None


def _fix_zip_name(info: zipfile.ZipInfo) -> str:
    """修正无 UTF-8 标记的 ZIP 中文文件名（Windows 压缩包通常是 GBK）。"""
    name = info.filename
    if not (info.flag_bits & 0x800):
        try:
            raw = name.encode("cp437")
        except UnicodeEncodeError:
            return name
        for enc in ("utf-8", "gb18030"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
    return name


def _extract_zip(data: bytes) -> list[tuple[str, bytes]]:
    if len(data) > MAX_TOTAL_BYTES:
        raise DownloadError("压缩包过大")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise DownloadError(f"ZIP 解压失败: {e}") from e
    out: list[tuple[str, bytes]] = []
    total = 0
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_MEMBERS:
            raise DownloadError(f"压缩包文件数过多（>{MAX_MEMBERS}）")
        for info in infos:
            name = _fix_zip_name(info).replace("\\", "/")
            parts = name.split("/")
            if "__MACOSX" in parts:
                continue
            base = os.path.basename(name)
            if not base or base.startswith("."):
                continue
            try:
                with zf.open(info) as fp:
                    content = fp.read(MAX_MEMBER_BYTES + 1)
            except (RuntimeError, zipfile.BadZipFile, OSError, NotImplementedError, ValueError):
                # 加密 / 不支持的压缩算法：跳过该文件
                continue
            if len(content) > MAX_MEMBER_BYTES:
                continue
            total += len(content)
            if total > MAX_TOTAL_BYTES:
                raise DownloadError("压缩包解压总大小超过限制")
            out.append((name, content))
    if not out:
        raise DownloadError("压缩包为空或无法解压")
    return out


def _available_extractors() -> list[tuple[str, str]]:
    tools: list[tuple[str, str]] = []
    for name in ("7z", "7zz"):
        path = shutil.which(name)
        if path:
            tools.append(("7z", path))
            break
    bsdtar = shutil.which("bsdtar")
    if bsdtar:
        tools.append(("bsdtar", bsdtar))
    return tools


def _extract_external(data: bytes, kind: str, filename: str) -> list[tuple[str, bytes]]:
    if len(data) > MAX_TOTAL_BYTES:
        raise DownloadError("压缩包过大")
    tools = _available_extractors()
    if not tools:
        raise DownloadError(
            "解压 RAR/7z 字幕包需要 7z 或 bsdtar 命令（Docker 镜像已内置 p7zip-full 与 libarchive-tools）"
        )
    last_err = ""
    for tool_kind, exe in tools:
        with tempfile.TemporaryDirectory(prefix="emsub-arch-") as td:
            arc = os.path.join(td, "archive." + kind)
            outdir = os.path.join(td, "out")
            os.makedirs(outdir)
            try:
                with open(arc, "wb") as f:
                    f.write(data)
                if tool_kind == "7z":
                    cmd = [exe, "x", "-y", "-bd", f"-o{outdir}", arc]
                else:
                    cmd = [exe, "-xf", arc, "-C", outdir, "--no-same-owner", "--no-same-permissions"]
                res = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=_EXTERNAL_TIMEOUT,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as e:
                last_err = f"{tool_kind}: {e}"
                continue
            if res.returncode != 0:
                msg = res.stdout.decode("utf-8", "replace").strip().splitlines()
                last_err = f"{tool_kind}: {' | '.join(msg[-2:]) if msg else 'exit ' + str(res.returncode)}"
                continue
            out = _collect_extracted(outdir)
            if out:
                return out
            last_err = f"{tool_kind}: 压缩包为空或无可读文件"
    raise DownloadError(f"解压 {kind.upper()} 字幕包失败（{last_err or '未知原因'}）")


def _collect_extracted(outdir: str) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    real_out = os.path.realpath(outdir)
    total = 0
    count = 0
    for root, dirs, files in os.walk(outdir):
        dirs[:] = [d for d in dirs if d != "__MACOSX" and not d.startswith(".")]
        for fn in files:
            if fn.startswith("."):
                continue
            full = os.path.join(root, fn)
            real = os.path.realpath(full)
            if not (real == real_out or real.startswith(real_out + os.sep)):
                continue
            if not os.path.isfile(real):
                continue
            count += 1
            if count > MAX_MEMBERS:
                raise DownloadError(f"压缩包文件数过多（>{MAX_MEMBERS}）")
            try:
                size = os.path.getsize(real)
                if size > MAX_MEMBER_BYTES:
                    continue
                with open(real, "rb") as f:
                    content = f.read(MAX_MEMBER_BYTES + 1)
            except OSError:
                continue
            if len(content) > MAX_MEMBER_BYTES:
                continue
            total += len(content)
            if total > MAX_TOTAL_BYTES:
                raise DownloadError("压缩包解压总大小超过限制")
            rel = os.path.relpath(real, real_out).replace(os.sep, "/")
            out.append((rel, content))
    return out


def extract_archive(data: bytes, filename: str = "") -> list[tuple[str, bytes]]:
    """解压压缩包，返回 [(相对路径, 内容字节)]。不支持的格式抛 DownloadError。"""
    kind = detect_archive_kind(data)
    if kind is None:
        raise DownloadError("不是可识别的压缩包格式")
    if kind == "zip":
        return _extract_zip(data)
    return _extract_external(data, kind, filename)
