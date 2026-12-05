"""下载暂存清理的类型登记与 worker 执行边界；Web 不访问存储根。"""

import fcntl
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, override

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from rdp.infra.db.connection import create_database_engine, session_scope
from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
)
from rdp.infra.ids import JOB_TYPE_KEY_PATTERN
from rdp.infra.state import DATABASE_FILENAME, state_paths
from rdp.jobs.downloads.coordination import download_guard, open_lock
from rdp.jobs.downloads.job import DownloadDependencies, DownloadExecutor
from rdp.jobs.downloads.plan import resolve_download_roots
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.models import JobRow
from rdp.jobs.registry import StorageUse
from rdp.jobs.storage import check_storage_before_job
from rdp.jobs.types import JobProgress

logger = logging.getLogger(__name__)
# 清理超时上限，单位秒。
DELETE_TIMEOUT_SECONDS = 300.0
_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class DeleteParameters(BaseModel):
    """只允许平台的规范仓库身份，绝不接受绝对路径。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    storage_root: str = Field(pattern=f"^{JOB_TYPE_KEY_PATTERN}$")
    repo_type: Literal["dataset", "model"]
    repo_id: str = Field(pattern=r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
    commit_prefix: str = Field(pattern=r"^[0-9a-f]{12}$")

    @field_validator("repo_id")
    @classmethod
    def _valid_repo_id(cls, value: str) -> str:
        """拒绝特殊目录段，避免绕过安全仓库路径。"""
        if any(part in (".", "..") for part in value.split("/")):
            raise ValueError("非法仓库编号")
        return value


def remove_staging(
    state_path: Path, root_path: Path, job_id: int, parameters: DeleteParameters
) -> int:
    """在互斥锁内验证作业及并发状态，再安全删除指定暂存目录。"""
    try:
        return _remove(state_path, root_path, job_id, parameters)
    except Exception:
        logger.warning("暂存清理失败或存在冲突 job_id=%s", job_id, exc_info=True)
        return 1


def _remove(state_path: Path, root_path: Path, job_id: int, parameters: DeleteParameters) -> int:
    """锁内复核数据库后通过目录描述符删除，不跟随软链接。"""
    fd = open_lock(state_path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        engine = create_database_engine(state_path / DATABASE_FILENAME)
        try:
            with session_scope(engine, read_only=True) as session:
                record = session.get(JobRow, job_id)
                if (
                    record is None
                    or record.type_name != "download_staging_delete"
                    # 作业未领取、已取消或结束时不再实施删除。
                    or record.state != "running"
                    or record.submitter_id is None
                    or record.parameters != parameters.model_dump(mode="json")
                ):
                    return 1
                downloads = session.scalars(select(JobRow).where(JobRow.type_name == "download"))
                fields = ("storage_root", "repo_type", "repo_id")
                for row in downloads:
                    if all(
                        row.parameters.get(key) == getattr(parameters, key) for key in fields
                    ) and (row.job_id > job_id or row.state in ("queued", "running", "cancelling")):
                        return 1
        finally:
            engine.dispose()
        if not shutil.rmtree.avoids_symlink_attacks:
            return 1
        namespace, name = parameters.repo_id.split("/")
        descriptors = [os.open(root_path, _FLAGS)]
        try:
            for part in ("暂存", "下载", parameters.repo_type, namespace):
                descriptors.append(os.open(part, _FLAGS, dir_fd=descriptors[-1]))
            shutil.rmtree(f"{name}@{parameters.commit_prefix}", dir_fd=descriptors[-1])
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
        return 0
    finally:
        os.close(fd)


class ProtectedDownloadExecutor(DownloadExecutor):
    """在既有下载执行前取得与清理共享的状态目录锁。"""

    @override
    def execute(self, context: ExecutionContext) -> None:
        """在暂存互斥保护下执行既有下载契约。"""
        if self.dependencies is None:
            raise DefectError()
        with download_guard(self.dependencies.plan.config.state_dir, context):
            super().execute(context)


@dataclass(frozen=True)
class StagingDeleteExecutor:
    """绑定 worker 的可信根配置和有界检查器。

    Attributes:
        dependencies: worker 下载依赖；Web 登记时为 None。
    """

    dependencies: DownloadDependencies | None

    def execute(self, context: ExecutionContext) -> None:
        """校验可写根并在状态锁保护下安全删除指定下载暂存目录。"""
        if self.dependencies is None or not isinstance(context.parameters, DeleteParameters):
            raise DefectError()
        plan = self.dependencies.plan
        parameters = context.parameters
        available_roots = resolve_download_roots(plan.checker, plan.checker.mounts.roots)
        roots = [root for root in available_roots if root.name == parameters.storage_root]
        if len(roots) != 1:
            raise DefectError()
        check_storage_before_job(
            (StorageUse(parameters.storage_root, write=True),),
            checker=plan.checker,
            checkpoint=context.reporter.check_cancelled,
        )
        paths = state_paths(plan.config, ())
        code = remove_staging(paths.root, roots[0].path, context.job_id, parameters)
        if code != 0:
            raise ExternalError(
                (
                    Diagnostic(
                        level=DiagnosticLevel.ERROR,
                        category=DiagnosticCategory.EXTERNAL,
                        stage="清理下载暂存",
                        source="平台",
                        objects=(
                            DiagnosticObject(key="storage_root", value=parameters.storage_root),
                            DiagnosticObject(key="repo_id", value=parameters.repo_id),
                        ),
                        rule="download.staging_delete",
                        actual="暂存清理失败或存在冲突",
                        expected="暂存目录未被占用且可删除",
                        consequence="暂存目录未删除",
                        next_step="检查作业状态和存储根权限后重试",
                    ),
                )
            )
        context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name="清理下载暂存",
                done=1,
                total=1,
                unit="目录",
                total_items=1,
                failed_items=0,
                warning_count=0,
            )
        )
