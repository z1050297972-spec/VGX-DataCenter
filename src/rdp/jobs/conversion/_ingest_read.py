"""转换入库的可信事实读取与暂存产物四层检查（worker 领域层，M4-04）。

数据库身份在父进程核实，存储访问沿用共享底座的逐层 O_NOFOLLOW 目录描述符与四层格式检查器。
"""

import json
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from rdp.infra.config import StorageRootConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DefectError
from rdp.jobs._staged_ingest import open_directory
from rdp.jobs.conversion._check_data import MAX_INFO_BYTES
from rdp.jobs.conversion._output_storage import record_root, staging_job_id
from rdp.jobs.conversion.check import check, diagnostic
from rdp.jobs.conversion.check_models import CheckLayer, CheckReport
from rdp.jobs.datasets.models import DatasetRow
from rdp.jobs.datasets.types import JsonObject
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


def _read(parent: int, name: str) -> JsonObject:
    """只读固定普通 JSON 文件，配置全文受既有 4MiB 预算约束。"""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(MAX_INFO_BYTES + 1)
    if len(raw) > MAX_INFO_BYTES:
        raise ValueError("入库元信息超过4MiB")
    return cast(JsonObject, json.loads(raw))


def _failed(reason: str) -> CheckReport:
    """前置转换失败时不访问产物，四层明确标记后续未检查。"""
    return CheckReport(
        result="不通过",
        layers=(
            CheckLayer(name="结构", result="不通过", diagnostics=(diagnostic("结构", reason),)),
            *(CheckLayer(name=name, result="未检查") for name in ("计数", "视频", "内容")),
        ),
    )


def _size(root: Path) -> int:
    """只累加普通文件，不跟随任何未被格式检查枚举到的额外软链接。"""
    total = 0
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.is_symlink():
                raise ValueError("产物包含软链接")
            if entry.is_dir(follow_symlinks=False):
                total += _size(Path(entry.path))
            elif entry.is_file(follow_symlinks=False):
                total += entry.stat(follow_symlinks=False).st_size
    return total


def _report(parent: int, report: CheckReport) -> None:
    """原子替换检查报告，重启重跑不留下半截 JSON；临时名固定且拒绝链接。"""
    temporary = ".入库检查.tmp"
    fd = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600, dir_fd=parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(report.model_dump_json())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, "入库检查.json", src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=parent)


def inspect_staging(
    root: Path,
    job_id: int,
    version: str,
    *,
    valid: bool,
    scratch: Path,
    output_name: str,
) -> JsonObject:
    """固定暂存目录描述符，先校验转换结果，再检查和写报告。"""
    if output_name not in ("out", "cleaned"):
        raise ValueError("产物必须是本作业 out 或 cleaned")
    if type(job_id) is not int or job_id < 1:
        raise ValueError("转换编号必须为正整数")
    identifier = str(job_id)
    # 转换可能在建立暂存之前失败；仍须落下直接不通过报告，不能继续读产物。
    with open_directory(root, ("暂存", "转换", identifier), create=not valid) as fd:
        receipt: JsonObject = _read(fd, "转换回执.json") if valid else {}
        facts: JsonObject = {"receipt": receipt, "size_bytes": None}
        if not valid or receipt.get("exit_code") != 0:
            report = _failed("转换作业未成功或工具退出码不是0")
        else:
            output_path = root / "暂存" / "转换" / identifier / output_name
            with open_directory(fd, (output_name,)) as output_fd:
                report = check(output_path, version, scratch)
                identity = os.fstat(output_fd)
                facts.update(dev=identity.st_dev, ino=identity.st_ino)
                if report.result != "不通过":
                    with open_directory(output_fd, ("meta",)) as meta:
                        facts["metadata"] = _read(meta, "info.json")
                    facts["size_bytes"] = _size(output_path)
        _report(fd, report)
        facts["report"] = report.model_dump(mode="json")
        return facts


def inspect(value: Conversion) -> JsonObject:
    """检查并写入报告；未成功或非零退出码的转换不继续读取 out。"""
    record = value.record
    valid = (
        record.state is JobState.COMPLETED
        and record.summary is not None
        and record.summary.outcome in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
        and record.tool_exit_code == 0
    )
    try:
        with TemporaryDirectory(prefix="rdp-conversion-check-") as scratch:
            return inspect_staging(
                value.root.path,
                record.job_id,
                str(record.parameters["output_format"]),
                valid=valid,
                scratch=Path(scratch),
                output_name=output_name(value) if valid else "out",
            )
    except (OSError, ValueError) as error:
        raise nav_external_error("CONVERSION_CHECK", f"入库检查失败：{error}") from error
