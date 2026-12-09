"""第二段存储读取（领域层，M1-02、ADR0006），只读数据，不持导航锁。

标准库提供路径、JSON、有限数校验与有界并发；挂载身份核验复用 M0 检查器。
单根全量扫描按“单次 I/O 操作停滞不超过 access_timeout_s”约束（与 _size_access 一致），
避免健康 NFS 根因多子集总耗时超过 10s 被误判离线；每根结果在私有槽形成，超时立即放弃并不泄露半在线结果。
"""

import json
import logging
import math
import os
import time
from collections.abc import Callable, Iterator, Sequence
from contextvars import copy_context
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Event, Lock, Thread
from typing import cast

from rdp.infra.config import StorageRootConfig
from rdp.infra.diagnostics import (
    DIAGNOSTIC_SAMPLE_LIMIT,
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
)
from rdp.infra.storage import (
    OFFLINE_REASON_LABELS,
    STORAGE_CHECKPOINT_INTERVAL_S,
    OfflineReason,
    StorageAccessChecker,
    StorageRootStatus,
)
from rdp.infra.timeutil import ensure_utc
from rdp.jobs.datasets import _json
from rdp.jobs.datasets._issues import difference
from rdp.jobs.datasets._readonly import open_file, scan_directory
from rdp.jobs.datasets._storage_paths import (
    MAX_SYMLINKS,
    PathObservation,
    inspect_path,
    locate_path,
    references,
)
from rdp.jobs.datasets.panel import aggregate_findings, compare_source_info
from rdp.jobs.datasets.scan_types import (
    LinkCheck,
    LinkStatus,
    NavigationScan,
    SourceCheck,
    SourceStatus,
    StorageScan,
    StorageStage,
)
from rdp.jobs.datasets.types import (
    EntrySnapshot,
    Finding,
    FindingGroup,
    PanelGroup,
    PanelSeverity,
    View,
)
from rdp.storage_access.reserved import is_staging_dir

# 元信息只提取三个标量；1MiB预算足够常见特征表，防止异常文件占满worker内存。
MAX_META_BYTES = 1024 * 1024
# 索引fps_rounded使用SQLite有符号64位整数，浮点转换后也须满足此上限。
MAX_INDEX_FPS_ROUNDED = 2**63 - 1
# 同根下唯一路径只读并发上限：平滑 NFS 网络 RTT 放大效应，同时控制对 NAS 并发压力与异常时的内核阻塞线程数。
STORAGE_SCAN_IO_WORKERS = 6
# unlinked_findings 单目录枚举脉冲步长，避免每项都加互斥锁更新停滞计时。
_UNLINKED_PULSE_STRIDE = 256

logger = logging.getLogger(__name__)
_MetaTriple = tuple[str | None, float | None, str | None]


class StallMonitor:
    """追踪单根扫描各工作槽当前 I/O 操作起始时刻，按单次操作边界检测停滞超时。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._active_ops: dict[int, float] = {}

    def begin(self, slot: int) -> None:
        """标记指定工作槽进入新一轮有界 I/O 操作。"""
        with self._lock:
            self._active_ops[slot] = time.monotonic()

    def end(self, slot: int) -> None:
        """标记指定工作槽退出活跃 I/O 状态。"""
        with self._lock:
            self._active_ops.pop(slot, None)

    def is_stalled(self, now: float, timeout_s: float) -> bool:
        """任意活跃工作槽单次操作持续时长达到 timeout_s 即判定访问停滞。"""
        with self._lock:
            return any(now - started >= timeout_s for started in self._active_ops.values())


_StallMonitor = StallMonitor


def _root_access_error(name: str, error: OSError) -> ExternalError:
    """将根内非缺失类 OSError 包装为与 M0 检查器同口径的 ExternalError。"""
    actual = f"{type(error).__name__} errno={error.errno}"
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="存储检查",
                source="平台",
                objects=(DiagnosticObject(key="storage_root", value=name),),
                rule="storage.access",
                actual=actual,
                expected="挂载身份可核对且存储可访问",
                consequence="检查失败，阻止本次存储访问",
                next_step="核对挂载配置与读取权限，恢复后重新检查",
            ),
        )
    )


def _run_parallel_items[TItem, TResult](
    items: Sequence[TItem],
    worker_fn: Callable[[TItem], TResult],
    *,
    active: Callable[[], bool],
    monitor: _StallMonitor,
    root_name: str,
    max_workers: int,
) -> list[TResult] | None:
    """对去重后的多项只读检查做有界并发，每槽独立回报操作起始时刻；被放弃时返回 None。

    为什么自建极简守护线程而非 ThreadPoolExecutor：
    1. 线程名需统一以 storage- 开头以便超时回退和契约测试可追踪收口；
    2. 超时放弃后无需等待卡在内核 NFS I/O 中的单条线程即可立即返回离线结果。
    """
    if not items:
        return []
    worker_count = min(max_workers, len(items))
    if worker_count <= 1:
        single_results: list[TResult] = []
        for item in items:
            if not active():
                return None
            monitor.begin(0)
            single_results.append(worker_fn(item))
        return single_results

    results: list[TResult | None] = [None] * len(items)
    cursor_lock = Lock()
    next_index = 0
    remaining = worker_count
    done_event = Event()
    failed = Event()
    errors: list[Exception] = []

    def run_worker(slot: int) -> None:
        nonlocal next_index, remaining
        try:
            while active() and not failed.is_set():
                with cursor_lock:
                    if next_index >= len(items):
                        break
                    idx = next_index
                    next_index += 1
                monitor.begin(slot)
                results[idx] = worker_fn(items[idx])
        except Exception as error:
            with cursor_lock:
                errors.append(error)
            failed.set()
        finally:
            monitor.end(slot)
            with cursor_lock:
                remaining -= 1
                if remaining == 0:
                    done_event.set()

    # 交出协调槽 0 前先为全部工作槽预置起始时刻，确保并发期间无监控真空期且不误判槽 0 停滞。
    monitor.end(0)
    for idx in range(worker_count):
        slot = idx + 1
        monitor.begin(slot)
        Thread(
            target=copy_context().run,
            args=(run_worker, slot),
            daemon=True,
            name=f"storage-{root_name}-io-{slot}",
        ).start()

    while not done_event.wait(STORAGE_CHECKPOINT_INTERVAL_S):
        if not active():
            return None
    monitor.begin(0)
    if not active():
        return None
    if errors:
        raise errors[0]
    return [cast(TResult, item) for item in results]


def scan(
    navigation: NavigationScan,
    checker: StorageAccessChecker,
    checkpoint: Callable[[], None],
    *,
    on_root_progress: Callable[[int, int, str], None] | None = None,
) -> StorageScan:
    """逐根在M0总预算内读取，只有完成的根才接收数据块观察。"""
    sources: list[SourceCheck] = []
    roots: list[StorageRootStatus] = []
    existence: dict[str, PathObservation] = {}
    root_findings: dict[str, list[tuple[str, FindingGroup]]] = {}
    entries = tuple(entry for item in navigation.datasets for entry in item.entries)
    total_roots = len(navigation.registered_roots)
    for root_idx, root in enumerate(navigation.registered_roots, start=1):
        status, captured, paths, content = _root_read(
            root,
            navigation,
            checker,
            checkpoint,
        )
        roots.append(status)
        if status.online:
            sources.extend(captured)
            existence.update(paths)
            root_findings[root.name] = content
        else:
            sources.extend(
                SourceCheck(
                    str(entry.location.path),
                    ordinal,
                    root.name,
                    SourceStatus.OFFLINE,
                    status.checked_at,
                    None,
                    None,
                    None,
                    None,
                )
                for entry in entries
                for ordinal, source in enumerate(entry.sources)
                if Path(source.direct_path).is_relative_to(root.path)
            )
        if on_root_progress is not None:
            on_root_progress(root_idx, total_roots, root.name)
    _follow_paths(existence, roots, checker, checkpoint)
    sources.extend(
        SourceCheck(
            str(entry.location.path),
            ordinal,
            None,
            SourceStatus.UNREGISTERED,
            ensure_utc(checker.mounts.clock()),
            None,
            None,
            None,
            None,
        )
        for entry in entries
        for ordinal, source in enumerate(entry.sources)
        if not any(
            Path(source.direct_path).is_relative_to(root.path)
            for root in navigation.registered_roots
        )
    )
    sources = _follow_sources(
        navigation,
        sources,
        existence,
        roots,
        partial(_redirect_meta, checker=checker, checkpoint=checkpoint),
    )
    links, link_findings = _links(navigation, checker, existence, roots)
    findings = (
        tuple(group for root in roots if root.online for group in root_findings.get(root.name, ()))
        + _source_findings(navigation, sources)
        + _path_findings(navigation, existence, roots)
        + link_findings
        + tuple(
            ("global", group)
            for group in aggregate_findings(_offline(root) for root in roots if not root.online)
        )
    )
    return StorageScan(
        StorageStage.COMPLETED,
        tuple(roots),
        tuple(sorted(links, key=lambda item: (item.entry_path, item.ordinal))),
        tuple(sorted(sources, key=lambda item: (item.entry_path, item.ordinal))),
        _merge_findings(findings),
        sum(not root.online for root in roots),
    )


def _source_findings(
    navigation: NavigationScan, sources: list[SourceCheck]
) -> tuple[tuple[str, FindingGroup], ...]:
    """按数据集归属聚合数据块失效，样例数量复用统一诊断上限。"""
    indexed = {(item.entry_path, item.ordinal): item for item in sources}
    result: list[tuple[str, FindingGroup]] = []
    for dataset in navigation.datasets:
        findings: list[Finding] = []
        for entry in dataset.entries:
            information = next(
                (doc.payload for doc in entry.documents if doc.name == "数据集信息.json"), None
            )
            for ordinal, source in enumerate(entry.sources):
                observed = indexed.get((str(entry.location.path), ordinal))
                # 补读与超时降级完成后才比；直接取本轮规范载荷，不依赖索引迁移。
                if (
                    entry.location.view is View.TASK
                    and source.format == "lerobot"
                    and information is not None
                    and observed is not None
                    and observed.status is SourceStatus.AVAILABLE
                    and observed.meta_checked_at is not None
                ):
                    findings.extend(
                        compare_source_info(
                            entry,
                            observed,
                            robot_model=information.get("robot_model"),
                            fps=information.get("fps"),
                        )
                    )
                if observed and observed.status is SourceStatus.UNREGISTERED:
                    findings.append(
                        difference(
                            entry,
                            "SOURCE_OUTSIDE_STORAGE",
                            (
                                f"sources[{ordinal}].direct_path",
                                source.direct_path,
                                "数据块位于已登记存储根内",
                            ),
                            group=PanelGroup.DISK,
                        )
                    )
                if observed and observed.status is SourceStatus.MISSING:
                    findings.append(
                        difference(
                            entry,
                            "SOURCE_MISSING",
                            (
                                f"sources[{ordinal}].direct_path",
                                source.direct_path,
                                "数据块当前路径存在",
                            ),
                            group=PanelGroup.DISK,
                        )
                    )
                if (
                    observed
                    and observed.codebase_version
                    and source.version
                    and observed.codebase_version.removeprefix("v")
                    != source.version.removeprefix("v")
                ):
                    findings.append(
                        difference(
                            entry,
                            "SOURCE_VERSION_MISMATCH",
                            (
                                f"sources[{ordinal}].version",
                                observed.codebase_version,
                                source.version,
                            ),
                            group=PanelGroup.DISK,
                        )
                    )
        owner = (
            "dataset:" + dataset.dataset_id
            if dataset.dataset_id
            else "entry:" + str(dataset.entries[0].location.path)
        )
        result.extend((owner, group) for group in aggregate_findings(findings))
    return tuple(result)


def _sources(
    entries: tuple[EntrySnapshot, ...],
    root: Path,
    checker: StorageAccessChecker,
    name: str,
    active: Callable[[], bool],
    monitor: _StallMonitor,
    paths: dict[str, PathObservation],
) -> tuple[list[SourceCheck], bool]:
    """只处理本根的数据块，按 direct_path 去重并复用到 paths；返回结果与是否已完成热身探活。

    为什么先单条探活首个需要读取 meta/info.json 的路径再并发：
    NFS 挂载在服务端故障时可能根目录 stat 仍命中内核属性缓存，直到首次 open/read 才阻塞；
    先单条验证真实文件读取畅通，可保证异常时最多只有 1 条内核调用进入阻塞，不放大 D 态线程数。
    """
    unique_needs_meta: dict[str, bool] = {}
    for entry in entries:
        for source in entry.sources:
            path = Path(source.direct_path)
            if not path.is_relative_to(root):
                continue
            unique_needs_meta[source.direct_path] = (
                unique_needs_meta.get(source.direct_path, False) or source.format == "lerobot"
            )
    if not unique_needs_meta:
        return [], False

    items = list(unique_needs_meta.items())
    # 优先挑选首个 lerobot 路径做单条文件读取热身；无 lerobot 时取首项做路径热身。
    probe_idx = next((idx for idx, (_, needs_meta) in enumerate(items) if needs_meta), 0)
    probe_item = items[probe_idx]
    rest_items = [item for idx, item in enumerate(items) if idx != probe_idx]

    def probe_one(item: tuple[str, bool]) -> tuple[str, PathObservation, _MetaTriple]:
        direct_path, needs_meta = item
        observed = inspect_path(Path(direct_path), root)
        exists = observed.exists is True
        meta = _meta(observed.resolved, root) if exists and needs_meta else (None, None, None)
        return direct_path, observed, meta

    if not active():
        return [], False
    monitor.begin(0)
    first_result = probe_one(probe_item)
    if not active():
        return [], True

    probed_by_path: dict[str, tuple[PathObservation, _MetaTriple]] = {
        first_result[0]: (first_result[1], first_result[2])
    }
    paths[first_result[0]] = first_result[1]

    if rest_items:
        batch = _run_parallel_items(
            rest_items,
            probe_one,
            active=active,
            monitor=monitor,
            root_name=name,
            max_workers=STORAGE_SCAN_IO_WORKERS,
        )
        if batch is None:
            return [], True
        for direct_path, observed, meta in batch:
            probed_by_path[direct_path] = (observed, meta)
            paths[direct_path] = observed

    result: list[SourceCheck] = []
    for entry in entries:
        for ordinal, source in enumerate(entry.sources):
            if not active():
                return result, True
            cached = probed_by_path.get(source.direct_path)
            if cached is None:
                continue
            observed, cached_meta = cached
            exists = observed.exists is True
            meta = cached_meta if exists and source.format == "lerobot" else (None, None, None)
            now = ensure_utc(checker.mounts.clock())
            result.append(
                SourceCheck(
                    str(entry.location.path),
                    ordinal,
                    None if observed.exists is None else name,
                    SourceStatus.UNREGISTERED
                    if observed.exists is None
                    else SourceStatus.AVAILABLE
                    if exists
                    else SourceStatus.MISSING,
                    now,
                    *meta,
                    now if exists and source.format == "lerobot" else None,
                )
            )
    return result, True


def _meta(path: Path, root: Path) -> tuple[str | None, float | None, str | None]:
    """有界读取结构化元信息，兼容 UTF-8 BOM 并拒绝 NaN/Inf，坏JSON和未知标量不伪造筛选值。"""
    try:
        observed = inspect_path(path / "meta/info.json", root)
        if observed.exists is not True:
            return None, None, None
        with open_file(observed.resolved) as stream:
            raw = stream.read(MAX_META_BYTES + 1)
        if len(raw) > MAX_META_BYTES:
            return None, None, None
        value: object = json.loads(
            raw.decode("utf-8-sig"),
            parse_float=_json.finite_number,
            parse_constant=_json.finite_number,
        )
    except (OSError, UnicodeDecodeError, ValueError):
        return None, None, None
    if not isinstance(value, dict):
        return None, None, None
    data = cast(dict[str, object], value)
    return (
        _label(data.get("robot_type")),
        _fps(data.get("fps")),
        _label(data.get("codebase_version")),
    )


def _label(value: object) -> str | None:
    """null、unknown和空字符串统一为未知，并转义孤立代理码点。"""
    if not isinstance(value, str) or not value.strip() or value.lower() == "unknown":
        return None
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _links(
    navigation: NavigationScan,
    checker: StorageAccessChecker,
    existence: dict[str, PathObservation],
    roots: list[StorageRootStatus],
) -> tuple[tuple[LinkCheck, ...], tuple[tuple[str, FindingGroup], ...]]:
    """用第一段readlink快照比较声明，不二次读取导航以免混合代次。"""
    links: list[LinkCheck] = []
    groups: list[tuple[str, FindingGroup]] = []
    for dataset in navigation.datasets:
        findings: list[Finding] = []
        for entry in dataset.entries:
            path = str(entry.location.path)
            fp = next(item for item in dataset.fingerprint.entries if item.path == path)
            actual = {link.name: link.target for link in fp.links}
            for ordinal, link in enumerate(entry.links):
                target = actual.get(link.name)
                actual_target = (
                    str(Path(dataset.fingerprint.nav_root) / path / target)
                    if target is not None
                    else link.source_path
                )
                observed = existence.get(actual_target)
                resolved = observed.resolved if observed else Path(actual_target)
                root = next(
                    (
                        root
                        for root in navigation.registered_roots
                        if resolved.is_relative_to(root.path)
                    ),
                    None,
                )
                if (
                    root is not None
                    and not next(item for item in roots if item.name == root.name).online
                ):
                    links.append(
                        LinkCheck(
                            path,
                            ordinal,
                            root.name,
                            LinkStatus.OFFLINE,
                            ensure_utc(checker.mounts.clock()),
                        )
                    )
                    continue
                target = actual.get(link.name)
                status = LinkStatus.AVAILABLE
                if link.name not in actual:
                    status = LinkStatus.MISSING
                elif (
                    target is None
                    or str(Path(dataset.fingerprint.nav_root) / path / target) != link.source_path
                    and (
                        existence.get(actual_target) is None
                        or existence.get(actual_target) != existence.get(link.source_path)
                    )
                ):
                    status = LinkStatus.MISMATCH
                if status is not LinkStatus.AVAILABLE:
                    findings.append(
                        difference(
                            entry,
                            "LINK_DECLARATION_MISMATCH",
                            ("links." + link.name, target, link.source_path),
                            group=PanelGroup.DISK,
                        )
                    )
                actual_target = (
                    str(Path(dataset.fingerprint.nav_root) / path / target)
                    if target is not None
                    else link.source_path
                )
                status, disk_findings = _link_disk(
                    entry, link.name, existence, status, actual_target
                )
                findings.extend(disk_findings)
                links.append(
                    LinkCheck(
                        path,
                        ordinal,
                        root.name if root else None,
                        status,
                        ensure_utc(checker.mounts.clock()),
                    )
                )
            findings.extend(
                _extra_links(entry, actual, roots, Path(dataset.fingerprint.nav_root), existence)
            )
        if dataset.entries:
            owner = (
                "dataset:" + dataset.dataset_id
                if dataset.dataset_id
                else "entry:" + str(dataset.entries[0].location.path)
            )
            groups.extend((owner, group) for group in aggregate_findings(findings))
    return tuple(links), tuple(groups)


def _inspect_requested_paths(
    config: StorageRootConfig,
    navigation: NavigationScan,
    nav_root: Path | None,
    paths: dict[str, PathObservation],
    *,
    warmed_up: bool,
    active: Callable[[], bool],
    monitor: _StallMonitor,
    pulse: Callable[[], None],
) -> bool:
    """补检尚未命中的根内引用路径与导航层链接目标；被放弃返回 False。"""
    pending_root_paths: list[str] = []
    pending_nav_paths: list[str] = []
    seen_pending: set[str] = set()
    for value in _requested_paths(navigation):
        if value in paths or value in seen_pending:
            continue
        seen_pending.add(value)
        target = Path(value)
        if target.is_relative_to(config.path):
            pending_root_paths.append(value)
        elif nav_root is not None and target.is_relative_to(nav_root):
            pending_nav_paths.append(value)

    if pending_root_paths:
        rest_root_paths = pending_root_paths
        if not warmed_up and len(pending_root_paths) > 1:
            pulse()
            first_path = pending_root_paths[0]
            paths[first_path] = inspect_path(Path(first_path), config.path)
            rest_root_paths = pending_root_paths[1:]
        if not active():
            return False
        inspected = _run_parallel_items(
            rest_root_paths,
            lambda value: (value, inspect_path(Path(value), config.path)),
            active=active,
            monitor=monitor,
            root_name=config.name,
            max_workers=STORAGE_SCAN_IO_WORKERS,
        )
        if inspected is None:
            return False
        for value, observed in inspected:
            paths[value] = observed

    if nav_root is not None:
        for value in pending_nav_paths:
            if not active():
                return False
            pulse()
            paths[value] = inspect_path(Path(value), nav_root)
    return active()


def _execute_root_scan(
    config: StorageRootConfig,
    navigation: NavigationScan,
    checker: StorageAccessChecker,
    *,
    active: Callable[[], bool],
    monitor: _StallMonitor,
    pulse: Callable[[], None],
) -> tuple[list[SourceCheck], dict[str, PathObservation], list[tuple[str, FindingGroup]]] | None:
    """在单根独立扫描线程内依次执行源块去重扫描、路径补检与目录内容核对。"""
    entries = tuple(entry for item in navigation.datasets for entry in item.entries)
    nav_root = Path(navigation.datasets[0].fingerprint.nav_root) if navigation.datasets else None
    pulse()
    paths: dict[str, PathObservation] = {}
    captured, warmed_up = _sources(
        entries, config.path, checker, config.name, active, monitor, paths
    )
    if not active():
        return None
    if not _inspect_requested_paths(
        config,
        navigation,
        nav_root,
        paths,
        warmed_up=warmed_up,
        active=active,
        monitor=monitor,
        pulse=pulse,
    ):
        return None
    content = _root_content(entries, paths, active, pulse)
    if not active():
        return None
    return captured, paths, content


def _root_read(
    config: StorageRootConfig,
    navigation: NavigationScan,
    checker: StorageAccessChecker,
    checkpoint: Callable[[], None],
) -> tuple[
    StorageRootStatus, list[SourceCheck], dict[str, PathObservation], list[tuple[str, FindingGroup]]
]:
    """先用 M0 核验挂载与根可达性，再在按单次 I/O 停滞计时的独立线程内完成整根去重扫描。"""
    base_status = checker.check(config.name, checkpoint=checkpoint)
    if not base_status.online:
        return base_status, [], {}, []

    completed = Event()
    abandoned = Event()
    monitor = _StallMonitor()
    outcome: list[
        tuple[list[SourceCheck], dict[str, PathObservation], list[tuple[str, FindingGroup]]]
        | Exception
    ] = []

    def active() -> bool:
        return not abandoned.is_set()

    def pulse() -> None:
        monitor.begin(0)

    def run() -> None:
        try:
            scanned = _execute_root_scan(
                config, navigation, checker, active=active, monitor=monitor, pulse=pulse
            )
            if scanned is not None:
                outcome.append(scanned)
        except (ExternalError, DefectError) as error:
            outcome.append(error)
        except OSError as error:
            outcome.append(_root_access_error(config.name, error))
        except Exception as error:
            outcome.append(DefectError() if not isinstance(error, DefectError) else error)
        finally:
            monitor.end(0)
            completed.set()

    monitor.begin(0)
    Thread(
        target=copy_context().run,
        args=(run,),
        daemon=True,
        name=f"storage-{config.name}",
    ).start()
    timeout_s = checker.options.access_timeout_s
    try:
        while not completed.wait(STORAGE_CHECKPOINT_INTERVAL_S):
            checkpoint()
            if monitor.is_stalled(time.monotonic(), timeout_s):
                abandoned.set()
                logger.warning(
                    "存储访问超时，按离线处理 storage_root=%s timeout_s=%s",
                    config.name,
                    timeout_s,
                )
                return (
                    StorageRootStatus(
                        config.name,
                        config.path,
                        config.writable,
                        False,
                        OfflineReason.TIMEOUT,
                        ensure_utc(checker.mounts.clock()),
                    ),
                    [],
                    {},
                    [],
                )
        checkpoint()
    finally:
        # 无论完成、超时还是取消都关闭后续读取；已进入内核的迟到调用返回后直接丢弃。
        abandoned.set()

    if not outcome:
        raise DefectError()
    result = outcome[0]
    if isinstance(result, Exception):
        raise result
    captured, paths, content = result
    final_status = replace(base_status, checked_at=ensure_utc(checker.mounts.clock()))
    return final_status, captured, paths, content


def _offline(root: StorageRootStatus) -> Finding:
    """每个不可访问根只给一条顶部诊断，不把它展开成大量断链。"""
    return Finding(
        PanelGroup.STORAGE,
        PanelSeverity.ACTION_REQUIRED,
        Diagnostic(
            level=DiagnosticLevel.ERROR,
            category=DiagnosticCategory.EXTERNAL,
            stage="存储检查",
            source="平台",
            objects=(DiagnosticObject(key="storage_root", value=root.name),),
            rule="STORAGE_OFFLINE",
            actual=OFFLINE_REASON_LABELS[root.reason] if root.reason else "离线",
            expected="登记挂载源在线且访问未超时",
            consequence="跳过此根的磁盘检查，保留已有大小；链接标为存储根离线",
            next_step="检查挂载来源与连接，恢复后重新扫描",
        ),
    )


def _path_findings(
    navigation: NavigationScan, paths: dict[str, PathObservation], roots: list[StorageRootStatus]
) -> tuple[tuple[str, FindingGroup], ...]:
    """只对已完成检查的路径生成发现，离线根没有观察就跳过。"""
    result: list[tuple[str, FindingGroup]] = []
    for dataset in navigation.datasets:
        findings: list[Finding] = []
        for entry in dataset.entries:
            for reference in references(entry):
                observed = paths.get(reference.path)
                if (
                    observed is not None
                    and observed.exists is False
                    and not any(
                        not root.online
                        and (
                            Path(reference.path).is_relative_to(root.path)
                            or observed.resolved.is_relative_to(root.path)
                        )
                        for root in roots
                    )
                ):
                    findings.append(
                        difference(
                            entry,
                            reference.rule,
                            (reference.field, reference.path, "引用路径存在"),
                            group=PanelGroup.DISK,
                            notice=reference.notice,
                        )
                    )
        if dataset.entries:
            owner = (
                "dataset:" + dataset.dataset_id
                if dataset.dataset_id
                else "entry:" + str(dataset.entries[0].location.path)
            )
            result.extend((owner, group) for group in aggregate_findings(findings))
    return tuple(result)


def _root_content(
    entries: tuple[EntrySnapshot, ...],
    paths: dict[str, PathObservation],
    active: Callable[[], bool],
    pulse: Callable[[], None],
) -> list[tuple[str, FindingGroup]]:
    """只扫规范入口的子目录链接根，格式视图有意筛选的子集不报遗漏。"""
    result: list[tuple[str, FindingGroup]] = []
    for entry in entries:
        if entry.location.view is not View.TASK:
            continue
        excluded = tuple(
            Path(ref.path) for ref in references(entry) if ref.rule == "EXCLUDED_PATH_MISSING"
        )
        covered = tuple(Path(link.source_path) for link in entry.links) + excluded
        for value in entry.dataset_roots:
            if not active():
                return result
            observed = paths.get(value)
            root = Path(value)
            if (
                observed is None
                or observed.exists is not True
                or any(root.is_relative_to(path) for path in covered)
            ):
                continue
            owner = (
                "dataset:" + entry.dataset_id
                if entry.dataset_id
                else "entry:" + str(entry.location.path)
            )
            result.extend(
                (owner, group)
                for group in aggregate_findings(
                    unlinked_findings(entry, root, covered, active, pulse)
                )
            )
    return result


def unlinked_findings(
    entry: EntrySnapshot,
    root: Path,
    covered: tuple[Path, ...],
    active: Callable[[], bool],
    pulse: Callable[[], None],
) -> Iterator[Finding]:
    """只枚举一层并用预计算的精确/祖先集合 O(1) 判定覆盖关系，每 256 项刷新一次停滞脉冲。"""
    pulse()
    exact_covered = frozenset(covered)
    if root in exact_covered or any(parent in exact_covered for parent in root.parents):
        return
    ancestors_of_covered = frozenset(parent for link in covered for parent in link.parents)
    with scan_directory(root) as stream:
        for idx, child in enumerate(stream, start=1):
            if not active():
                return
            if idx % _UNLINKED_PULSE_STRIDE == 0:
                pulse()
            if is_staging_dir(child.name):
                continue
            path = root / child.name
            if path in exact_covered or path in ancestors_of_covered:
                continue
            yield difference(
                entry,
                "ROOT_CONTENT_UNLINKED",
                ("dataset_roots", str(path), "内容被链接或登记为排除"),
                group=PanelGroup.DISK,
                notice=True,
            )


def _fps(value: object) -> float | None:
    """有限正FPS才参与筛选；整数过大不能让float转换或SQLite整数索引溢出。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # fps_rounded持久化为SQLite有符号64位整数；超过该上限无法形成合法筛选值。
    if not 0 < value < MAX_INDEX_FPS_ROUNDED:
        return None
    number = float(value)
    return number if math.isfinite(number) and int(number + 0.5) <= MAX_INDEX_FPS_ROUNDED else None


def _link_disk(
    entry: EntrySnapshot,
    name: str,
    existence: dict[str, PathObservation],
    status: LinkStatus,
    target: str,
) -> tuple[LinkStatus, list[Finding]]:
    """路径检查只消费成功根的观察，不在诊断计算期间做I/O。"""
    findings: list[Finding] = []
    observed = existence.get(target)
    if observed is None or observed.exists is None:
        status = LinkStatus.UNREGISTERED
        findings.append(
            difference(
                entry,
                "LINK_OUTSIDE_STORAGE",
                (
                    "links." + name,
                    str(observed.resolved) if observed else target,
                    "目标realpath位于已登记存储根内",
                ),
                group=PanelGroup.DISK,
            )
        )
    resolved = observed.resolved if observed else Path(target)
    if status is not LinkStatus.UNREGISTERED and not any(
        resolved.is_relative_to(Path(root_path)) for root_path in entry.dataset_roots
    ):
        findings.append(
            difference(
                entry,
                "LINK_OUTSIDE_DATASET_ROOTS",
                ("links." + name, str(resolved), entry.dataset_roots),
                group=PanelGroup.DISK,
            )
        )
    if status is not LinkStatus.MISSING and observed is not None and observed.exists is False:
        status = LinkStatus.BROKEN
        findings.append(
            difference(
                entry,
                "LINK_BROKEN",
                ("links." + name, target, "在线存储根中的链接目标存在"),
                group=PanelGroup.DISK,
            )
        )
    return status, findings


def _extra_links(
    entry: EntrySnapshot,
    actual: dict[str, str | None],
    roots: list[StorageRootStatus],
    nav_root: Path,
    existence: dict[str, PathObservation],
) -> list[Finding]:
    """未声明的实际链接仍归③组；离线目标的检查延后。"""
    findings: list[Finding] = []
    for name in actual.keys() - {link.name for link in entry.links}:
        target = actual[name]
        if target and any(
            Path(os.path.normpath(nav_root / str(entry.location.path) / target)).is_relative_to(
                root.path
            )
            and not root.online
            for root in roots
        ):
            continue
        findings.append(
            difference(
                entry,
                "LINK_DECLARATION_MISMATCH",
                ("links." + name, target, "在links[]中登记"),
                group=PanelGroup.DISK,
            )
        )
        if target is not None:
            _, disk = _link_disk(
                entry,
                name,
                existence,
                LinkStatus.AVAILABLE,
                os.path.normpath(nav_root / str(entry.location.path) / target),
            )
            findings.extend(disk)
    return findings


def _follow_paths(
    paths: dict[str, PathObservation],
    roots: list[StorageRootStatus],
    checker: StorageAccessChecker,
    checkpoint: Callable[[], None],
) -> None:
    """跨根只在目标根身份通过后继续，额外访问仍经M0预算，循环链最多40次。"""
    for _ in range(MAX_SYMLINKS):
        changed = False
        for key, value in tuple(paths.items()):
            if value.exists is not None:
                continue
            value = replace(
                value, resolved=locate_path(value.resolved, tuple(root.path for root in roots))
            )
            paths[key] = value
            root = next((root for root in roots if value.resolved.is_relative_to(root.path)), None)
            if root is None or not root.online:
                continue
            known = paths.get(str(value.resolved))
            if known is None or known.exists is None:
                status, known = _redirect_read(root, value.resolved, checker, checkpoint)
                roots[roots.index(root)] = status
                if known is None:
                    continue
            paths[key] = known
            changed = True
        if not changed:
            break


def _redirect_read(
    root: StorageRootStatus,
    path: Path,
    checker: StorageAccessChecker,
    checkpoint: Callable[[], None],
) -> tuple[StorageRootStatus, PathObservation | None]:
    """跨根解析用独立结果槽，未完成结果不外泄。"""
    result: list[PathObservation] = []

    def access(base: Path) -> None:
        checker.access(base)
        result.append(inspect_path(path, base))

    status = replace(checker, access=access).check(root.name, checkpoint=checkpoint)
    return status, result[0] if status.online else None


def _follow_sources(
    navigation: NavigationScan,
    sources: list[SourceCheck],
    paths: dict[str, PathObservation],
    roots: list[StorageRootStatus],
    read_meta: Callable[
        [StorageRootStatus, Path],
        tuple[StorageRootStatus, tuple[str | None, float | None, str | None]],
    ],
) -> list[SourceCheck]:
    """跨根数据块在实际根的访问预算内补元信息；离线覆盖先前部分观察。"""
    entries = {
        str(entry.location.path): entry
        for dataset in navigation.datasets
        for entry in dataset.entries
    }
    # 同轮跨根补读按 (root.name, resolved) 去重，避免多视图共享同一跨根软链重复读取 meta/info.json。
    redirect_meta_cache: dict[tuple[str, Path], _MetaTriple] = {}
    result: list[SourceCheck] = []
    for source in sources:
        record = entries[source.entry_path].sources[source.ordinal]
        observed = paths.get(record.direct_path)
        root = next(
            (
                root
                for root in roots
                if (observed.resolved if observed else Path(record.direct_path)).is_relative_to(
                    root.path
                )
            ),
            None,
        )
        if root is None:
            result.append(source)
        elif not root.online:
            result.append(
                replace(
                    source,
                    storage_root_name=root.name,
                    status=SourceStatus.OFFLINE,
                    checked_at=root.checked_at,
                    robot_type=None,
                    fps=None,
                    codebase_version=None,
                    meta_checked_at=None,
                )
            )
        elif observed and observed.exists is True and source.status is SourceStatus.UNREGISTERED:
            cache_key = (root.name, observed.resolved)
            if record.format != "lerobot":
                status, meta = root, (None, None, None)
            elif cache_key in redirect_meta_cache:
                status, meta = root, redirect_meta_cache[cache_key]
            else:
                status, meta = read_meta(root, observed.resolved)
                if status.online:
                    redirect_meta_cache[cache_key] = meta
            roots[roots.index(root)] = status
            result.append(
                SourceCheck(
                    source.entry_path,
                    source.ordinal,
                    root.name,
                    SourceStatus.AVAILABLE if status.online else SourceStatus.OFFLINE,
                    status.checked_at,
                    *meta,
                    status.checked_at if status.online and record.format == "lerobot" else None,
                )
            )
        elif observed and observed.exists is False:
            result.append(
                replace(
                    source,
                    storage_root_name=root.name,
                    status=SourceStatus.MISSING,
                    robot_type=None,
                    fps=None,
                    codebase_version=None,
                    meta_checked_at=None,
                )
            )
        else:
            result.append(source)
    # 后续跨根补读可能使一个已观察过的根超时；最终统一降级，避免半在线快照。
    offline = {root.name: root for root in roots if not root.online}
    return [
        replace(
            source,
            status=SourceStatus.OFFLINE,
            checked_at=offline[source.storage_root_name].checked_at,
            robot_type=None,
            fps=None,
            codebase_version=None,
            meta_checked_at=None,
        )
        if source.storage_root_name in offline
        else source
        for source in result
    ]


def _redirect_meta(
    root: StorageRootStatus,
    path: Path,
    checker: StorageAccessChecker,
    checkpoint: Callable[[], None],
) -> tuple[StorageRootStatus, tuple[str | None, float | None, str | None]]:
    """跨根meta读取和原根一样走超时，迟到值不进入索引。"""
    result: list[tuple[str | None, float | None, str | None]] = []

    def access(base: Path) -> None:
        checker.access(base)
        result.append(_meta(path, base))

    status = replace(checker, access=access).check(root.name, checkpoint=checkpoint)
    return status, result[0] if status.online else (None, None, None)


def _requested_paths(navigation: NavigationScan) -> Iterator[str]:
    """按快照提取请求路径，根内去重；实际链接目标也参加检查。"""
    for dataset in navigation.datasets:
        for entry in dataset.entries:
            yield from (source.direct_path for source in entry.sources)
            yield from (reference.path for reference in references(entry))
            yield from (link.source_path for link in entry.links)
        for entry in dataset.fingerprint.entries:
            for link in entry.links:
                if link.target is not None:
                    yield str(Path(dataset.fingerprint.nav_root) / entry.path / link.target)


def _merge_findings(
    groups: tuple[tuple[str, FindingGroup], ...],
) -> tuple[tuple[str, FindingGroup], ...]:
    """合并跨根的已聚合计数，样例沿用统一上限，不能从有限样例重算总数。"""
    result: dict[tuple[str, PanelGroup, PanelSeverity, str, str], FindingGroup] = {}
    for owner, group in groups:
        current = group.diagnostics
        key = owner, group.group, group.severity, current.source, current.rule
        prior = result.get(key)
        if prior is None:
            result[key] = group
            continue
        old = prior.diagnostics
        result[key] = replace(
            group,
            diagnostics=replace(
                current,
                total=old.total + current.total,
                error_count=old.error_count + current.error_count,
                warning_count=old.warning_count + current.warning_count,
                samples=(old.samples + current.samples)[:DIAGNOSTIC_SAMPLE_LIMIT],
            ),
        )
    return tuple((key[0], result[key]) for key in sorted(result))
