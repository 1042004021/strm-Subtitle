"""程序入口：配置加载、命令行参数、自检、常驻定时循环。"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from typing import Optional

from . import USER_AGENT, __version__
from .config import Config
from .emby import EmbyClient
from .engine import SyncEngine
from .http import HttpClient
from .models import ConfigError, EmbyError, RunStats
from .providers import SubtitleProvider, create_providers
from .scanner import apply_path_mapping
from .state import State


def setup_logging(level: str, stream=None) -> None:
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="emby-subtitle",
        description="Emby 字幕补全工具：扫描媒体库（含 .strm 文件），查找缺失字幕并从迅雷 / 伪射手下载",
    )
    parser.add_argument("--once", action="store_true", help="运行一轮后退出（覆盖 RUN_ONCE）")
    parser.add_argument("--dry-run", action="store_true", help="只检查缺失并搜索候选，不下载、不写文件、不写状态（覆盖 DRY_RUN）")
    parser.add_argument("--check", action="store_true", help="检查配置、Emby 连接和各字幕源可用性后退出")
    parser.add_argument("--verbose", action="store_true", help="输出 DEBUG 日志")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _close_providers(providers: list[SubtitleProvider]) -> None:
    for p in providers:
        try:
            p.close()
        except Exception:
            pass


def run_sync(cfg: Config, logger: logging.Logger) -> RunStats:
    """执行一轮同步。配置/网络等致命错误向上抛出，由调用方决定退出或等下轮重试。"""
    http = HttpClient(user_agent=USER_AGENT)
    providers = create_providers(cfg, http, logger)
    if not providers:
        raise ConfigError("没有可用的字幕源：请设置 ASSRT_TOKEN（或启用 xunlei 字幕源）")
    emby = EmbyClient(cfg.emby_url, cfg.emby_api_key, http, logger) if cfg.emby_url else None
    state: Optional[State] = None
    if not cfg.dry_run:
        state = State(cfg.db_path).init()
    try:
        engine = SyncEngine(cfg, providers, emby, state, logger)
        stats = engine.run()
        if cfg.dry_run:
            logger.info(
                "本轮 DRY-RUN 结束: 扫描 %d，已有字幕 %d，缺失 %d，可下载 %d，未找到 %d，耗时 %.1fs",
                stats.scanned_items, stats.skipped_existing, stats.missing_items,
                stats.would_download, stats.no_result, stats.duration_s,
            )
        else:
            logger.info("本轮同步结束: %s", stats.summary())
            if state is not None:
                totals = state.totals()
                logger.info("累计记录: 已下载字幕 %d 条，状态条目 %d 个（数据库: %s）", totals["downloads"], totals["attempts"], cfg.db_path)
        return stats
    finally:
        if state is not None:
            state.close()
        _close_providers(providers)


def run_check(cfg: Config, logger: logging.Logger) -> int:
    """自检：配置、数据库、Emby、字幕源。返回 0 全部通过，1 有失败，2 配置错误。"""
    logger.info("开始自检（版本 %s）", __version__)
    try:
        cfg.validate()
    except ConfigError as e:
        logger.error("配置错误: %s", e)
        return 2

    logger.info("字幕源配置: %s（可用: %s）", ",".join(cfg.subtitle_providers) or "无", ",".join(cfg.usable_provider_names()) or "无")
    logger.info("目标语言: %s；每个媒体最多下载 %d 条字幕", ",".join(cfg.subtitle_langs), cfg.max_subs_per_item)
    if cfg.assrt_api_base.lower().startswith("http://"):
        logger.warning("ASSRT_API_BASE 使用 HTTP 明文传输，Token 可能被窃听，建议改用 HTTPS（https://api.assrt.net/v1）")

    failed = False
    if cfg.media_paths:
        for p in cfg.media_paths:
            if os.path.isdir(p):
                logger.info("媒体目录可访问: %s", p)
            else:
                logger.warning("媒体目录不存在或不可访问: %s", p)
    else:
        logger.info("未设置 MEDIA_PATHS: 仅处理 Emby 返回且本机可访问的文件（依赖挂载路径一致或 EMBY_PATH_MAPPING）")

    try:
        st = State(cfg.db_path).init()
        totals = st.totals()
        st.close()
        logger.info("数据库可写: %s（历史下载 %d 条）", cfg.db_path, totals["downloads"])
    except Exception as e:
        logger.error("数据库不可写: %s: %s", cfg.db_path, e)
        failed = True

    http = HttpClient(user_agent=USER_AGENT)

    if cfg.emby_url:
        emby = EmbyClient(cfg.emby_url, cfg.emby_api_key, http, logger)
        try:
            libraries = emby.get_libraries()
            for lib in libraries:
                locations = "; ".join(str(x) for x in (lib.get("Locations") or []))
                logger.info(
                    "Emby 媒体库: %s（ID=%s，类型=%s，路径=%s）",
                    lib.get("Name"), lib.get("ItemId") or lib.get("Id"), lib.get("CollectionType") or "混合", locations or "-",
                )
            records = emby.get_media_items(cfg.emby_libraries)
            movies = sum(1 for r in records if r.kind == "movie")
            episodes = len(records) - movies
            local_exist = sum(1 for r in records if os.path.isfile(apply_path_mapping(r.path, cfg.emby_path_mapping)))
            logger.info("Emby 连接成功: 电影 %d 个，剧集 %d 个；其中 %d 个路径在本机存在", movies, episodes, local_exist)
            if records and local_exist == 0 and not cfg.media_paths:
                logger.warning(
                    "Emby 返回的文件在本机都不存在：请检查媒体卷挂载（容器内路径需与 Emby 一致）或配置 EMBY_PATH_MAPPING（当前: %s）",
                    cfg.emby_path_mapping or "无",
                )
        except EmbyError as e:
            logger.error("Emby 自检失败: %s", e)
            failed = True
    else:
        logger.info("未配置 EMBY_URL: 仅本地扫描 + 文件名解析（无法读取 Emby 内置/外挂字幕语言信息）")

    providers = create_providers(cfg, http, logger)
    if not providers:
        logger.error("没有可用的字幕源")
        failed = True
    for provider in providers:
        try:
            msg = provider.check()
            logger.info("字幕源 %s 检测通过: %s", provider.name, msg)
        except Exception as e:
            logger.error("字幕源 %s 检测失败: %s", provider.name, e)
            failed = True
    _close_providers(providers)

    if failed:
        logger.error("自检未通过，请根据上面的错误检查 .env 配置与网络")
        return 1
    logger.info("自检全部通过")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging("DEBUG" if args.verbose else "INFO")
    logger = logging.getLogger("app")

    try:
        cfg = Config.from_env(os.environ)
    except ConfigError as e:
        logger.error("配置错误: %s", e)
        return 2
    if args.once:
        cfg.run_once = True
    if args.dry_run:
        cfg.dry_run = True
    if args.verbose:
        cfg.log_level = "DEBUG"
    effective_level = "DEBUG" if args.verbose else ("INFO" if args.check else cfg.log_level)
    setup_logging(effective_level)

    if args.check:
        return run_check(cfg, logger)

    try:
        cfg.validate()
    except ConfigError as e:
        logger.error("配置错误: %s", e)
        return 2
    if cfg.assrt_api_base.lower().startswith("http://"):
        logger.warning("ASSRT_API_BASE 使用 HTTP 明文传输，Token 可能被窃听，建议改用 HTTPS（https://api.assrt.net/v1）")

    if cfg.run_once:
        try:
            run_sync(cfg, logger)
            return 0
        except ConfigError as e:
            logger.error("配置错误: %s", e)
            return 2
        except KeyboardInterrupt:
            logger.warning("已中断")
            return 130
        except Exception as e:
            logger.error("同步失败: %s", e)
            logger.debug("异常详情", exc_info=True)
            return 1

    # 常驻模式
    stop = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("收到信号 %s，当前轮结束后退出...", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    logger.info("常驻模式启动: 每 %d 分钟同步一次", cfg.scan_interval_minutes)
    while not stop.is_set():
        started = time.monotonic()
        try:
            run_sync(cfg, logger)
        except ConfigError as e:
            logger.error("配置错误: %s", e)
            return 2
        except KeyboardInterrupt:
            break
        except Exception as e:
            logger.error("本轮同步失败，将在下个周期重试: %s", e)
            logger.debug("异常详情", exc_info=True)
        elapsed = time.monotonic() - started
        wait_s = max(0.0, cfg.scan_interval_minutes * 60.0 - elapsed)
        if stop.wait(wait_s):
            break
    logger.info("已退出")
    return 0
