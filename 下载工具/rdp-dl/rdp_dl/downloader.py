"""并发断点续传下载器、实时进度汇报、.download_receipt.json 回执与离线核验。"""

from __future__ import annotations

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import os
from pathlib import Path, PurePosixPath
import signal
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from rdp_dl import __version__
from rdp_dl.fs_utils import (
    MANIFEST_FILENAME,
    RECEIPT_FILENAME,
    VERIFIED_CACHE_FILENAME,
    file_stat_fingerprint,
    format_bytes,
    load_verified_cache,
    mkdir_safe,
    nfs_retry,
    resolve_safe_target,
    verify_file_integrity,
    write_json_atomic,
    write_text_atomic,
)
from rdp_dl.http_client import HttpClient, HttpStatusError, LowSpeedError, RedirectBlockedError
from rdp_dl.hub import (
    FilterSpec,
    HubFile,
    LeRobotMetaSummary,
    RepoRevision,
    RepoType,
    build_resolve_url,
    detect_lerobot_metadata,
    local_rel_path,
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _file_priority(item: HubFile) -> tuple[int, int, str]:
    """元数据最先，其次 parquet，最后视频/大文件（小文件优先便于快速暴露权限或网络异常）。"""
    parts = PurePosixPath(item.path).parts
    if "meta" in parts or item.path in ("README.md", ".gitattributes", "config.json"):
        return (0, item.size_bytes, item.path)
    if item.path.endswith(".parquet"):
        return (1, item.size_bytes, item.path)
    return (2, item.size_bytes, item.path)


@dataclass(frozen=True)
class DownloadOptions:
    endpoint: str
    repo_type: RepoType
    repo_id: str
    revision_input: str
    revision: RepoRevision
    output_dir: Path
    filters: FilterSpec
    workers: int = 8
    max_tries: int = 6
    token: str | None = None
    fallback_token: str | None = None
    progress_interval_s: float = 2.0
    stall_window_s: float = 45.0
    min_speed_bytes_per_s: int = 128 * 1024
    catchup_round: bool = True


@dataclass
class DownloadSummary:
    total_files: int
    total_bytes: int
    downloaded_files: int
    skipped_files: int
    failed_files: list[tuple[str, str]]
    interrupted: bool
    elapsed_s: float
    receipt_path: Path | None


def run_download(
    client: HttpClient,
    files: tuple[HubFile, ...],
    options: DownloadOptions,
    *,
    meta_summaries: list[LeRobotMetaSummary] | None = None,
) -> DownloadSummary:
    """并发流式下载所有已选文件，校验完整后写入 .download_receipt.json。"""
    started_at = _utc_now_iso()
    t0 = time.monotonic()
    out_dir = options.output_dir
    mkdir_safe(out_dir)

    ordered = sorted(files, key=_file_priority)
    total_files = len(ordered)
    total_bytes = sum(f.size_bytes for f in ordered)

    cache_path = out_dir / VERIFIED_CACHE_FILENAME
    verified_cache = load_verified_cache(cache_path)
    cache_lock = threading.Lock()
    cache_dirty = False
    last_cache_flush = time.monotonic()

    stop_event = threading.Event()
    old_sigint = signal.getsignal(signal.SIGINT)
    old_sigterm = signal.getsignal(signal.SIGTERM)

    def _on_signal(signum: int, _frame: Any) -> None:
        if not stop_event.is_set():
            print(f"\n[signal] 收到信号 {signum}，正在安全收尾并保留 .part 供续传...", flush=True)
            stop_event.set()

    in_main_thread = threading.current_thread() is threading.main_thread()
    if in_main_thread:
        signal.signal(signal.SIGINT, _on_signal)
        signal.signal(signal.SIGTERM, _on_signal)

    stats_lock = threading.Lock()
    bytes_done = 0
    bytes_net = 0
    downloaded_count = 0
    skipped_count = 0
    active_count = 0
    failed_list: list[tuple[str, str]] = []
    retryable_failed_items: list[HubFile] = []
    rate_limit_until = 0.0
    rate_lock = threading.Lock()

    # 文件进度感知滑窗：记录 (mono_t, bytes_net, completed_files)
    window_samples: deque[tuple[float, int, int]] = deque([(t0, 0, 0)])
    last_low_speed_kick_t = 0.0

    # 公开仓默认匿名优先，仅在匿名遭遇 401/403 时回退使用备用令牌；受限/私有仓直接携令牌
    origin_host = (urlsplit(options.endpoint).hostname or "").lower()
    is_public_repo = (options.revision.gated is False) and (not options.revision.private)
    primary_token = None if is_public_repo else options.token
    fallback_token = (options.fallback_token or options.token) if is_public_repo else None

    def _flush_cache(force: bool = False) -> None:
        nonlocal cache_dirty, last_cache_flush
        with cache_lock:
            now_m = time.monotonic()
            if not cache_dirty:
                return
            flush_interval = max(5.0, min(60.0, len(verified_cache) / 2000.0))
            if not force and now_m - last_cache_flush < flush_interval:
                return
            snapshot = {"version": 1, "entries": dict(verified_cache)}
            cache_dirty = False
            last_cache_flush = now_m
        with suppress(OSError):
            write_json_atomic(cache_path, snapshot)

    def _set_global_cooldown(seconds: float) -> None:
        nonlocal rate_limit_until
        target_t = time.monotonic() + max(1.0, seconds)
        with rate_lock:
            if target_t > rate_limit_until:
                rate_limit_until = target_t

    def _wait_cooldown() -> None:
        while not stop_event.is_set():
            with rate_lock:
                rem = rate_limit_until - time.monotonic()
            if rem <= 0:
                return
            stop_event.wait(min(0.5, rem))

    def _add_net_bytes(n: int) -> None:
        nonlocal bytes_done, bytes_net
        now_m = time.monotonic()
        with stats_lock:
            bytes_done += n
            bytes_net += n
            if not window_samples or now_m - window_samples[-1][0] >= 1.0:
                window_samples.append((now_m, bytes_net, downloaded_count + skipped_count))
                cutoff = now_m - max(1.0, options.stall_window_s) - 5.0
                while len(window_samples) > 1 and window_samples[0][0] < cutoff:
                    window_samples.popleft()

    def _record_file_complete() -> None:
        now_m = time.monotonic()
        window_samples.append((now_m, bytes_net, downloaded_count + skipped_count))

    def _should_abort_low_speed() -> str | None:
        nonlocal last_low_speed_kick_t
        if options.stall_window_s <= 0 or options.min_speed_bytes_per_s <= 0:
            return None
        now_m = time.monotonic()
        with rate_lock:
            if now_m < rate_limit_until:
                return None
        with stats_lock:
            if now_m - last_low_speed_kick_t < max(5.0, min(15.0, options.stall_window_s * 0.5)):
                return None
            # 找窗口起点（最早一条距今 <= stall_window_s 的样本的前驱或最老样本）
            target_t = now_m - options.stall_window_s
            while len(window_samples) > 2 and window_samples[1][0] <= target_t:
                window_samples.popleft()
            ref_t, ref_bytes, ref_files = window_samples[0]
            dt_win = now_m - ref_t
            if dt_win < options.stall_window_s:
                return None
            cur_files = downloaded_count + skipped_count
            files_delta = cur_files - ref_files
            if files_delta >= 2:
                return None
            win_bps = (bytes_net - ref_bytes) / max(0.001, dt_win)
            if win_bps >= options.min_speed_bytes_per_s:
                return None
            last_low_speed_kick_t = now_m
            window_samples.clear()
            window_samples.append((now_m, bytes_net, cur_files))
            return (
                f"滑窗速率 {format_bytes(win_bps)}/s < {format_bytes(options.min_speed_bytes_per_s)}/s "
                f"且 {dt_win:.0f}s 内完成文件数 {files_delta} < 2，断开触发 Range 重连"
            )

    def _process_one(item: HubFile, *, is_catchup: bool = False) -> None:
        nonlocal bytes_done, downloaded_count, skipped_count, active_count, cache_dirty
        rel = local_rel_path(item.path, options.filters)
        target = resolve_safe_target(out_dir, rel)
        part = target.with_name(target.name + ".part")
        expected_digest = item.lfs_sha256 if item.lfs_sha256 is not None else item.blob_sha1
        algo = "sha256" if item.lfs_sha256 is not None else "git-blob-sha1"

        # 1. 快速检查已存在且完整的文件（优先命中 stat 指纹缓存）
        if target.exists() and not target.is_symlink():
            fp = file_stat_fingerprint(
                target, expected_size=item.size_bytes, digest=expected_digest, algorithm=algo
            )
            if fp is not None:
                with cache_lock:
                    cached = verified_cache.get(rel)
                if cached == fp:
                    with stats_lock:
                        bytes_done += item.size_bytes
                        skipped_count += 1
                        _record_file_complete()
                    return
                ok, _ = verify_file_integrity(
                    target,
                    expected_size=item.size_bytes,
                    blob_sha1=item.blob_sha1,
                    lfs_sha256=item.lfs_sha256,
                    should_stop=stop_event.is_set,
                )
                if ok:
                    with cache_lock:
                        verified_cache[rel] = fp
                        cache_dirty = True
                    _flush_cache()
                    with stats_lock:
                        bytes_done += item.size_bytes
                        skipped_count += 1
                        _record_file_complete()
                    return
                # 已有文件校验不通过，移除后重下
                with suppress(OSError):
                    nfs_retry(target.unlink, missing_ok=True, _warm_dir=target.parent)

        mkdir_safe(target.parent)
        url = build_resolve_url(
            options.endpoint, options.repo_type, options.repo_id, options.revision.commit, item.path
        )

        with stats_lock:
            active_count += 1
        try:
            last_err = "未知错误"
            retryable_failure = True
            attempt_token = primary_token
            used_fallback_token = False
            low_speed_reconnects = 0
            max_low_speed_reconnects = 4
            attempt = 0
            max_tries = max(1, options.max_tries)
            while attempt < max_tries:
                attempt += 1
                if stop_event.is_set():
                    return
                _wait_cooldown()
                if stop_event.is_set():
                    return

                # 统计本次尝试已落盘的 .part 字节数，便于进度回滚校准
                pre_part_size = part.stat().st_size if part.exists() else 0
                if pre_part_size > item.size_bytes:
                    with suppress(OSError):
                        part.unlink(missing_ok=True)
                    pre_part_size = 0
                chunk_added = 0

                def _on_chunk(n: int) -> None:
                    nonlocal chunk_added
                    chunk_added += n
                    _add_net_bytes(n)

                try:
                    written, stream_digest = client.stream_to_part(
                        url,
                        part,
                        expected_size=item.size_bytes,
                        lfs_sha256=item.lfs_sha256,
                        token=attempt_token,
                        on_chunk=_on_chunk,
                        should_stop=stop_event.is_set,
                        should_abort_low_speed=_should_abort_low_speed,
                    )
                    if written != item.size_bytes:
                        raise OSError(f"传输截断 (收到 {written} B, 预期 {item.size_bytes} B)")

                    if stream_digest is not None:
                        if stream_digest != expected_digest:
                            with suppress(OSError):
                                part.unlink(missing_ok=True)
                            raise ValueError(
                                f"流式 {algo} 校验失败 (实际 {stream_digest[:12]}, 预期 {expected_digest[:12]})"
                            )
                    else:
                        ok, reason = verify_file_integrity(
                            part,
                            expected_size=item.size_bytes,
                            blob_sha1=item.blob_sha1,
                            lfs_sha256=item.lfs_sha256,
                            should_stop=stop_event.is_set,
                        )
                        if not ok:
                            with suppress(OSError):
                                part.unlink(missing_ok=True)
                            raise ValueError(f"续传复核失败: {reason}")

                    # 原子落盘
                    nfs_retry(os.replace, part, target, _warm_dir=target.parent)
                    # 若经续传完成，把 pre_part_size 补进已完成字节
                    if pre_part_size > 0 and written == pre_part_size + chunk_added:
                        with stats_lock:
                            bytes_done += pre_part_size
                    elif chunk_added < item.size_bytes:
                        with stats_lock:
                            bytes_done += max(0, item.size_bytes - chunk_added)

                    fp = file_stat_fingerprint(
                        target, expected_size=item.size_bytes, digest=expected_digest, algorithm=algo
                    )
                    if fp is not None:
                        with cache_lock:
                            verified_cache[rel] = fp
                            cache_dirty = True
                        _flush_cache()
                    with stats_lock:
                        downloaded_count += 1
                        _record_file_complete()
                    return

                except InterruptedError:
                    return
                except RedirectBlockedError as exc:
                    last_err = str(exc)
                    retryable_failure = False
                    print(f"[error] {rel}: {last_err}", file=sys.stderr, flush=True)
                    stop_event.set()
                    break
                except LowSpeedError as exc:
                    # 保留 .part 已落盘字节，立即 Range 重连不回滚已写入部分
                    if chunk_added > 0:
                        with stats_lock:
                            bytes_done = max(0, bytes_done - chunk_added)
                    last_err = str(exc)
                    low_speed_reconnects += 1
                    print(
                        f"[low-speed] {rel}: {last_err} (Range 重连 {low_speed_reconnects}/{max_low_speed_reconnects})",
                        file=sys.stderr,
                        flush=True,
                    )
                    if low_speed_reconnects <= max_low_speed_reconnects:
                        attempt -= 1
                    stop_event.wait(1.0)
                except HttpStatusError as exc:
                    # 本次尝试失败时回退尚未提交的进度计数
                    if chunk_added > 0:
                        with stats_lock:
                            bytes_done = max(0, bytes_done - chunk_added)
                    last_err = str(exc)
                    err_host = (urlsplit(exc.safe_url).hostname or "").lower()
                    is_origin_err = bool(origin_host) and (err_host == origin_host)
                    if exc.status in (401, 403) and is_origin_err and attempt_token is None and fallback_token and not used_fallback_token:
                        used_fallback_token = True
                        attempt_token = fallback_token
                        attempt -= 1
                        print(
                            f"[auth-fallback] {rel}: 匿名访问返回 HTTP {exc.status}，改携 HF Token 重试一次",
                            file=sys.stderr,
                            flush=True,
                        )
                        continue
                    # 仅源站 (hf-mirror/huggingface) 返回的 401/403/404 才是真正的权限/不存在错误，立即快速失败；
                    # 跨主机 CDN (如 cas-bridge.xethub.hf.co) 偶发返回 CloudFront 403 MissingKey/签名过期属瞬时故障，需重新解析重试！
                    if exc.status in (401, 403, 404) and is_origin_err:
                        retryable_failure = False
                        extra_hint = "（受限仓库请先在 Hugging Face 网页签署访问协议并确认 Token 有效）" if exc.status == 403 else ""
                        print(f"[error] {rel}: {last_err}{extra_hint}", file=sys.stderr, flush=True)
                        stop_event.set()
                        break
                    if exc.status == 429:
                        wait_s = exc.retry_after_s or min(30.0, 2.0 * attempt)
                        print(
                            f"[rate-limit] {rel}: HTTP 429，全局退避 {wait_s:.1f}s (第 {attempt}/{max_tries} 次)",
                            file=sys.stderr,
                            flush=True,
                        )
                        _set_global_cooldown(wait_s)
                    else:
                        wait_s = min(30.0, 1.5 * (2 ** (attempt - 1)))
                        print(
                            f"[retry] {rel}: {last_err}，{wait_s:.1f}s 后重试 ({attempt}/{max_tries})",
                            file=sys.stderr,
                            flush=True,
                        )
                        stop_event.wait(wait_s)
                except (OSError, ValueError) as exc:
                    if chunk_added > 0:
                        with stats_lock:
                            bytes_done = max(0, bytes_done - chunk_added)
                    last_err = str(exc)
                    wait_s = min(30.0, 1.5 * (2 ** (attempt - 1)))
                    print(
                        f"[retry] {rel}: {last_err}，{wait_s:.1f}s 后重试 ({attempt}/{max_tries})",
                        file=sys.stderr,
                        flush=True,
                    )
                    stop_event.wait(wait_s)

            with stats_lock:
                failed_list.append((rel, last_err))
                if retryable_failure and not is_catchup:
                    retryable_failed_items.append(item)
        finally:
            with stats_lock:
                active_count -= 1

    print(
        f"[start] {options.repo_type}:{options.repo_id}@{options.revision.commit[:12]} "
        f"| files={total_files} | size={format_bytes(total_bytes)} | workers={options.workers} "
        f"| endpoint={options.endpoint} | out={out_dir}",
        flush=True,
    )

    last_print = time.monotonic()

    def _print_progress(force: bool = False) -> None:
        nonlocal last_print
        now_m = time.monotonic()
        if not force and now_m - last_print < options.progress_interval_s:
            return
        last_print = now_m
        with stats_lock:
            done_files = downloaded_count + skipped_count
            b_done = min(total_bytes, bytes_done)
            b_net = bytes_net
            act = active_count
            fail_n = len(failed_list)
        elapsed = max(0.001, now_m - t0)
        speed = b_net / elapsed
        pct = (100.0 * b_done / total_bytes) if total_bytes > 0 else 100.0
        rem_bytes = max(0, total_bytes - b_done)
        eta_str = f"{int(rem_bytes / speed)}s" if speed > 100 else "--"
        print(
            f"[progress] {done_files}/{total_files} files ({pct:5.1f}%) "
            f"| {format_bytes(b_done)} / {format_bytes(total_bytes)} "
            f"| {format_bytes(speed)}/s | active={act} skipped={skipped_count} failed={fail_n} "
            f"| ETA {eta_str}",
            flush=True,
        )

    try:
        workers = max(1, min(32, options.workers))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = set()
            idx = 0
            while idx < total_files or pending:
                while not stop_event.is_set() and idx < total_files and len(pending) < workers * 2:
                    pending.add(pool.submit(_process_one, ordered[idx]))
                    idx += 1
                if not pending:
                    break
                done_futs, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                for fut in done_futs:
                    exc = fut.exception()
                    if exc is not None:
                        with stats_lock:
                            failed_list.append(("<internal>", str(exc)))
                _print_progress()
                if stop_event.is_set() and not pending:
                    break

            # P2: 尾轮瞬时失败自动补拉（仅对非 401/403/404 的瞬时错误追加 1 轮）
            if options.catchup_round and not stop_event.is_set() and retryable_failed_items:
                catchup_items = list(retryable_failed_items)
                catchup_rels = {local_rel_path(it.path, options.filters) for it in catchup_items}
                with stats_lock:
                    failed_list[:] = [(r, err) for r, err in failed_list if r not in catchup_rels]
                    retryable_failed_items.clear()
                print(
                    f"[catch-up] 主队列耗尽，对 {len(catchup_items)} 个瞬时失败文件自动追加 1 轮补拉...",
                    flush=True,
                )
                stop_event.wait(1.0)
                c_pending = set()
                c_idx = 0
                while c_idx < len(catchup_items) or c_pending:
                    while not stop_event.is_set() and c_idx < len(catchup_items) and len(c_pending) < workers * 2:
                        c_pending.add(pool.submit(_process_one, catchup_items[c_idx], is_catchup=True))
                        c_idx += 1
                    if not c_pending:
                        break
                    done_futs, c_pending = wait(c_pending, timeout=0.5, return_when=FIRST_COMPLETED)
                    for fut in done_futs:
                        exc = fut.exception()
                        if exc is not None:
                            with stats_lock:
                                failed_list.append(("<internal>", str(exc)))
                    _print_progress()
                    if stop_event.is_set() and not c_pending:
                        break
        _print_progress(force=True)
    finally:
        if in_main_thread:
            signal.signal(signal.SIGINT, old_sigint)
            signal.signal(signal.SIGTERM, old_sigterm)

    elapsed_s = time.monotonic() - t0
    receipt_path: Path | None = None
    finished_all = (
        not stop_event.is_set()
        and len(failed_list) == 0
        and (downloaded_count + skipped_count) == total_files
    )

    if finished_all:
        # 全部校验通过：清理断点缓存并写入规范回执供平台自动识别血缘
        with suppress(OSError):
            cache_path.unlink(missing_ok=True)
        # 若根 meta/info.json 在本地已就位，直接从本地补齐准确元信息
        meta_dict: dict[str, Any] | None = None
        local_info = out_dir / "meta" / "info.json"
        if local_info.is_file():
            with suppress(Exception):
                raw_info = json.loads(local_info.read_text(encoding="utf-8"))
                if isinstance(raw_info, dict):
                    feats = raw_info.get("features") if isinstance(raw_info.get("features"), dict) else {}
                    cams = [
                        k
                        for k, v in feats.items()
                        if isinstance(k, str) and isinstance(v, dict) and v.get("dtype") == "video"
                    ]
                    meta_dict = {
                        "codebase_version": raw_info.get("codebase_version"),
                        "robot_type": raw_info.get("robot_type"),
                        "episodes": raw_info.get("total_episodes"),
                        "frames": raw_info.get("total_frames"),
                        "fps": raw_info.get("fps"),
                        "cameras": cams,
                    }
        elif meta_summaries:
            m0 = meta_summaries[0]
            meta_dict = {
                "meta_rel_path": m0.meta_rel_path,
                "codebase_version": m0.codebase_version,
                "robot_type": m0.robot_type,
                "episodes": m0.episodes,
                "frames": m0.frames,
                "fps": m0.fps,
                "cameras": list(m0.cameras),
            }

        kind_prefix = "datasets/" if options.repo_type == "dataset" else ""
        manifest_path = out_dir / MANIFEST_FILENAME
        manifest_lines = [
            json.dumps(
                {
                    "path": local_rel_path(f.path, options.filters),
                    "remote_path": f.path,
                    "size": f.size_bytes,
                    "sha1": f.blob_sha1,
                    "sha256": f.lfs_sha256,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            for f in ordered
        ]
        write_text_atomic(manifest_path, ("\n".join(manifest_lines) + "\n") if manifest_lines else "")

        receipt_payload: dict[str, Any] = {
            "schema_version": 1,
            "tool": "rdp-dl",
            "tool_version": __version__,
            "repo_type": options.repo_type,
            "repo_id": options.repo_id,
            "revision": options.revision_input,
            "commit": options.revision.commit,
            "endpoint": options.endpoint,
            "source_url": f"{options.endpoint.rstrip('/')}/{kind_prefix}{options.repo_id}/tree/{options.revision.commit}",
            "filters": {
                "subdirs": list(options.filters.subdirs),
                "strip_subdir": options.filters.strip_subdir,
                "include": list(options.filters.include),
                "exclude": list(options.filters.exclude),
                "exclude_video": options.filters.exclude_video,
                "exclude_cameras": list(options.filters.exclude_cameras),
            },
            "file_count": total_files,
            "total_bytes": total_bytes,
            "started_at": started_at,
            "finished_at": _utc_now_iso(),
            "dataset_meta": meta_dict,
            "manifest_file": MANIFEST_FILENAME,
        }
        receipt_path = out_dir / RECEIPT_FILENAME
        write_json_atomic(receipt_path, receipt_payload)
        print(
            f"[done] 下载并校验完成: {total_files} 文件 / {format_bytes(total_bytes)} "
            f"(新下 {downloaded_count}, 跳过 {skipped_count})，耗时 {elapsed_s:.1f}s\n"
            f"[receipt] 已写入平台血缘回执: {receipt_path} (manifest={MANIFEST_FILENAME})",
            flush=True,
        )
    else:
        _flush_cache(force=True)
        status_label = "已中断" if stop_event.is_set() else "部分失败"
        print(
            f"[incomplete] {status_label}: 完成 {downloaded_count + skipped_count}/{total_files}，"
            f"失败 {len(failed_list)}，耗时 {elapsed_s:.1f}s（重复执行同一命令即可断点续传）",
            file=sys.stderr,
            flush=True,
        )
        for rel, reason in failed_list[:20]:
            print(f"  - 失败文件 {rel}: {reason}", file=sys.stderr, flush=True)

    return DownloadSummary(
        total_files=total_files,
        total_bytes=total_bytes,
        downloaded_files=downloaded_count,
        skipped_files=skipped_count,
        failed_files=failed_list,
        interrupted=stop_event.is_set(),
        elapsed_s=elapsed_s,
        receipt_path=receipt_path,
    )


def _load_receipt_files(target_dir: Path, data: dict[str, Any]) -> tuple[list[dict[str, Any]] | None, str | None]:
    """兼容旧版内联 files 列表与新版 manifest_file (.download_files.jsonl)。"""
    inline = data.get("files")
    if isinstance(inline, list):
        return [e for e in inline if isinstance(e, dict)], None
    manifest_name = data.get("manifest_file")
    if isinstance(manifest_name, str) and manifest_name.strip():
        manifest_path = resolve_safe_target(target_dir, manifest_name.strip())
        if not manifest_path.is_file():
            return None, f"缺少回执文件清单: {manifest_path}"
        entries: list[dict[str, Any]] = []
        for idx, line in enumerate(manifest_path.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                return None, f"回执清单第 {idx} 行 JSON 解析失败: {exc}"
            if isinstance(obj, dict):
                entries.append(obj)
        return entries, None
    return None, "回执缺少 files 清单或 manifest_file 引用"


def verify_directory(target_dir: Path, *, check_hash: bool = False) -> tuple[bool, dict[str, Any]]:
    """基于 .download_receipt.json (+ .download_files.jsonl) 离线核验目录完整性（默认核对大小，--hash 复算全量摘要）。"""
    receipt_file = target_dir / RECEIPT_FILENAME
    if not receipt_file.is_file():
        return False, {"error": f"缺少回执文件: {receipt_file}"}
    data = json.loads(receipt_file.read_text(encoding="utf-8"))
    files, load_err = _load_receipt_files(target_dir, data)
    if files is None:
        return False, {"error": load_err or "回执缺少 files 清单"}

    missing: list[str] = []
    mismatched: list[tuple[str, str]] = []
    checked = 0
    total_bytes = 0
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            continue
        rel = entry["path"]
        expected_size = int(entry.get("size", -1))
        sha1 = str(entry.get("sha1") or "")
        sha256 = entry.get("sha256")
        path = resolve_safe_target(target_dir, rel)
        if not path.is_file():
            missing.append(rel)
            continue
        actual_size = path.stat().st_size
        if actual_size != expected_size:
            mismatched.append((rel, f"大小不匹配: 实际 {actual_size}, 预期 {expected_size}"))
            continue
        if check_hash:
            ok, reason = verify_file_integrity(
                path,
                expected_size=expected_size,
                blob_sha1=sha1,
                lfs_sha256=sha256 if isinstance(sha256, str) else None,
            )
            if not ok:
                mismatched.append((rel, reason))
                continue
        checked += 1
        total_bytes += actual_size

    ok = not missing and not mismatched
    report = {
        "ok": ok,
        "repo_type": data.get("repo_type"),
        "repo_id": data.get("repo_id"),
        "commit": data.get("commit"),
        "checked_files": checked,
        "expected_files": len(files),
        "total_bytes": total_bytes,
        "hash_checked": check_hash,
        "missing": missing,
        "mismatched": mismatched,
    }
    return ok, report
