"""下载入库的受限存储访问与改名恢复；不改 M1 日志协议。

复用已登记挂载检查器、下载互斥锁与标准库 subprocess 的超时回收；移动意图先原子落盘，
导航变更记录决定重启后保留正式目录还是改回暂存，避免把已提交的数据错误退回。
"""

from collections.abc import Callable
from pathlib import Path
from typing import Literal

from rdp.infra.config import StorageRootConfig
from rdp.infra.state import StatePaths
from rdp.infra.storage import StorageAccessChecker
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.downloads._ingest_receipt import receipt_path
from rdp.jobs.navwrite.changes import ChangeOutcome, read_change_record
from rdp.jobs.navwrite.errors import nav_external_error, nav_input_error
from rdp.jobs.registry import StorageUse
from rdp.jobs.storage import check_storage_before_job

# 每次文件系统访问上限 30 秒；子进程退出时回收，无遗留工作线程。
INGEST_IO_TIMEOUT_S = 30.0


def access(
    action: Literal["check", "move", "restore", "probe"],
    root: StorageRootConfig,
    stage: str,
    target: str,
    receipt: Path,
) -> JsonObject:
    """进程内直接完成 NAS 检查或改名，不再每次派生独立 Python 子进程。"""
    from rdp.jobs.downloads import _ingest_child
    from rdp.jobs.downloads._ingest_receipt import Receipt

    try:
        if action == "check":
            parsed = Receipt.model_validate_json(receipt.read_bytes())
            return _ingest_child._check(root.path, stage, target, parsed)  # pyright: ignore[reportPrivateUsage]  # 理由：进程内直接复用受限校验实现。
        if action == "probe":
            return _ingest_child._probe(root.path, stage, target)  # pyright: ignore[reportPrivateUsage]  # 理由：进程内直接复用受限探测实现。
        if action == "move":
            _ingest_child._move(root.path, stage, target)  # pyright: ignore[reportPrivateUsage]  # 理由：进程内直接复用排他改名实现。
            return {}
        _ingest_child._restore(root.path, stage, target, receipt)  # pyright: ignore[reportPrivateUsage]  # 理由：进程内直接复用恢复实现。
        return {}
    except (ValueError, FileNotFoundError, NotADirectoryError, IsADirectoryError) as error:
        if action == "check":
            raise nav_input_error(
                "DOWNLOAD_INGEST_CHECK",
                str(error),
                objects=(
                    ("storage_root", root.name),
                    ("staging_path", stage),
                    ("target_subdir", target),
                ),
            ) from error
        raise nav_external_error(
            "DOWNLOAD_INGEST_IO",
            f"入库改名失败：{error}",
            objects=(("storage_root", root.name),),
        ) from error
    except OSError as error:
        raise nav_external_error(
            "DOWNLOAD_INGEST_IO",
            f"入库文件系统访问失败：{error}",
            objects=(("storage_root", root.name),),
        ) from error


def check_root(
    root: StorageRootConfig, checker: StorageAccessChecker, checkpoint: Callable[[], None]
) -> None:
    """先确认可写许可和实际挂载身份，不能把未挂载的空目录当成存储根。"""
    check_storage_before_job(
        (StorageUse(root.name, write=True),), checker=checker, checkpoint=checkpoint
    )


def committed(paths: StatePaths, job_id: int) -> bool:
    """只以 M1 的永久提交记录为准，不因之后的索引/统计失败而移动已入库数据。"""
    if not (paths.nav_changes / f"{job_id}.json.gz").exists():
        return False
    return read_change_record(paths, job_id).outcome is ChangeOutcome.COMMITTED


def check_files(
    paths: StatePaths, job_id: int, root: StorageRootConfig, stage: str, target: str
) -> JsonObject:
    """读取固定下载回执，逐个检查文件而不重新计算哈希。"""
    return access("check", root, stage, target, receipt_path(paths, job_id))
