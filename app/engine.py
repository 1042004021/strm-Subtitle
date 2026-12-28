"""字幕补全主流程：发现媒体 -> 判断缺失 -> 逐字幕源搜索/下载 -> 写入字幕与状态 -> 通知 Emby 刷新。"""
from __future__ import annotations

import logging
import os
import tempfile
import time
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:  # 避免运行时循环依赖（web 仅作为可选状态对象）
    from .web import LiveStatus

from . import scanner
from .config import Config
from .emby import EmbyClient
from .models import (
    DownloadError,
    DownloadedSubtitle,
    EmbyError,
    MediaItem,
    ProviderAuthError,
    ProviderFrozenError,
    QuotaExceededError,
    RunStats,
    SubtitleCandidate,
    SubtitleProviderError,
)
from .naming import (
    CHINESE_TARGET_LANGUAGES,
    detect_sidecar_subtitles,
    find_sidecar_file_for_language,
    is_chinese_target,
    is_whitelisted_media,
    missing_target_languages,
    normalize_title,
    parse_media_filename,
    prefer_local_episode,
    subtitle_output_path,
)
from .nfo import is_domestic_media
from .providers.base import SubtitleProvider
from .state import State
from .subtitles import prepare_subtitle_ex, resolve_ext

MAX_DOWNLOAD_ATTEMPTS_PER_PROVIDER = 3
PROGRESS_LOG_EVERY = 100


class SyncEngine:
    def __init__(
        self,
        config: Config,
        providers: list[SubtitleProvider],
        emby: Optional[EmbyClient],
        state: Optional[State],
        logger: logging.Logger,
        *,
        now_fn: Callable[[], float] = time.time,
        status: Optional["LiveStatus"] = None,
    ):
        self.config = config
        self.providers = providers
        self.emby = emby
        self.state = state
        self.logger = logger
        self._now = now_fn
        self.status = status
        self._disabled: set[str] = set()
        self._dir_cache: dict[str, list[str]] = {}
        self._domestic_cache: dict[str, bool] = {}
        self._pending_refresh = 0  # 上次刷新 Emby 之后新增的字幕数

    # ------------------------------------------------------------------
    def _finalize_run(self, stats: RunStats, started_wall: float) -> None:
        if self.status is not None:
            self.status.finish_run(stats)
        if self.state is not None:
            try:
                self.state.record_run(started_wall, time.time(), stats)
            except Exception as e:  # 汇总记录失败不影响同步结果
                self.logger.warning("记录同步汇总失败: %s", e)

    def run(self) -> RunStats:
        started = time.monotonic()
        started_wall = time.time()
        stats = RunStats()
        self._disabled.clear()
        self._dir_cache.clear()
        self._domestic_cache.clear()
        self._pending_refresh = 0
        if self.status is not None:
            self.status.begin_run([p.name for p in self.providers])
        self._disable_frozen_providers(stats)
        cfg = self.config
        self.logger.info(
            "开始同步%s: 字幕源=%s，目标语言=%s，媒体目录=%s，Emby=%s",
            "（DRY-RUN 只检查/搜索，不下载不写文件）" if cfg.dry_run else "",
            ",".join(p.name for p in self.providers) or "无",
            ",".join(cfg.subtitle_langs),
            ";".join(cfg.media_paths) or "-",
            cfg.emby_url or "未配置",
        )
        items = self._discover(stats)
        stats.scanned_items = len(items)
        if self.status is not None:
            self.status.set_total(len(items))
        if items and self.state is not None and not cfg.dry_run:
            self._snapshot_media(items)
        if not items:
            self.logger.warning("没有找到可处理的媒体文件")
            self._refresh_emby(stats)
            stats.duration_s = time.monotonic() - started
            self._finalize_run(stats, started_wall)
            return stats
        self.logger.info("共 %d 个媒体文件待检查", len(items))

        all_disabled_logged = False
        for idx, item in enumerate(items, 1):
            if idx % PROGRESS_LOG_EVERY == 0:
                self.logger.info("进度: %d/%d（已下载 %d）", idx, len(items), stats.downloaded)
            if not self.providers or self._all_disabled():
                remaining = len(items) - idx + 1
                stats.deferred += remaining
                if not all_disabled_logged:
                    self.logger.warning("所有字幕源均不可用，本轮剩余 %d 个条目留待下次运行", remaining)
                    all_disabled_logged = True
                if self.status is not None:
                    self.status.progress(len(items), stats, "")
                break
            self._process_item(item, stats)
            if self.status is not None:
                self.status.progress(idx, stats, item.path)

        self._refresh_emby(stats)
        stats.duration_s = time.monotonic() - started
        self._finalize_run(stats, started_wall)
        return stats

    # ------------------------------------------------------------------
    # 媒体发现
    # ------------------------------------------------------------------
    def _discover(self, stats: RunStats) -> list[MediaItem]:
        cfg = self.config
        local_files: list[str] = []
        for raw_dir in cfg.media_paths:
            d = os.path.abspath(os.path.expanduser(raw_dir))
            if not os.path.isdir(d):
                self.logger.warning("媒体目录不存在或不可访问，已跳过: %s", raw_dir)
                continue
            found = scanner.scan_media_dir(d, skip_sample_files=cfg.skip_sample_files)
            self.logger.info("本地扫描 %s: 找到 %d 个视频/.strm 文件", d, len(found))
            local_files.extend(found)
        local_files = sorted(set(scanner.normalize_key(p) for p in local_files))

        emby_records: list[MediaItem] = []
        if self.emby is not None:
            emby_records = self.emby.get_media_items(cfg.emby_libraries)
            stats.emby_items = len(emby_records)
            self.logger.info("Emby 媒体库返回 %d 个电影/剧集条目", len(emby_records))
            for rec in emby_records:
                rec.path = scanner.apply_path_mapping(rec.path, cfg.emby_path_mapping)

        emby_by_key: dict[str, MediaItem] = {}
        emby_by_real: dict[str, MediaItem] = {}
        for rec in emby_records:
            if not rec.path:
                continue
            k = scanner.normalize_key(rec.path)
            emby_by_key.setdefault(k, rec)
            try:
                emby_by_real.setdefault(os.path.realpath(rec.path), rec)
            except OSError:
                pass

        items: list[MediaItem] = []
        seen_keys: set[str] = set()
        seen_real: set[str] = set()
        matched_emby: set[int] = set()

        for p in local_files:
            k = scanner.normalize_key(p)
            if k in seen_keys:
                continue
            real = os.path.realpath(p)
            if real in seen_real:
                continue
            rec = emby_by_key.get(k) or emby_by_real.get(real)
            if rec is not None:
                rec.path = p
                self._fill_missing(rec)
                matched_emby.add(id(rec))
                item = rec
            else:
                parsed = parse_media_filename(p)
                item = MediaItem(
                    path=p,
                    kind=parsed.kind,
                    title=parsed.title,
                    year=parsed.year,
                    season=parsed.season,
                    episode=parsed.episode,
                    meta_source="local",
                )
            seen_keys.add(k)
            seen_real.add(real)
            items.append(item)

        # Emby 有、但不在本地扫描结果中的条目（路径映射后文件确实存在时也处理）
        missing_local: list[str] = []
        extras: list[MediaItem] = []
        for rec in emby_records:
            if id(rec) in matched_emby or not rec.path:
                continue
            k = scanner.normalize_key(rec.path)
            if k in seen_keys:
                continue
            real = os.path.realpath(rec.path)
            if real in seen_real:
                continue
            if os.path.isfile(rec.path):
                self._fill_missing(rec)
                seen_keys.add(k)
                seen_real.add(real)
                extras.append(rec)
            else:
                missing_local.append(rec.path)
        extras.sort(key=lambda it: it.path)
        items.extend(extras)

        if missing_local:
            stats.skipped_missing_file += len(missing_local)
            if not cfg.media_paths:
                for p in missing_local[:3]:
                    self.logger.warning(
                        "Emby 中的文件在本地不存在: %s（请检查媒体卷挂载路径，或用 EMBY_PATH_MAPPING 做路径映射）", p
                    )
                if len(missing_local) > 3:
                    self.logger.warning("... 共 %d 个 Emby 条目在本机找不到对应文件", len(missing_local))
            else:
                self.logger.debug("Emby 中有 %d 个条目在本机找不到对应文件（已启用本地扫描模式，忽略）", len(missing_local))

        return items

    @staticmethod
    def _fill_missing(item: MediaItem) -> None:
        parsed = parse_media_filename(item.path)
        if not item.title:
            item.title = parsed.title
        if item.kind == "episode":
            if parsed.kind == "episode":
                if item.season is None or item.episode is None or prefer_local_episode(
                    item.path, item.season, item.episode, parsed
                ):
                    if parsed.season is not None and parsed.episode is not None:
                        item.season, item.episode = parsed.season, parsed.episode
                    else:
                        if item.season is None:
                            item.season = parsed.season
                        if item.episode is None:
                            item.episode = parsed.episode
        if item.year is None:
            item.year = parsed.year
        # 记录本地路径解析出的片名别名，供搜索/标题校验使用（Emby 元数据可能翻译名不同或错配）
        alias = (parsed.title or "").strip()
        if alias:
            existing = {
                normalize_title(x)
                for x in (item.title, item.original_title, *item.title_aliases)
                if x
            }
            norm = normalize_title(alias)
            if norm and norm not in existing:
                item.title_aliases.append(alias)

    # ------------------------------------------------------------------
    # 单条目处理
    # ------------------------------------------------------------------
    def _list_dir(self, dirname: str) -> list[str]:
        if dirname not in self._dir_cache:
            try:
                self._dir_cache[dirname] = os.listdir(dirname)
            except OSError:
                self._dir_cache[dirname] = []
        return self._dir_cache[dirname]

    def _analyze_item(self, item: MediaItem) -> tuple[set[str], bool, list[str]]:
        """返回 (已有字幕语言 token 集合, 是否有无语言标记字幕, 仍缺失的目标语言列表)。"""
        cfg = self.config
        dirname = os.path.dirname(item.path) or "."
        side_langs, side_unlabeled = detect_sidecar_subtitles(item.path, self._list_dir(dirname))
        existing = set(item.emby_existing) | side_langs
        unlabeled = bool(item.emby_unlabeled or side_unlabeled)
        if unlabeled and not cfg.ignore_unlabeled_subtitles:
            missing: list[str] = []
        else:
            # 简/繁/粤中文目标互为替代：已有任意一种中文字幕即视为中文已满足
            missing = missing_target_languages(cfg.subtitle_langs, existing)
        return existing, unlabeled, missing

    def _snapshot_media(self, items: list[MediaItem]) -> None:
        """把本次发现的媒体库及各条目缺失语言写入 media 表（Web 面板的“媒体库”视图）。"""
        if self.state is None:
            return
        now = time.time()
        scan_id = int(now * 1000)
        rows: list[dict] = []
        stale_keys: set[tuple[str, str]] = set()
        try:
            stale_keys = self.state.list_attempt_keys_non_downloaded()
        except Exception:
            stale_keys = set()
        fulfilled: dict[tuple[str, str], Optional[str]] = {}
        for item in items:
            if not item.title or (item.kind == "episode" and (item.season is None or item.episode is None)):
                continue
            existing, unlabeled, missing = self._analyze_item(item)
            rows.append({
                "path": item.path,
                "kind": item.kind,
                "title": item.title,
                "original_title": item.original_title,
                "year": item.year,
                "season": item.season,
                "episode": item.episode,
                "duration_ms": item.duration_ms,
                "emby_id": item.emby_id,
                "meta_source": item.meta_source,
                "existing_langs": ",".join(sorted(existing)),
                "missing_langs": ",".join(missing),
                "unlabeled": unlabeled,
                "domestic": is_domestic_media(item.path, item.kind, self._domestic_cache),
            })
            if stale_keys:
                # 校对：旧版本/其它工具已写入字幕但旧记录仍是 no_result/failed 的，更新为 downloaded
                satisfied = [lang for lang in self.config.subtitle_langs if lang not in missing]
                hits = [lang for lang in satisfied if (item.path, lang) in stale_keys]
                if hits:
                    dir_entries = self._list_dir(os.path.dirname(item.path) or ".")
                    for lang in hits:
                        fulfilled[(item.path, lang)] = find_sidecar_file_for_language(item.path, dir_entries, lang)
        try:
            self.state.replace_media_snapshot(rows, scan_id, now)
            self.logger.info("媒体库快照已更新: %d 个条目（其中 %d 个存在缺失字幕）", len(rows), sum(1 for r in rows if r["missing_langs"]))
            if fulfilled:
                n = self.state.reconcile_attempts(fulfilled)
                if n:
                    self.logger.info("字幕状态校对：%d 条旧的无结果/失败记录现已存在对应字幕，已更新为已下载", n)
        except Exception as e:
            self.logger.warning("更新媒体库快照失败: %s", e)

    def run_single(self, item: MediaItem, *, force: bool = True) -> RunStats:
        """手动重试单个媒体条目（只处理该条目，不受重试等待期限制）。"""
        started = time.monotonic()
        stats = RunStats(scanned_items=1)
        self._disabled.clear()
        self._dir_cache.clear()
        self._domestic_cache.clear()
        self._pending_refresh = 0
        self._disable_frozen_providers(stats)
        self._process_item(item, stats, ignore_retry=force)
        self._refresh_emby(stats)
        stats.duration_s = time.monotonic() - started
        return stats

    def _process_item(self, item: MediaItem, stats: RunStats, *, ignore_retry: bool = False) -> None:
        cfg = self.config
        if not item.title or (item.kind == "episode" and (item.season is None or item.episode is None)):
            stats.skipped_invalid += 1
            self.logger.debug("媒体元数据不完整，跳过: %s", item.path)
            return
        if is_whitelisted_media(
            cfg.subtitle_skip_whitelist,
            path=item.path,
            title=item.title,
            original_title=item.original_title or "",
        ):
            stats.skipped_whitelist += 1
            self.logger.debug("命中跳过字幕名单，跳过搜索/下载: %s", item.path)
            return
        if cfg.auto_skip_domestic and is_domestic_media(item.path, item.kind, self._domestic_cache):
            stats.skipped_domestic += 1
            self.logger.debug("国内剧集/电影自动跳过字幕下载: %s", item.path)
            return

        existing, unlabeled, missing = self._analyze_item(item)
        if not missing:
            stats.skipped_existing += 1
            self.logger.debug("已有字幕，跳过: %s（已有语言: %s）", item.path, ",".join(sorted(existing)) or "无标记")
            return

        stats.missing_items += 1
        if cfg.dry_run:
            self._dry_run_item(item, missing, stats)
            return

        self._process_missing(item, missing, stats, ignore_retry=ignore_retry)

    def _all_disabled(self) -> bool:
        return bool(self.providers) and all(p.name in self._disabled for p in self.providers)

    def _disable_frozen_providers(self, stats: RunStats) -> None:
        """本轮开始前先跳过处于冻结期（如伪射手连续失败 24h 冷却）的字幕源。"""
        for provider in self.providers:
            if provider.name in self._disabled:
                continue
            try:
                reason = provider.freeze_reason()
            except Exception:
                reason = None
            if reason:
                self._disable_provider(provider.name, ProviderFrozenError(str(reason)), stats, auth=False)

    def _disable_provider(self, name: str, error: Exception, stats: RunStats, *, auth: bool) -> None:
        if name in self._disabled:
            return
        self._disabled.add(name)
        stats.provider_errors += 1
        if self.status is not None:
            self.status.disable_provider(name, str(error))
        if auth:
            self.logger.error("字幕源 %s 已停用（本轮不再使用）：%s", name, error)
        else:
            self.logger.warning("字幕源 %s 已停用（本轮不再使用）：%s", name, error)

    # ------------------------------------------------------------------
    def _dry_run_item(self, item: MediaItem, missing: list[str], stats: RunStats) -> None:
        simulated = 0
        chinese_found = False
        for lang in missing:
            if simulated >= self.config.max_subs_per_item or self._all_disabled():
                break
            if is_chinese_target(lang) and chinese_found:
                continue
            found: Optional[SubtitleCandidate] = None
            found_provider: Optional[SubtitleProvider] = None
            for provider in self.providers:
                if provider.name in self._disabled:
                    continue
                try:
                    candidates = provider.search(item, lang)
                except ProviderFrozenError as e:
                    self._disable_provider(provider.name, e, stats, auth=False)
                    continue
                except QuotaExceededError as e:
                    self._disable_provider(provider.name, e, stats, auth=False)
                    continue
                except ProviderAuthError as e:
                    self._disable_provider(provider.name, e, stats, auth=True)
                    continue
                except SubtitleProviderError as e:
                    stats.failed += 1
                    self.logger.warning("字幕源 %s 搜索失败 [%s] %s: %s", provider.name, lang, item.label, e)
                    frozen = provider.freeze_reason()
                    if frozen:
                        self._disable_provider(provider.name, ProviderFrozenError(str(frozen)), stats, auth=False)
                        break
                    continue
                if candidates:
                    found = candidates[0]
                    found_provider = provider
                    break
            if found is not None and found_provider is not None:
                stats.would_download += 1
                simulated += 1
                if is_chinese_target(lang):
                    chinese_found = True
                self.logger.info(
                    "[DRY-RUN] 缺失 [%s] %s -> 可下载: %s（%s，格式 %s，评分 %.1f）",
                    lang, item.label, (found.title or found.release or found.candidate_id)[:80],
                    found_provider.name, found.format or "?", found.score,
                )
            else:
                stats.no_result += 1
                self.logger.info("[DRY-RUN] 缺失但未找到字幕 [%s] %s", lang, item.label)

    def _process_missing(self, item: MediaItem, missing: list[str], stats: RunStats, *, ignore_retry: bool = False) -> None:
        """按“字幕源优先”顺序补字幕：先用主源（如迅雷）尝试所有缺失语言，再用备用源兜底。

        这样当主源就能补到繁体/简体时，不会因为第一种语言缺失而提前消耗备用源（伪射手）的限速配额。
        ignore_retry=True（手动重试）时忽略重试等待期，强制重新搜索。
        """
        cfg = self.config
        now = self._now()
        pending: list[str] = []
        for lang in missing:
            if not ignore_retry and self.state is not None and not self.state.should_attempt(
                item.path, lang, now,
                no_result_age_s=cfg.retry_no_result_hours * 3600.0,
                failed_age_s=cfg.retry_failed_minutes * 60.0,
            ):
                stats.retry_later += 1
                self.logger.debug("处于重试等待期，跳过 [%s] %s", lang, item.path)
                continue
            pending.append(lang)
        if not pending:
            return

        remaining = list(pending)
        clean_no_result: dict[str, set[str]] = {lang: set() for lang in remaining}
        errored: dict[str, set[str]] = {lang: set() for lang in remaining}
        last_error: dict[str, str] = {}
        downloaded_here = 0

        for provider in self.providers:
            if not remaining or downloaded_here >= cfg.max_subs_per_item:
                break
            if provider.name in self._disabled:
                continue
            for lang in list(remaining):
                if provider.name in self._disabled or downloaded_here >= cfg.max_subs_per_item:
                    break
                if lang not in remaining:
                    continue
                try:
                    candidates = provider.search(item, lang)
                except ProviderFrozenError as e:
                    self._disable_provider(provider.name, e, stats, auth=False)
                    break
                except QuotaExceededError as e:
                    self._disable_provider(provider.name, e, stats, auth=False)
                    break
                except ProviderAuthError as e:
                    self._disable_provider(provider.name, e, stats, auth=True)
                    break
                except SubtitleProviderError as e:
                    errored[lang].add(provider.name)
                    last_error[lang] = str(e) or provider.name
                    self.logger.warning("字幕源 %s 搜索失败 [%s] %s: %s", provider.name, lang, item.label, e)
                    frozen = provider.freeze_reason()
                    if frozen:
                        # 本次失败触发熔断：本轮立即停用该源，不再尝试后续语言/条目
                        self._disable_provider(provider.name, ProviderFrozenError(str(frozen)), stats, auth=False)
                        break
                    continue
                if not candidates:
                    clean_no_result[lang].add(provider.name)
                    continue

                succeeded = False
                for cand in candidates[:MAX_DOWNLOAD_ATTEMPTS_PER_PROVIDER]:
                    try:
                        downloaded = provider.download(cand)
                        out_path = self._save_subtitle(item, lang, downloaded, cand)
                    except ProviderFrozenError as e:
                        self._disable_provider(provider.name, e, stats, auth=False)
                        break
                    except QuotaExceededError as e:
                        self._disable_provider(provider.name, e, stats, auth=False)
                        break
                    except ProviderAuthError as e:
                        self._disable_provider(provider.name, e, stats, auth=True)
                        break
                    except DownloadError as e:
                        errored[lang].add(provider.name)
                        last_error[lang] = str(e) or provider.name
                        self.logger.warning(
                            "字幕源 %s 下载候选失败 [%s] %s（%s）: %s",
                            provider.name, lang, item.label, (cand.title or cand.candidate_id)[:80], e,
                        )
                        frozen = provider.freeze_reason()
                        if frozen:
                            self._disable_provider(provider.name, ProviderFrozenError(str(frozen)), stats, auth=False)
                            break
                        continue
                    except OSError as e:
                        errored[lang].add(provider.name)
                        last_error[lang] = str(e) or provider.name
                        self.logger.warning("写入字幕文件失败 [%s] %s: %s", lang, item.label, e)
                        continue

                    size = 0
                    try:
                        size = os.path.getsize(out_path)
                    except OSError:
                        pass
                    if self.state is not None:
                        self.state.record_downloaded(
                            item.path, lang, now,
                            subtitle_path=out_path,
                            provider=provider.name,
                            source_id=cand.candidate_id,
                            release=cand.release or cand.title,
                            size=size,
                        )
                    stats.downloaded += 1
                    downloaded_here += 1
                    self.logger.info(
                        "已下载字幕 [%s] %s <- %s | %s | %.1f KB -> %s",
                        lang, item.label, provider.name, (cand.title or cand.release or cand.candidate_id)[:80],
                        size / 1024.0, out_path,
                    )
                    self._pending_refresh += 1
                    self._refresh_emby_batch()
                    remaining.remove(lang)
                    if is_chinese_target(lang):
                        # 简/繁/粤互为替代：已拿到一种中文字幕，剩余中文变体一并视为满足
                        for alt in CHINESE_TARGET_LANGUAGES:
                            if alt in remaining:
                                remaining.remove(alt)
                    succeeded = True
                    break
                if provider.name in self._disabled:
                    break
                if succeeded:
                    continue
                # 该源对该语言的候选全部下载失败：继续用该源处理下一个缺失语言，最后再由备用源兜底

        if downloaded_here >= cfg.max_subs_per_item:
            return  # 已达本媒体上限，未处理的语言不记录状态，留待下轮自然评估
        for lang in remaining:
            if errored[lang]:
                err = last_error.get(lang, "所有候选均下载失败")
                prov = ",".join(sorted(errored[lang]))
                if self.state is not None:
                    self.state.record_failed(item.path, lang, now, provider=prov, error=err)
                stats.failed += 1
                self.logger.warning("获取字幕失败 [%s] %s: %s", lang, item.label, err)
            elif clean_no_result[lang]:
                prov = ",".join(sorted(clean_no_result[lang]))
                if self.state is not None:
                    self.state.record_no_result(item.path, lang, now, provider=prov)
                stats.no_result += 1
                self.logger.info("未找到字幕 [%s] %s", lang, item.label)
            else:
                stats.deferred += 1

    # ------------------------------------------------------------------
    def _save_subtitle(self, item: MediaItem, lang: str, downloaded: DownloadedSubtitle, cand: SubtitleCandidate) -> str:
        ext = resolve_ext(candidate_format=cand.format, downloaded_ext=downloaded.ext, file_name=downloaded.file_name)
        data, ext = prepare_subtitle_ex(downloaded.content, ext)
        out_path = subtitle_output_path(item.path, lang, ext)
        if os.path.exists(out_path):
            # 已有同名目标字幕（例如其他进程刚写入）：不覆盖
            self.logger.info("目标字幕文件已存在，未覆盖: %s", out_path)
            return out_path
        self._atomic_write(out_path, data)
        return out_path

    @staticmethod
    def _atomic_write(path: str, data: bytes) -> None:
        directory = os.path.dirname(path) or "."
        fd, tmp = tempfile.mkstemp(prefix=".emsub-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _refresh_emby_batch(self) -> None:
        """大库首次补字幕时，每新增 EMBY_REFRESH_BATCH 条字幕就刷新一次，避免长轮次期间媒体库一直看不到新字幕。"""
        cfg = self.config
        batch = cfg.emby_refresh_batch
        if batch <= 0 or self._pending_refresh < batch:
            return
        if self.emby is None or not cfg.emby_refresh or cfg.dry_run:
            return
        try:
            self.emby.refresh_library()
            self._pending_refresh = 0
            self.logger.info("本轮已累计新增 %d 条字幕，已通知 Emby 刷新媒体库", batch)
        except EmbyError as e:
            self.logger.warning("通知 Emby 刷新媒体库失败: %s", e)

    def _refresh_emby(self, stats: RunStats) -> None:
        cfg = self.config
        if stats.downloaded <= 0 or self.emby is None or not cfg.emby_refresh or cfg.dry_run:
            return
        if self._pending_refresh <= 0:
            return
        try:
            self.emby.refresh_library()
            self._pending_refresh = 0
            self.logger.info("已通知 Emby 刷新媒体库")
        except EmbyError as e:
            self.logger.warning("通知 Emby 刷新媒体库失败: %s", e)
