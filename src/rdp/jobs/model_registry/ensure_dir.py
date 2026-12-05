"""模型架构目录准备作业（model_arch_ensure_dir，RecoveryMode.RESTART，M2-B）。

负责在已登记且可写的权重存储根下安全创建 `<root.path>/<base_rel_dir>`（及可选 `weights_rel_dir`），
逐层防软链逃逸，成功后原子更新 `dir_status='ready'` 并写入操作审计日志。
"""

from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from rdp.accounts.types import Role
from rdp.audit.records import append_operation
from rdp.audit.types import (
    OPS_AUDIT_CONTEXT,
    AuditValues,
    ObjectRef,
    OperationDetails,
    OperationEvent,
    OperationResult,
    OperationType,
)
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DefectError
from rdp.infra.storage import OFFLINE_REASON_LABELS
from rdp.infra.timeutil import ensure_utc
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.model_registry.dependencies import (
    MODEL_ARCH_ENSURE_DIR_NAME,
    MODEL_ARCH_ENSURE_DIR_TYPE,
    ModelRegistryDependencies,
    job_external_error,
    job_input_error,
    resolve_job_actor,
    safe_resolve_subdir,
)
from rdp.jobs.registry import JobDefinition
from rdp.jobs.types import ExecutionMode, JobProgress, RecoveryMode
from rdp.models.models import ModelArchitectureRow
from rdp.models.service import resolve_arch_weights_rel_dir
from rdp.storage_access.models import StorageRootRow, StorageUsageKind

_WEIGHT_USAGES = frozenset({StorageUsageKind.MODEL_WEIGHTS.value, StorageUsageKind.MIXED.value})


class EnsureArchDirParameters(BaseModel):
    """创建模型架构物理目录作业参数。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    arch_id: int = Field(strict=True, ge=1)


@dataclass(frozen=True)
class EnsureArchDirExecutor:
    """绑定 Worker 依赖的架构目录创建执行器；Web 侧传 None。"""

    dependencies: ModelRegistryDependencies | None

    def execute(self, context: ExecutionContext) -> None:
        """校验架构绑定、存储根在线与可写性，防软链安全建目录并在终态事务更新状态。"""
        deps = self.dependencies
        params = context.parameters
        if (
            deps is None
            or not isinstance(params, EnsureArchDirParameters)
            or context.mode not in {ExecutionMode.FRESH, ExecutionMode.RESTART}
        ):
            raise DefectError()

        context.reporter.check_cancelled()
        with session_scope(deps.engine, read_only=True) as session:
            arch = session.get(ModelArchitectureRow, params.arch_id)
            if arch is None:
                raise job_input_error(
                    stage="创建模型架构目录",
                    field="arch_id",
                    actual=f"模型架构 #{params.arch_id} 不存在",
                    expected="已登记的模型架构编号",
                )
            if not arch.storage_root_name or not arch.base_rel_dir:
                raise job_input_error(
                    stage="创建模型架构目录",
                    field="storage_root_name",
                    actual=f"模型架构「{arch.name}」尚未配置权重存储根与基础目录",
                    expected="已绑定权重存储根和相对基础目录的模型架构",
                )
            root = session.get(StorageRootRow, arch.storage_root_name)
            if root is None:
                raise job_input_error(
                    stage="创建模型架构目录",
                    field="storage_root_name",
                    actual=f"存储根「{arch.storage_root_name}」不存在",
                    expected="已登记的动态存储根",
                )
            if root.usage_kind not in _WEIGHT_USAGES:
                raise job_input_error(
                    stage="创建模型架构目录",
                    field="storage_root_name",
                    actual=f"存储根「{root.name}」用途为 {root.usage_kind}，不允许创建权重目录",
                    expected="usage_kind 为 model_weights 或 mixed 的存储根",
                )
            if not root.writable:
                raise job_input_error(
                    stage="创建模型架构目录",
                    field="storage_root_name",
                    actual=f"存储根「{root.name}」为只读，无法创建目录",
                    expected="writable=True 的权重存储根",
                )
            root_name = root.name
            root_path = Path(root.path)
            base_rel_dir = arch.base_rel_dir
            weights_rel_dir = arch.weights_rel_dir
            arch_slug = arch.slug
            arch_name = arch.name
            spec_version = arch.spec_version

        status = deps.storage.check(root_name, checkpoint=context.reporter.check_cancelled)
        now = ensure_utc(context.clock.now())
        if not status.online:
            with session_scope(deps.engine) as session:
                row = session.get(ModelArchitectureRow, params.arch_id)
                if row is not None:
                    row.dir_status = "offline"
                    row.dir_checked_at = now
            reason_label = (
                OFFLINE_REASON_LABELS[status.reason] if status.reason is not None else "离线"
            )
            raise job_external_error(
                stage="创建模型架构目录",
                key="storage_root",
                value=root_name,
                rule="storage.offline",
                actual=f"目标权重存储根「{root_name}」当前离线：{reason_label}",
                expected="存储根在线且挂载健康",
            )

        context.reporter.check_cancelled()
        base_target = safe_resolve_subdir(
            root_path, base_rel_dir, create_missing=True, stage="创建模型架构目录"
        )
        effective_rel = resolve_arch_weights_rel_dir(base_rel_dir, weights_rel_dir)
        final_target = base_target
        if effective_rel is not None and effective_rel != base_rel_dir:
            final_target = safe_resolve_subdir(
                root_path, effective_rel, create_missing=True, stage="创建模型架构目录"
            )

        checked_at = ensure_utc(context.clock.now())

        def _commit_ready(session: Session) -> None:
            row = session.get(ModelArchitectureRow, params.arch_id)
            if row is None:
                return
            row.dir_status = "ready"
            row.dir_checked_at = checked_at
            row.updated_at = checked_at
            actor = resolve_job_actor(session, context.job_id)
            append_operation(
                session,
                OperationEvent(
                    occurred_at=checked_at,
                    actor=actor,
                    operation=OperationType.UPDATE_MODEL_ARCHITECTURE,
                    target=ObjectRef("model_architecture", str(row.arch_id), arch_name[:64]),
                    result=OperationResult.SUCCESS,
                    failure_category=None,
                    context=OPS_AUDIT_CONTEXT,
                    details=OperationDetails(
                        before=AuditValues(arch_slug=arch_slug, storage_root_name=root_name),
                        after=AuditValues(
                            arch_slug=arch_slug,
                            storage_root_name=root_name,
                            storage_path=(effective_rel or base_rel_dir)[:512],
                            spec_version=spec_version,
                        ),
                    ),
                ),
            )

        context.save_on_success(_commit_ready)
        context.reporter.artifact(str(final_target))
        context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name="创建模型架构目录",
                done=1,
                total=1,
                unit="目录",
                total_items=1,
                failed_items=0,
                warning_count=0,
            )
        )


def build_ensure_dir_definition(
    dependencies: ModelRegistryDependencies | None,
) -> JobDefinition:
    """构造 model_arch_ensure_dir 作业定义，Web 侧传 None 仅作提交参数校验。"""
    return JobDefinition(
        type_name=MODEL_ARCH_ENSURE_DIR_TYPE,
        display_name=MODEL_ARCH_ENSURE_DIR_NAME,
        parameters_model=EnsureArchDirParameters,
        recovery_mode=RecoveryMode.RESTART,
        execute=EnsureArchDirExecutor(dependencies).execute,
        submission_role=Role.MEMBER,
    )
