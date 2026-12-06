"""存储根扫描预览报告的原子持久化与只读加载（领域层，Platform v2 F1）。

与 navwrite/previews.py 共用状态目录下的 nav-previews/ 子目录，使用独立前缀
`storage-sync-scan-<job_id>.json.gz`，避免与 NavPreview 数字文件名冲突；
Web 与 Worker 均可安全导入，不含任何导航层写入依赖。
"""

import gzip
import logging
import os
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from threading import Lock

from pydantic import ValidationError

from rdp.infra.state import StatePaths
from rdp.jobs.navwrite.errors import nav_external_error, nav_input_error
from rdp.jobs.navwrite.previews import RawGzipReadError, read_gzip_bounded
from rdp.jobs.storage_sync.models import (
    SYNC_REPORT_FORMAT_VERSION,
    SYNC_REPORT_RETENTION_DAYS,
    StorageSyncPreviewReport,
)

logger = logging.getLogger(__name__)
_RULE = "STORAGE_SYNC_REPORT"
_FILE_PREFIX = "storage-sync-scan-"
_FILE_SUFFIX = ".json.gz"
# 单槽内存缓存 (路径, scan_job_id, st_mtime_ns) -> 已校验报告，避免前端轮询/筛选反复解压 .json.gz。
_CACHE_LOCK = Lock()
_REPORT_CACHE_SLOT: list[tuple[tuple[str, int, int], StorageSyncPreviewReport]] = []


def scan_report_path(paths: StatePaths, scan_job_id: int) -> Path:
    """计算指定扫描作业报告的持久化路径，仅按内部整数编号寻址。"""
    if type(scan_job_id) is not int or scan_job_id < 1:
        problem = nav_input_error(_RULE, "扫描作业编号必须为正整数")
        raise problem
    return paths.nav_previews / f"{_FILE_PREFIX}{scan_job_id}{_FILE_SUFFIX}"


def write_scan_report(paths: StatePaths, report: StorageSyncPreviewReport) -> Path:
    """原子写出 gzip 压缩的扫描预览报告；允许 RESTART 重跑覆盖同编号旧文件。"""
    target = scan_report_path(paths, report.scan_job_id)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        paths.nav_previews.mkdir(parents=True, exist_ok=True)
        payload = gzip.compress(report.model_dump_json().encode("utf-8"), mtime=0)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            view = memoryview(payload)
            while view:
                view = view[os.write(descriptor, view) :]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        temporary.replace(target)
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as error:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        problem = nav_external_error(
            _RULE,
            "保存存储同步扫描报告失败",
            objects=(("scan_job_id", str(report.scan_job_id)),),
        )
        raise problem from error
    with _CACHE_LOCK:
        if _REPORT_CACHE_SLOT and _REPORT_CACHE_SLOT[0][0][1] == report.scan_job_id:
            _REPORT_CACHE_SLOT.clear()
    _prune_expired_reports(paths, report.created_at.timestamp(), keep=target)
    return target


def read_scan_report(paths: StatePaths, scan_job_id: int) -> StorageSyncPreviewReport:
    """只读加载并校验指定扫描作业的预览报告，命中单槽 (job_id, mtime_ns) 缓存时免重复解压。"""
    target = scan_report_path(paths, scan_job_id)
    try:
        st = target.stat()
    except FileNotFoundError as error:
        problem = nav_input_error(
            _RULE,
            "扫描预览报告不存在：扫描作业未完成、编号无效或已过保留期",
            objects=(("scan_job_id", str(scan_job_id)),),
        )
        raise problem from error
    except OSError as error:
        problem = nav_external_error(
            _RULE,
            "读取存储同步扫描报告失败",
            objects=(("scan_job_id", str(scan_job_id)),),
        )
        raise problem from error
    cache_key = (str(target), scan_job_id, st.st_mtime_ns)
    with _CACHE_LOCK:
        if _REPORT_CACHE_SLOT and _REPORT_CACHE_SLOT[0][0] == cache_key:
            return _REPORT_CACHE_SLOT[0][1]
    try:
        decompressed = read_gzip_bounded(target)
    except FileNotFoundError as error:
        problem = nav_input_error(
            _RULE,
            "扫描预览报告不存在：扫描作业未完成、编号无效或已过保留期",
            objects=(("scan_job_id", str(scan_job_id)),),
        )
        raise problem from error
    except RawGzipReadError as error:
        problem = nav_external_error(
            _RULE,
            "读取存储同步扫描报告失败",
            objects=(("scan_job_id", str(scan_job_id)),),
        )
        raise problem from error.cause
    except (OSError, EOFError, ValueError) as error:
        problem = nav_input_error(
            _RULE,
            "存储同步扫描报告损坏或格式版本不受支持",
            expected=f"format_version={SYNC_REPORT_FORMAT_VERSION}",
            objects=(("scan_job_id", str(scan_job_id)),),
        )
        raise problem from error
    try:
        parsed = StorageSyncPreviewReport.model_validate_json(decompressed)
    except (ValueError, ValidationError) as error:
        problem = nav_input_error(
            _RULE,
            "存储同步扫描报告损坏或格式版本不受支持",
            expected=f"format_version={SYNC_REPORT_FORMAT_VERSION}",
            objects=(("scan_job_id", str(scan_job_id)),),
        )
        raise problem from error
    with _CACHE_LOCK:
        _REPORT_CACHE_SLOT[:] = [(cache_key, parsed)]
    return parsed


def _prune_expired_reports(paths: StatePaths, now_ts: float, *, keep: Path) -> None:
    """顺手清理超过保留期的旧存储同步扫描报告，单个删除失败仅记警告。"""
    cutoff = now_ts - timedelta(days=SYNC_REPORT_RETENTION_DAYS).total_seconds()
    try:
        names = [entry.name for entry in paths.nav_previews.iterdir()]
    except OSError:
        logger.warning("无法枚举预览目录，跳过过期存储同步报告清理", exc_info=True)
        return
    for name in names:
        if not (name.startswith(_FILE_PREFIX) and name.endswith(_FILE_SUFFIX)):
            continue
        candidate = paths.nav_previews / name
        if candidate == keep:
            continue
        try:
            if candidate.stat().st_mtime < cutoff:
                candidate.unlink()
        except OSError:
            logger.warning("清理过期存储同步报告失败 name=%s", name, exc_info=True)
