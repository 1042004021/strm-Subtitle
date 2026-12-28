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
from .settings import SettingsStore
from .state import State
from .watcher import LibraryWatcher
from .web import LiveStatus, start_dashboard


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


def run_sync(cfg: Config, logger: logging.Logger, status: Optional[LiveStatus] = None) -> RunStats:
    """执行一轮同步。配置/网络等致命错误向上抛出，由调用方决定退出或等下轮重试。"""
    http = HttpClient(user_agent=USER_AGENT)
    # 伪射手熔断状态持久化在 SQLite；DRY-RUN 不写状态库，使用内存熔断
    state: Optional[State] = None
    if not cfg.dry_run:
        state = State(cfg.db_path).init()
    providers = create_providers(cfg, http, logger, state=state)
    if not providers:
        if state is not None:
            state.close()
        raise ConfigError("没有可用的字幕源：请设置 ASSRT_TOKEN（或启用 xunlei 字幕源）")
    emby = EmbyClient(cfg.emby_url, cfg.emby_api_key, http, logger) if cfg.emby_url else None
    try:
        engine = SyncEngine(cfg, providers, emby, state, logger, status=status)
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

    logger.info(
        "Web 控制台: %s（%s:%d，%s）",
        "启用" if cfg.web_enabled else "关闭", cfg.web_host, cfg.web_port,
        "Basic Auth 已启用" if cfg.web_password else "未启用登录保护",
    )
    logger.info(
        "新片入库监听: %s",
        f"启用（每 {cfg.watch_interval_seconds} 秒，{'; '.join(cfg.media_paths)}）" if cfg.watch_enabled and cfg.media_paths
        else ("启用但未配置媒体目录" if cfg.watch_enabled else "关闭"),
    )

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
        logger.error("自检未通过，请根据上面的错误检查设置与网络")
        return 1
    logger.info("自检全部通过")
    return 0


def _idle_wait(stop: threading.Event, trigger: threading.Event, seconds: float, logger: logging.Logger) -> bool:
    """常驻模式两轮之间的等待。返回 False 表示收到退出信号，True 表示该开始下一轮（倒计时到、手动触发、新片入库或设置已保存）。"""
    deadline = time.monotonic() + max(0.0, seconds)
    while not stop.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        if trigger.wait(min(remaining, 0.5)):
            trigger.clear()
            logger.info("收到立即同步请求（手动 / 新片入库 / 设置更新），开始下一轮")
            return True
    return False


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging("DEBUG" if args.verbose else "INFO")
    logger = logging.getLogger("app")

    try:
        base_cfg = Config.from_env(os.environ)
    except ConfigError as e:
        logger.error("配置错误: %s", e)
        return 2
    if args.once:
        base_cfg.run_once = True
    if args.dry_run:
        base_cfg.dry_run = True
    if args.verbose:
        base_cfg.log_level = "DEBUG"
    effective_level = "DEBUG" if args.verbose else ("INFO" if args.check else base_cfg.log_level)
    setup_logging(effective_level)

    # 启动阶段不强制要求已配置媒体来源：可在 Web 控制台「设置」页配置并保存到数据库（保存后立即生效）
    try:
        base_cfg.validate(require_source=False)
    except ConfigError as e:
        logger.error("配置错误: %s", e)
        return 2
    store = SettingsStore(base_cfg.db_path, base_cfg, logger)

    if args.check:
        return run_check(store.get(), logger)

    cfg = store.get()
    if not cfg.dry_run:
        try:
            State(cfg.db_path).init().close()
        except Exception as e:
            logger.warning("初始化状态数据库失败: %s", e)
    if cfg.assrt_api_base.lower().startswith("http://"):
        logger.warning("伪射手 API 地址使用 HTTP 明文传输，Token 可能被窃听，建议改用 HTTPS（https://api.assrt.net/v1）")

    # Web 控制台（常驻模式全程运行；--once 模式仅在执行期间临时提供，便于观察进度）
    status = LiveStatus()
    dashboard = start_dashboard(store, status, logger) if cfg.web_enabled else None

    if cfg.run_once:
        try:
            try:
                run_sync(cfg, logger, status=status)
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
        finally:
            if dashboard is not None:
                dashboard.stop()

    # 常驻模式
    stop = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("收到信号 %s，当前轮结束后退出...", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    watcher: Optional[LibraryWatcher] = None
    watcher_sig: Optional[tuple] = None
    warned_unconfigured = False

    def _sync_watcher(c: Config) -> None:
        nonlocal watcher, watcher_sig
        sig = (
            bool(c.watch_enabled), int(c.watch_interval_seconds), bool(c.skip_sample_files),
            tuple(sorted(os.path.abspath(os.path.expanduser(p)) for p in c.media_paths)),
        )
        if sig == watcher_sig:
            return
        if watcher is not None:
            watcher.stop()
            watcher = None
        watcher_sig = sig
        if c.watch_enabled:
            if c.media_paths:
                watcher = LibraryWatcher(c, status, logger, stop_event=stop)
                watcher.start()
            else:
                logger.info("未配置媒体目录（MEDIA_PATHS），新片入库监听未启用；仅按定时同步（可在 Web 控制台「设置」页配置）")

    try:
        first_cfg = store.get()
        logger.info(
            "常驻模式启动: 定时同步每 %d 分钟；Web 控制台 %s",
            first_cfg.scan_interval_minutes,
            f"http://{first_cfg.web_host}:{first_cfg.web_port}" if first_cfg.web_enabled else "未启用",
        )
        while not stop.is_set():
            cfg = store.get()
            _sync_watcher(cfg)
            if not cfg.is_configured():
                if not warned_unconfigured:
                    logger.warning("尚未完成配置：请打开 Web 控制台「设置」页填写 Emby/媒体目录与字幕源并保存；保存后会自动开始同步")
                    warned_unconfigured = True
                status.set_sleeping(None)
                if not _idle_wait(stop, status.trigger_event, 3600.0, logger):
                    break
                continue
            warned_unconfigured = False
            started = time.monotonic()
            try:
                run_sync(cfg, logger, status=status)
            except ConfigError as e:
                logger.error("配置错误: %s", e)
                return 2
            except KeyboardInterrupt:
                break
            except Exception as e:
                logger.error("本轮同步失败，将在下个周期重试: %s", e)
                logger.debug("异常详情", exc_info=True)
                status.set_error(str(e))
            cfg = store.get()
            elapsed = time.monotonic() - started
            wait_s = max(0.0, cfg.scan_interval_minutes * 60.0 - elapsed)
            status.set_sleeping(time.time() + wait_s)
            if not _idle_wait(stop, status.trigger_event, wait_s, logger):
                break
    finally:
        if watcher is not None:
            watcher.stop()
        if dashboard is not None:
            dashboard.stop()
    logger.info("已退出")
    return 0
