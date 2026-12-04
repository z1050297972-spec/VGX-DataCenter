"""下载专用的本地回执、清单文件核验与 M1 创建计划适配（worker 领域层，M2-05）。

共享的目录打开、原子写和 LeRobot 14 项提取来自 rdp.jobs._staged_ingest；
本模块集中维护下载专有的固定 commit 清单回执、文件大小核验及血缘构造。
"""

import json
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, cast

from pydantic import Field

from rdp.infra.config import StorageRootConfig
from rdp.infra.state import StatePaths
from rdp.jobs._staged_ingest import (
    atomic_json,
    file_parts,
    metadata_fields,
    open_directory,
    target_parts,
)
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.downloads.ingest_models import IngestParameters
from rdp.jobs.downloads.job import DownloadParameters
from rdp.jobs.downloads.plan import DownloadPlan
from rdp.jobs.navwrite import _ingest_creation as shared
from rdp.jobs.navwrite._create_read import Target
from rdp.jobs.navwrite.create_models import CreationValue, DatasetPreviewParameters, FirstLink
from rdp.jobs.navwrite.errors import nav_external_error, nav_input_error
from rdp.jobs.navwrite.jobs import PreviewBuild
from rdp.jobs.navwrite.models import PreviewNotice
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.navwrite.provenance import ActorStamp, LineageRecord

# 清单沿用下载计划的百万文件上界；字节预算防止损坏回执耗尽内存。
MAX_RECEIPT_BYTES = 256 * 1024 * 1024
# 与现有 meta/info.json 读取预算相同，不把大文件读进内存。
MAX_META_BYTES = 4 * 1024 * 1024


class ReceiptFile(CreationValue):
    """下载计划已筛选的一个文件。

    Attributes:
        path: 仓库相对文件路径，访问前仍逐段核对。
        size_bytes: 预期大小，非负字节数。
    """

    path: str
    size_bytes: int = Field(ge=0)


class Receipt(CreationValue):
    """只读回执，记录下载实际使用的 commit 和文件清单。

    Attributes:
        version: 本地回执版本，固定 1，不属于来源.json 格式。
        commit: 固定的 40 位小写提交散列。
        parameters: 下载时的原始参数，不包含凭据。
        files: 筛选后完整清单，不重算文件哈希。
    """

    version: Literal[1] = 1
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    parameters: DownloadParameters
    files: tuple[ReceiptFile, ...]


def receipt_path(paths: StatePaths, job_id: int) -> Path:
    """只使用内部整数作业编号定位状态文件。"""
    return paths.nav_previews / f"download-receipt-{job_id}.json"


def save_receipt(
    paths: StatePaths, job_id: int, plan: DownloadPlan, parameters: DownloadParameters
) -> None:
    """在下载前保存实际计划，入库只接受成功终态对应的这份清单。"""
    receipt = Receipt(
        commit=plan.revision.commit,
        parameters=parameters,
        files=tuple(ReceiptFile(path=file.path, size_bytes=file.size_bytes) for file in plan.files),
    )
    atomic_json(receipt_path(paths, job_id), receipt.model_dump_json())


def read_receipt(paths: StatePaths, job_id: int) -> Receipt:
    """有界读取本地回执；旧下载无回执时明确要求重新下载，不访问网络猜版本。"""
    try:
        with receipt_path(paths, job_id).open("rb") as stream:
            raw = stream.read(MAX_RECEIPT_BYTES + 1)
        if len(raw) > MAX_RECEIPT_BYTES:
            raise ValueError("回执超过预算")
        return Receipt.model_validate_json(raw)
    except (OSError, ValueError) as error:
        raise nav_input_error(
            "DOWNLOAD_INGEST",
            "下载回执缺失或损坏，请重新下载",
            objects=(("download_job_id", str(job_id)),),
        ) from error


def _file(root: Path, parts: tuple[str, ...]) -> tuple[int, os.stat_result]:
    """只打开普通文件，路径逐段确认后再读取。"""
    with open_directory(root, parts[:-1]) as parent:
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise ValueError("清单项目不是普通文件")
    return fd, info


def check_staging(root: Path, stage: str, target: str, receipt: Receipt) -> JsonObject:
    """检查暂存结构、每个文件大小和不存在的目标；不创建任何目录。"""
    stage_parts = target_parts(stage)
    with open_directory(root, stage_parts) as stage_fd:
        identity = os.fstat(stage_fd)
    try:
        with open_directory(root, target_parts(target)[:-1]) as parent:
            try:
                os.stat(target_parts(target)[-1], dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("目标路径已存在")
    except FileNotFoundError:
        pass
    # 先给出格式诊断，缺 meta/info.json 不会被误称作普通文件缺失。
    fd, _ = _file(root, (*stage_parts, "meta", "info.json"))
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(MAX_META_BYTES + 1)
    if len(raw) > MAX_META_BYTES:
        raise ValueError("meta/info.json 超过读取预算")
    loaded = cast(object, json.loads(raw))
    if not isinstance(loaded, dict):
        raise ValueError("meta/info.json 顶层必须是对象")
    metadata = cast(JsonObject, loaded)
    if not isinstance(metadata.get("codebase_version"), str):
        raise ValueError("不是 LeRobot：缺少 codebase_version")
    size = 0
    for file in receipt.files:
        fd, info = _file(root, (*stage_parts, *file_parts(file.path)))
        os.close(fd)
        if info.st_size != file.size_bytes:
            raise ValueError(
                f"清单文件大小不一致：{file.path}，实际 {info.st_size}，预期 {file.size_bytes}"
            )
        size += info.st_size
    return {
        "metadata": metadata,
        "size_bytes": size,
        "dev": identity.st_dev,
        "ino": identity.st_ino,
    }


def check_files(
    paths: StatePaths, job_id: int, root: StorageRootConfig, stage: str, target: str
) -> JsonObject:
    """读取固定下载回执，逐个检查文件而不重新计算哈希。"""
    try:
        parsed = Receipt.model_validate_json(receipt_path(paths, job_id).read_bytes())
        return check_staging(root.path, stage, target, parsed)
    except (ValueError, FileNotFoundError, NotADirectoryError, IsADirectoryError) as error:
        raise nav_input_error(
            "DOWNLOAD_INGEST_CHECK",
            str(error),
            objects=(
                ("storage_root", root.name),
                ("staging_path", stage),
                ("target_subdir", target),
            ),
        ) from error
    except OSError as error:
        raise nav_external_error(
            "DOWNLOAD_INGEST_IO",
            f"入库文件系统访问失败：{error}",
            objects=(("storage_root", root.name),),
        ) from error


def information_fields(
    receipt: Receipt, metadata: JsonObject, size_bytes: int, stamp: ActorStamp
) -> dict[str, str]:
    """从下载回执和格式元信息填 14 项，顺序来自唯一的 M1 名称表。"""
    result = metadata_fields(metadata, size_bytes)
    request = receipt.parameters
    result.update(
        {
            "数据集标识": request.repo_id,
            "地址": f"https://hf-mirror.com/datasets/{request.repo_id}/tree/{receipt.commit}",
            "信息来源与核验日期": f"hf-mirror 下载，{request.repo_id}@{receipt.commit}，{stamp.at[:10]}",
        }
    )
    return result


def filter_parameters(receipt: Receipt) -> dict[str, str | int | float | bool | None]:
    """来源参数不能嵌套列表，列表按 JSON 文本保存在现有 parameters 扩展字典里。"""
    p = receipt.parameters
    return {
        "repo_type": p.repo_type,
        "repo_id": p.repo_id,
        "commit": receipt.commit,
        "endpoint": "https://hf-mirror.com",
        "include": json.dumps(p.include, ensure_ascii=False),
        "exclude": json.dumps(p.exclude, ensure_ascii=False),
        "exclude_video": p.exclude_video,
        "exclude_cameras": json.dumps(p.exclude_cameras, ensure_ascii=False),
    }


def download_lineage(
    receipt: Receipt,
    download_job_id: int,
    stamp: ActorStamp,
    started_at: str | None,
    finished_at: str | None,
) -> LineageRecord:
    """下载时间来自作业记录；入库作业编号在确认执行时补入同一份计划的血缘记录。"""
    return LineageRecord(
        record_id=1,
        kind="下载",
        status="完整",
        note="已检查下载清单大小与 LeRobot 元信息；未做深度质检",
        inputs=(),
        outputs=({"codebase_version": None},),
        tool=None,
        config=None,
        robot_profile=None,
        parameters={
            **filter_parameters(receipt),
            "download_job_id": download_job_id,
            "ingest_job_id": None,
            "download_started_at": started_at,
            "download_finished_at": finished_at,
        },
        job_id=None,
        started_at=started_at,
        finished_at=finished_at,
        ingest_check={"checked_at": stamp.at, "result": "文件齐全且大小匹配"},
        recorded_by=stamp,
    )


@dataclass(frozen=True)
class CreationFacts:
    """已验证的入库事实，供同一份预览计划使用。

    Attributes:
        receipt: 固定下载清单与 commit。
        files: 检查返回的元信息、总字节数及目录身份。
        target: 正式位置和读取的格式版本。
        stamp: 预览提交人的 UTC 印记。
        times: 下载作业的 UTC 起止时间文本，旧记录缺失时为 None。
    """

    receipt: Receipt
    files: JsonObject
    target: Target
    stamp: ActorStamp
    times: tuple[str | None, str | None]


def build_creation(
    dependencies: NavWriteDependencies,
    parameters: IngestParameters,
    observation: CreationFacts,
    checkpoint: Callable[[], None],
) -> PreviewBuild:
    """下载身份适配到共用 M1 计划；下载的筛选提示与血缘语义保持原样。"""
    receipt = observation.receipt
    metadata = cast(JsonObject, observation.files["metadata"])
    fields = information_fields(
        receipt, metadata, int(str(observation.files["size_bytes"])), observation.stamp
    )
    creation = DatasetPreviewParameters(
        dataset_name=parameters.dataset_name or "",
        data_origin="开源下载",
        link=FirstLink(name="原始数据", target_path=observation.target.path),
        format_entries=parameters.format_entries or (),
    )
    build = shared.build_creation(
        dependencies,
        creation,
        shared.CreationFacts(
            observation.target,
            fields,
            download_lineage(
                receipt, parameters.download_job_id, observation.stamp, *observation.times
            ),
            str(metadata["codebase_version"]),
            "下载成功、清单文件齐全且大小一致、LeRobot 元信息可读、同根目标不存在；不重算哈希、不做深度质检",
            source_output=False,
        ),
        checkpoint,
    )
    request = receipt.parameters
    if any((request.include, request.exclude, request.exclude_video, request.exclude_cameras)):
        build = replace(
            build,
            report=build.report.model_copy(
                update={
                    "notices": (
                        *build.report.notices,
                        PreviewNotice(
                            code="partial_download",
                            message="部分下载：排除了或筛选了 " + str(filter_parameters(receipt)),
                            objects=(),
                        ),
                    )
                }
            ),
        )
    return replace(
        build,
        parameters={
            "input": parameters.model_dump(mode="json"),
            "fields": cast(JsonObject, fields),
        },
    )
