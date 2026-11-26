"""转换入库的可信事实读取：数据库身份在父进程，存储和报告在受限子进程。"""

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from rdp.infra.config import StorageRootConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DefectError
from rdp.jobs.conversion._output_storage import record_root, staging_job_id
from rdp.jobs.conversion._pika_receipt import PIKA_CONVERT_TYPE
from rdp.jobs.conversion._process import run_bounded
from rdp.jobs.datasets.models import DatasetRow
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.downloads._ingest_access import INGEST_IO_TIMEOUT_S
from rdp.jobs.navwrite.errors import nav_external_error, nav_input_error
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.records import find_job
from rdp.jobs.types import JobRecord, JobState


@dataclass(frozen=True)
class Conversion:
    """固定的转换身份与唯一可写根，名称来自当前输入索引。

    Attributes:
        record: 原转换作业和实际起止时间。
        root: 由参数及实际产物精确定位的登记可写根。
        input_name: 输入数据集的当前名称。
        input_entry: 输入规范入口的导航相对路径。
    """

    record: JobRecord
    root: StorageRootConfig
    input_name: str
    input_entry: str


def conversion(deps: NavWriteDependencies, identifier: int) -> Conversion:
    """只定位已登记转换与输入，不读取产物或把客户端路径当授权。"""
    with session_scope(deps.rescan.engine, read_only=True) as session:
        record = find_job(session, identifier)
        if not record.type_name.startswith("convert_") and record.type_name != "agibot_g2_task":
            raise nav_input_error("CONVERSION_INGEST", "对象不是转换作业")
        dataset = session.get(DatasetRow, str(record.parameters["dataset_id"]))
        if dataset is None or dataset.canonical_entry_path is None:
            raise nav_input_error("CONVERSION_INGEST", "输入数据集没有唯一规范入口")
        name, entry = dataset.name, dataset.canonical_entry_path
    root = record_root(deps.rescan.roots, record)
    if deps.rescan.storage is None:
        raise DefectError()
    return Conversion(record, root, name, entry)


def output_name(value: Conversion) -> str:
    """优先使用结果或唯一产物记录；只有清洗前历史作业仅记 stage 时兼容 out。"""
    progress = value.record.progress
    result = progress.conversion if progress is not None else None
    stage = value.root.path / "暂存/转换" / str(staging_job_id(value.record))
    if result is None:
        recorded = {
            path.name
            for path in (stage / "out", stage / "cleaned")
            if str(path) in value.record.artifacts
        }
        if len(recorded) == 1:
            return recorded.pop()
        if len(recorded) > 1:
            raise nav_input_error("CONVERSION_INGEST", "历史记录包含多个产物，无法确定最终位置")
        if value.record.parameters.get("cleaning_preview_job_id") is not None:
            raise nav_input_error("CONVERSION_INGEST", "转换缺少产物结果")
        return "out"
    path = Path(result.output_path)
    if path not in (stage / "out", stage / "cleaned"):
        raise nav_input_error("CONVERSION_INGEST", "产物路径越出本作业暂存目录")
    return path.name


def staging_relative(value: Conversion) -> str:
    """导出创建预览、移动与回滚共用的固定产物相对路径。"""
    return f"暂存/转换/{staging_job_id(value.record)}/{output_name(value)}"


def inspect(value: Conversion) -> JsonObject:
    """检查并写入报告；未成功或非零退出码的转换不继续读取 out。"""
    record = value.record
    valid = (
        record.state is JobState.COMPLETED
        and record.summary is not None
        and record.summary.outcome in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
        and record.tool_exit_code == 0
    )
    digest = _pika_digest(value)
    command = (
        sys.executable,
        "-m",
        "rdp.jobs.conversion._ingest_child",
        str(value.root.path),
        str(record.job_id),
        str(record.parameters["output_format"]),
        "1" if valid else "0",
    )
    try:
        with TemporaryDirectory(prefix="rdp-conversion-check-") as scratch:
            stdout, stderr, code = run_bounded(
                (
                    *command,
                    scratch,
                    output_name(value) if valid else "out",
                    *((digest,) if digest is not None else ()),
                )
            )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise nav_external_error("CONVERSION_CHECK", "检查或回收进程超时") from error
    if code:
        raise nav_external_error("CONVERSION_CHECK", stderr.decode(errors="replace")[-4096:])
    return cast(JsonObject, json.loads(stdout))


def _pika_digest(value: Conversion) -> str | None:
    """仅历史非 Pika 作业可省略摘要；Pika 缺摘要传空串并由子进程拒绝。"""
    if value.record.type_name != PIKA_CONVERT_TYPE:
        return None
    progress = value.record.progress
    result = progress.conversion if progress is not None else None
    return (result.receipt_sha256 or "") if result is not None else ""


def move_pika(value: Conversion, target: str, move: JsonObject) -> bool:
    """Pika 在隔离子进程复核后改名；其他工具返回 False 并走既有通道。"""
    digest = _pika_digest(value)
    if digest is None:
        return False
    if output_name(value) != "out":
        raise nav_input_error("PIKA_INGEST", "Pika 产物必须位于本作业的 out")
    command = (
        sys.executable,
        "-m",
        "rdp.jobs.conversion._ingest_child",
        "move-pika",
        str(value.root.path),
        str(value.record.job_id),
        target,
        digest,
        str(move["dev"]),
        str(move["ino"]),
    )
    try:
        _, stderr, code = run_bounded(command, timeout_s=INGEST_IO_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise nav_external_error("PIKA_INGEST", "复核或改名失败或超时") from error
    if code:
        raise nav_external_error("PIKA_INGEST", stderr.decode(errors="replace")[-4096:])
    return True
