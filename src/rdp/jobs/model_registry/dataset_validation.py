"""数据集检查作业。Worker 只发布子集根目录的 report.json，12 项检查和报告格式归独立工具。"""

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from rdp.accounts.types import Role
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
    InputError,
)
from rdp.infra.fs_readonly import scan_directory
from rdp.infra.state import StatePaths
from rdp.jobs._readonly_validation import readonly_validation_diagnostic
from rdp.jobs._staged_ingest import atomic_bytes, atomic_json, open_directory
from rdp.jobs.dataset_browser.schemas import DatasetId
from rdp.jobs.datasets.models import DatasetRow, LinkRow, SourceRow
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.lerobot_validator import ValidatorRun
from rdp.jobs.model_registry.dependencies import (
    DATASET_VALIDATION_NAME,
    DATASET_VALIDATION_TYPE,
    ModelRegistryDependencies,
    job_external_error,
    resolve_job_actor,
)
from rdp.jobs.registry import JobDefinition, StorageUse
from rdp.jobs.storage import check_storage_before_job
from rdp.jobs.types import JobProgress, RecoveryMode
from rdp.storage_access.acl import (
    readable_root_names,
    storage_access_denied,
    writable_root_names,
)
from rdp.storage_access.models import StorageRootRow
from rdp.storage_access.reserved import HIDDEN_OR_TRASH_PREFIXES


class DatasetValidationParameters(BaseModel):
    """前端只提交登记编号与时间步长/视频帧率偏差比例，实际物理路径由 Worker 解析。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    dataset_id: DatasetId
    rate_tol: float = Field(strict=True, ge=0.0, lt=1.0, allow_inf_nan=False)


def discover_lerobot_subsets(directory: Path, checkpoint: Callable[[], None]) -> Iterator[Path]:
    """遍历容器，遇到子集即停止下钻。保留缺少 info.json 的损坏子集交给工具判定。"""
    pending = [directory]
    while pending:
        current = pending.pop()
        checkpoint()
        with scan_directory(current) as entries:
            children = [
                item.name
                for item in entries
                if not item.name.startswith(HIDDEN_OR_TRASH_PREFIXES)
                and item.is_dir(follow_symlinks=False)
            ]
        if "meta" in children and ("data" in children or (current / "meta/info.json").is_file()):
            yield current
        else:
            pending.extend(current / name for name in sorted(children, reverse=True))


def _locations_path(paths: StatePaths, job_id: int) -> Path:
    return paths.root / "validation-reports" / f"{job_id}.json"


def report_locations(paths: StatePaths, job_id: int, readable: frozenset[str]) -> list[str]:
    """状态目录只记成功发布的链接名和相对路径，原文通过文件查看器按当前权限读取。"""
    path = _locations_path(paths, job_id)
    if not path.exists():
        return []
    locations = cast(dict[str, list[str]], json.loads(path.read_text(encoding="utf-8")))
    return sorted(item for root, items in locations.items() if root in readable for item in items)


@dataclass(frozen=True)
class DatasetValidationExecutor:
    """检查可见的 LeRobot 数据块，不触碰模型架构和历史准入表。"""

    dependencies: ModelRegistryDependencies | None

    def execute(self, context: ExecutionContext) -> None:
        """逐子集运行，单个工具失败不覆盖旧文件，也不妨碍其余子集执行。"""
        deps = self.dependencies
        params = context.parameters
        if deps is None or not isinstance(params, DatasetValidationParameters):
            raise DefectError()
        checkpoint = context.reporter.check_cancelled
        with session_scope(deps.engine, read_only=True) as session:
            actor = resolve_job_actor(session, context.job_id)
            if actor.account_id is None:
                raise storage_access_denied("数据集检查需要有写权限的提交账号")
            readable = readable_root_names(session, account_id=actor.account_id)
            writable = writable_root_names(session, account_id=actor.account_id)
            entry = session.scalar(
                select(DatasetRow.canonical_entry_path).where(
                    DatasetRow.dataset_id == params.dataset_id
                )
            )
            links = session.execute(
                select(LinkRow.name, LinkRow.source_path)
                .where(LinkRow.entry_path == entry)
                .order_by(LinkRow.ordinal)
            ).all()
            formats = {
                row.direct_path: row.format
                for row in session.scalars(select(SourceRow).where(SourceRow.entry_path == entry))
            }
        roots = sorted(
            deps.storage.resolved_roots(), key=lambda root: len(root.path.parts), reverse=True
        )
        targets: dict[Path, tuple[str, Path, str]] = {}
        for name, source in links:
            if formats.get(source) not in (None, "lerobot"):
                continue
            directory = Path(source)
            root = next((r for r in roots if directory.is_relative_to(r.path)), None)
            if root is None or root.name not in readable:
                continue
            if ".." in directory.parts:
                raise storage_access_denied(f"数据链接 {name} 不可写，无法保存 report.json")
            # 区分「存储根本身登记为只读」与「可写存储根但当前账号缺乏读写权限」，避免误导联系管理员授权。
            if not root.writable:
                raise InputError(
                    (
                        readonly_validation_diagnostic(
                            stage=DATASET_VALIDATION_NAME,
                            root_names=(root.name,),
                            dataset_id=params.dataset_id,
                            link_name=name,
                            directory=directory,
                        ),
                    )
                )
            if root.name not in writable:
                raise storage_access_denied(f"数据链接 {name} 不可写，无法保存 report.json")
            check_storage_before_job(
                (StorageUse(root.name, write=True),), checker=deps.storage, checkpoint=checkpoint
            )
            try:
                with open_directory(root.path, directory.relative_to(root.path).parts):
                    for subset in discover_lerobot_subsets(directory, checkpoint):
                        relative = Path(name) / subset.relative_to(directory) / "report.json"
                        targets.setdefault(subset, (root.name, root.path, str(relative)))
            except OSError as error:
                raise _io_error(name, error, directory=directory) from error
        if not targets:
            raise job_external_error(
                stage=DATASET_VALIDATION_NAME,
                key="dataset_id",
                value=params.dataset_id,
                rule="dataset_validation.no_subset",
                actual="未找到可检查的 LeRobot 子集",
                expected="登记链接下包含 LeRobot 目录",
                next_step="检查数据集的目录结构与登记链接",
            )

        validator = ValidatorRun(deps.nav_root, context)
        locations: dict[str, list[str]] = {}
        failed = 0
        for index, (subset, (root_name, root_path, location)) in enumerate(targets.items(), 1):
            checkpoint()
            try:
                content = validator.inspect(subset, rate_tol=params.rate_tol)
                checkpoint()
                # 检查可能耗时数小时。发布时再次确认写权限，并锁定目录描述符，避免跟随被替换的软链。
                with session_scope(deps.engine, read_only=True) as session:
                    if root_name not in writable_root_names(session, account_id=actor.account_id):
                        root_row = session.get(StorageRootRow, root_name)
                        if root_row is not None and not root_row.writable:
                            raise InputError(
                                (
                                    readonly_validation_diagnostic(
                                        stage=DATASET_VALIDATION_NAME,
                                        root_names=(root_name,),
                                        dataset_id=params.dataset_id,
                                        link_name=Path(location).parts[0],
                                        directory=subset,
                                    ),
                                )
                            )
                        raise storage_access_denied("存储根写权限已撤销，无法保存报告")
                with open_directory(root_path, subset.relative_to(root_path).parts) as fd:
                    atomic_bytes(Path(f"/proc/self/fd/{fd}/report.json"), content)
                locations.setdefault(root_name, []).append(location)
            except (InputError, ExternalError, OSError) as error:
                failed += 1
                failure = (
                    _io_error(location, error, directory=subset)
                    if isinstance(error, OSError)
                    else error
                )
                for diagnostic in failure.diagnostics:
                    context.reporter.diagnostic(diagnostic)
            context.reporter.report(
                JobProgress(
                    stage_index=1,
                    stage_count=1,
                    stage_name=DATASET_VALIDATION_NAME,
                    done=index,
                    total=len(targets),
                    unit="子集",
                    total_items=index,
                    failed_items=failed,
                    warning_count=0,
                )
            )
        atomic_json(
            _locations_path(deps.paths, context.job_id), json.dumps(locations, ensure_ascii=False)
        )


def _io_error(location: str, error: OSError, *, directory: Path | None = None) -> ExternalError:
    objects: list[DiagnosticObject] = [DiagnosticObject(key="path", value=location)]
    if directory is not None:
        objects.append(DiagnosticObject(key="directory", value=str(directory)))
    if error.errno is not None:
        objects.append(DiagnosticObject(key="errno", value=str(error.errno)))
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage=DATASET_VALIDATION_NAME,
                source="平台",
                objects=tuple(objects),
                rule="dataset_validation.io",
                actual=f"子集 {directory or location} 读写异常（{type(error).__name__}）：{error}",
                expected="子集可读且允许原子写入 report.json",
                consequence="此子集检查未能完成或未能写入报告（已有 report.json 保持原样）",
                next_step="检查出错子集路径权限、挂载状态与磁盘空间后重试",
            ),
        )
    )


def build_dataset_validation_definition(
    dependencies: ModelRegistryDependencies | None,
) -> JobDefinition:
    """登记仅按数据集编号提交的后台检查。"""
    return JobDefinition(
        type_name=DATASET_VALIDATION_TYPE,
        display_name=DATASET_VALIDATION_NAME,
        parameters_model=DatasetValidationParameters,
        recovery_mode=RecoveryMode.RESTART,
        execute=DatasetValidationExecutor(dependencies).execute,
        submission_role=Role.MEMBER,
    )
