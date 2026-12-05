"""存储根扫描预览报告的原子持久化与只读加载（领域层，Platform v2 F1）。

与 navwrite/previews.py 共用状态目录下的 nav-previews/ 子目录，使用独立前缀
`storage-sync-scan-<job_id>.json.gz`，避免与 NavPreview 数字文件名冲突；
Web 与 Worker 均可安全导入，不含任何导航层写入依赖。
"""

import gzip
import logging
import os
from datetime import timedelta
from pathlib import Path

from pydantic import ValidationError

from rdp.infra.state import StatePaths
from rdp.jobs.navwrite.errors import nav_external_error, nav_input_error
from rdp.jobs.storage_sync.models import (
    SYNC_REPORT_FORMAT_VERSION,
    SYNC_REPORT_RETENTION_DAYS,
    StorageSyncPreviewReport,
)

logger = logging.getLogger(__name__)
_RULE = "STORAGE_SYNC_REPORT"
_FILE_PREFIX = "storage-sync-scan-"
_FILE_SUFFIX = ".json.gz"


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
        temporary.unlink(missing_ok=True)
        problem = nav_external_error(
            _RULE,
            "保存存储同步扫描报告失败",
            objects=(("scan_job_id", str(report.scan_job_id)),),
        )
        raise problem from error
    _prune_expired_reports(paths, report.created_at.timestamp(), keep=target)
    return target


def read_scan_report(paths: StatePaths, scan_job_id: int) -> StorageSyncPreviewReport:
    """只读加载并校验指定扫描作业的预览报告。"""
    target = scan_report_path(paths, scan_job_id)
    try:
        raw = target.read_bytes()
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
    try:
        return StorageSyncPreviewReport.model_validate_json(gzip.decompress(raw))
    except (OSError, EOFError, ValueError, ValidationError) as error:
        problem = nav_input_error(
            _RULE,
            "存储同步扫描报告损坏或格式版本不受支持",
            expected=f"format_version={SYNC_REPORT_FORMAT_VERSION}",
            objects=(("scan_job_id", str(scan_job_id)),),
        )
        raise problem from error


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
