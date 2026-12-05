"""作业全链路存储根 ACL 资源提取、Web 过滤与 Worker 执行前二次复验。

统一从作业类型声明、参数字典、级联引用作业与保存预览中提取涉及的读写存储根、路径与数据集，
确保 Web 提交/列表/详情/日志/取消/重跑与 Worker 执行前复验遵循同一套权限口径。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from rdp.accounts.errors import AuthorizationError
from rdp.accounts.models import AccountRow
from rdp.accounts.types import Role
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
)
from rdp.infra.state import StatePaths
from rdp.jobs.datasets.lineage_models import DatasetLineageRow
from rdp.jobs.datasets.models import DatasetRow
from rdp.jobs.models import JobRow
from rdp.jobs.navwrite.models import SetLinkStep
from rdp.jobs.navwrite.previews import read_preview
from rdp.jobs.registry import JobDefinition
from rdp.jobs.types import JobRecord
from rdp.models.models import ModelArchitectureRow
from rdp.storage_access.acl import (
    can_read_root,
    can_write_root,
    has_dynamic_storage_roots,
    is_acl_enforced_for_member,
    is_path_readable,
    is_path_writable,
    readable_root_names,
    require_dataset_visible,
    require_path_readable,
    require_path_writable,
    require_root_readable,
    require_root_writable,
    resolve_dataset_access,
    storage_access_denied,
)

# 级联追查关联作业的最大深度，防止异常循环引用。
_MAX_REFERENCE_DEPTH = 6
# 将 storage_root 参数按写入权限校验的作业类型集合。
_STORAGE_ROOT_WRITE_TYPES = frozenset(
    {
        "download",
        "download_preview",
        "download_ingest_preview",
        "download_ingest_apply",
        "download_staging_delete",
    }
)
_PREVIEW_APPLY_TYPES = frozenset({"nav_write_apply", "download_ingest_apply"})
# 存储同步扫描与应用属于全局管理员专属作业，成员无权查看或执行（即使 writes_navigation=True）。
_ADMIN_ONLY_SYNC_TYPES = frozenset({"storage_sync_scan", "storage_sync_apply"})
_JOB_REF_KEYS = (
    "preview_job_id",
    "preview_id",
    "download_job_id",
    "source_job_id",
    "scan_job_id",
    "run_job_id",
    "resume_from_job_id",
)


@dataclass(frozen=True)
class JobAccessRequirements:
    """单条作业在提交、查看或执行时所涉全部存储根、路径与数据集集合。"""

    read_roots: frozenset[str] = frozenset()
    write_roots: frozenset[str] = frozenset()
    read_paths: frozenset[str] = frozenset()
    write_paths: frozenset[str] = frozenset()
    dataset_ids: frozenset[str] = frozenset()


def _parse_job_ref(value: object) -> int | None:
    """将作业引用字段规范化为正整数编号，忽略非整数或布尔值。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


def _extend_non_empty_strs(target: set[str], value: object) -> None:
    """将列表或元组中的非空字符串加入目标集合，降低参数解析分支复杂度。"""
    if not isinstance(value, (list, tuple)):
        return
    for item in cast(list[object] | tuple[object, ...], value):
        if isinstance(item, str) and item:
            target.add(item)


def _collect_direct_fields(
    session: Session,
    type_name: str,
    parameters: Mapping[str, object],
    *,
    read_roots: set[str],
    write_roots: set[str],
    read_paths: set[str],
    dataset_ids: set[str],
) -> None:
    """从单层作业参数中提取直接声明的存储根、路径与数据集编号。"""
    raw_storage_root = parameters.get("storage_root")
    if isinstance(raw_storage_root, str) and raw_storage_root:
        if type_name in _STORAGE_ROOT_WRITE_TYPES:
            write_roots.add(raw_storage_root)
        else:
            read_roots.add(raw_storage_root)

    _extend_non_empty_strs(read_roots, parameters.get("root_names"))

    raw_output_root = parameters.get("output_root")
    if isinstance(raw_output_root, str) and raw_output_root:
        write_roots.add(raw_output_root)

    raw_dataset_id = parameters.get("dataset_id")
    if isinstance(raw_dataset_id, str) and raw_dataset_id:
        dataset_ids.add(raw_dataset_id)

    for list_key in ("dataset_ids", "input_dataset_ids"):
        _extend_non_empty_strs(dataset_ids, parameters.get(list_key))

    for path_key in ("old_prefix", "new_prefix", "target_path", "source_path", "input_path"):
        raw_path = parameters.get(path_key)
        if isinstance(raw_path, str) and raw_path.startswith("/"):
            read_paths.add(raw_path)

    raw_link = parameters.get("link")
    if isinstance(raw_link, Mapping):
        target = cast(Mapping[str, object], raw_link).get("target_path")
        if isinstance(target, str) and target.startswith("/"):
            read_paths.add(target)

    # 模型架构目录创建需绑定根 read_write；权重扫描默认需 read，开启 auto_register 需 read_write。
    _collect_model_job_roots(
        session, type_name, parameters, read_roots=read_roots, write_roots=write_roots
    )

    # 人工血缘删除记录时，若该记录关联禁访数据集，同样纳入数据集校验集合。
    if type_name == "nav_lineage_preview" and parameters.get("action") == "remove":
        record_id = _parse_job_ref(parameters.get("record_id"))
        if isinstance(raw_dataset_id, str) and raw_dataset_id and record_id is not None:
            linked = session.scalars(
                select(DatasetLineageRow.input_dataset_id).where(
                    DatasetLineageRow.dataset_id == raw_dataset_id,
                    DatasetLineageRow.record_id == record_id,
                )
            )
            for item in linked:
                dataset_ids.add(item)


def _collect_model_job_roots(
    session: Session,
    type_name: str,
    parameters: Mapping[str, object],
    *,
    read_roots: set[str],
    write_roots: set[str],
) -> None:
    """为模型架构目录准备与权重扫描作业解析目标绑定存储根的读写需求。"""
    if type_name not in {"model_arch_ensure_dir", "model_weights_scan"}:
        return
    arch_id = _parse_job_ref(parameters.get("arch_id"))
    if arch_id is None:
        return
    arch = session.get(ModelArchitectureRow, arch_id)
    if arch is None or not arch.storage_root_name:
        return
    if type_name == "model_arch_ensure_dir" or parameters.get("auto_register") is True:
        write_roots.add(arch.storage_root_name)
    else:
        read_roots.add(arch.storage_root_name)


def extract_job_requirements(
    session: Session,
    type_name: str,
    parameters: Mapping[str, object],
    *,
    definition: JobDefinition | None = None,
    paths: StatePaths | None = None,
) -> JobAccessRequirements:
    """递归提取作业（含级联引用的预览/下载/转换作业及保存预览文件）涉及的全部 ACL 目标。"""
    read_roots: set[str] = set()
    write_roots: set[str] = set()
    read_paths: set[str] = set()
    write_paths: set[str] = set()
    dataset_ids: set[str] = set()
    visited_jobs: set[int] = set()

    if definition is not None:
        for use in definition.storage:
            if use.write:
                write_roots.add(use.name)
            else:
                read_roots.add(use.name)

    def walk(current_type: str, current_params: Mapping[str, object], depth: int) -> None:
        if depth > _MAX_REFERENCE_DEPTH:
            return
        _collect_direct_fields(
            session,
            current_type,
            current_params,
            read_roots=read_roots,
            write_roots=write_roots,
            read_paths=read_paths,
            dataset_ids=dataset_ids,
        )
        for key in _JOB_REF_KEYS:
            ref_id = _parse_job_ref(current_params.get(key))
            if ref_id is None or ref_id in visited_jobs:
                continue
            visited_jobs.add(ref_id)
            if (
                key in {"preview_job_id", "preview_id"}
                and paths is not None
                and current_type in _PREVIEW_APPLY_TYPES
            ):
                _collect_saved_preview(
                    paths, ref_id, dataset_ids=dataset_ids, read_paths=read_paths
                )
            ref_job = session.get(JobRow, ref_id)
            if ref_job is not None:
                walk(ref_job.type_name, ref_job.parameters, depth + 1)

    walk(type_name, parameters, 0)
    return JobAccessRequirements(
        read_roots=frozenset(read_roots),
        write_roots=frozenset(write_roots),
        read_paths=frozenset(read_paths),
        write_paths=frozenset(write_paths),
        dataset_ids=frozenset(dataset_ids),
    )


def _collect_saved_preview(
    paths: StatePaths,
    preview_job_id: int,
    *,
    dataset_ids: set[str],
    read_paths: set[str],
) -> None:
    """在预览文件可读时补充提取计划中的数据集编号与链接目标路径；损坏/缺失交由后续主流程报错。"""
    try:
        preview = read_preview(paths, preview_job_id)
    except Exception:
        return
    dataset_ids.update(preview.plan.dataset_ids)
    for step in preview.plan.steps:
        if isinstance(step, SetLinkStep) and step.after_target.startswith("/"):
            read_paths.add(step.after_target)


def is_job_visible(
    session: Session,
    *,
    type_name: str,
    parameters: Mapping[str, object],
    account_id: int,
    role: str | None = None,
    definition: JobDefinition | None = None,
    paths: StatePaths | None = None,
) -> bool:
    """判断指定作业对当前账号是否可见（读视角：全部关联根/路径可读且关联数据集可见）。"""
    if not is_acl_enforced_for_member(session, account_id=account_id, role=role):
        return True
    if type_name in _ADMIN_ONLY_SYNC_TYPES:
        return False
    req = extract_job_requirements(
        session, type_name, parameters, definition=definition, paths=paths
    )
    all_roots = req.read_roots | req.write_roots
    if all_roots:
        readable = readable_root_names(session, account_id=account_id, role=role)
        if not all_roots <= readable:
            return False
    for path in req.read_paths | req.write_paths:
        if not is_path_readable(session, path, account_id=account_id, role=role):
            return False
    if req.dataset_ids:
        existing = tuple(
            ds_id for ds_id in req.dataset_ids if session.get(DatasetRow, ds_id) is not None
        )
        if existing:
            scopes = resolve_dataset_access(session, existing, account_id=account_id, role=role)
            if any(not scopes[ds_id].visible for ds_id in existing):
                return False
    return True


def require_job_visible(
    session: Session,
    *,
    job_id: int,
    type_name: str,
    parameters: Mapping[str, object],
    account_id: int,
    role: str | None = None,
    definition: JobDefinition | None = None,
    paths: StatePaths | None = None,
) -> None:
    """校验作业对当前账号可见，无权时抛出 HTTP 403 AuthorizationError。"""
    if not is_job_visible(
        session,
        type_name=type_name,
        parameters=parameters,
        account_id=account_id,
        role=role,
        definition=definition,
        paths=paths,
    ):
        raise storage_access_denied(
            "当前账号无权查看或操作涉及禁访存储根或数据集的作业",
            stage="作业权限校验",
            objects=(DiagnosticObject(key="job_id", value=str(job_id)),),
        )


def require_job_submittable(
    session: Session,
    *,
    type_name: str,
    parameters: Mapping[str, object],
    account_id: int,
    role: str | None = None,
    definition: JobDefinition | None = None,
    paths: StatePaths | None = None,
) -> None:
    """校验当前账号具备提交/重跑该作业所需的全部读写存储根、路径与数据集权限。"""
    if not is_acl_enforced_for_member(session, account_id=account_id, role=role):
        return
    req = extract_job_requirements(
        session, type_name, parameters, definition=definition, paths=paths
    )
    for root_name in sorted(req.write_roots):
        require_root_writable(session, root_name, account_id=account_id, role=role)
    for root_name in sorted(req.read_roots):
        require_root_readable(session, root_name, account_id=account_id, role=role)
    for path in sorted(req.write_paths):
        require_path_writable(session, path, account_id=account_id, role=role)
    for path in sorted(req.read_paths):
        require_path_readable(session, path, account_id=account_id, role=role)
    for ds_id in sorted(req.dataset_ids):
        if session.get(DatasetRow, ds_id) is not None:
            require_dataset_visible(session, ds_id, account_id=account_id, role=role)


def recheck_worker_job_acl(
    engine: Engine,
    paths: StatePaths,
    record: JobRecord,
    definition: JobDefinition,
    *,
    parameters: Mapping[str, object] | None = None,
) -> None:
    """Worker 领取并执行作业前的集中式权限二次复验钩子。

    规则：
    - 系统定时作业（submitted_by.account_id is None）直接放行；
    - storage_roots 表为空时向后兼容放行；
    - 提交人账号不存在或已停用：结构化五段诊断失败终止；
    - 提交人当前为启用的 administrator：直接放行；
    - 提交人当前为 member：校验角色未越权执行管理员作业，并复验全部涉及的读写存储根、路径与数据集权限。
    """
    submitter_id = record.submitted_by.account_id
    if submitter_id is None:
        return
    effective_params = record.parameters if parameters is None else parameters
    with session_scope(engine, read_only=True) as session:
        if not has_dynamic_storage_roots(session):
            return
        account = session.get(AccountRow, submitter_id)
        if account is None:
            raise _worker_acl_denied(record, "提交人账号已不存在，无法确认执行权限")
        if account.status != "enabled":
            raise _worker_acl_denied(record, "提交人账号已停用，终止执行该作业")
        if account.role == "administrator":
            return
        if definition.submission_role is Role.ADMINISTRATOR and (
            not definition.writes_navigation or record.type_name in _ADMIN_ONLY_SYNC_TYPES
        ):
            raise _worker_acl_denied(record, "提交人角色已变更为普通成员，无权执行管理员作业")
        req = extract_job_requirements(
            session,
            record.type_name,
            effective_params,
            definition=definition,
            paths=paths,
        )
        _verify_member_requirements(session, record, submitter_id, account.role, req)


def _verify_member_requirements(
    session: Session,
    record: JobRecord,
    submitter_id: int,
    role: str,
    req: JobAccessRequirements,
) -> None:
    """在只读事务内逐项复验成员执行作业所需的存储根、路径与数据集权限。"""
    for root_name in sorted(req.write_roots):
        if not can_write_root(session, account_id=submitter_id, root_name=root_name, role=role):
            raise _worker_acl_denied(
                record, f"提交人对目标存储根 {root_name} 已无写入权限（已被撤权或存储根转为只读）"
            )
    for root_name in sorted(req.read_roots):
        if not can_read_root(session, account_id=submitter_id, root_name=root_name, role=role):
            raise _worker_acl_denied(record, f"提交人对目标存储根 {root_name} 已无读取权限")
    for path in sorted(req.write_paths):
        if not is_path_writable(session, path, account_id=submitter_id, role=role):
            raise _worker_acl_denied(record, "提交人对目标路径所在存储根已无写入权限")
    for path in sorted(req.read_paths):
        if not is_path_readable(session, path, account_id=submitter_id, role=role):
            raise _worker_acl_denied(record, "提交人对目标路径所在存储根已无读取权限")
    if req.dataset_ids:
        existing = tuple(
            ds_id for ds_id in sorted(req.dataset_ids) if session.get(DatasetRow, ds_id) is not None
        )
        if existing:
            scopes = resolve_dataset_access(session, existing, account_id=submitter_id, role=role)
            for ds_id in existing:
                if not scopes[ds_id].visible:
                    raise _worker_acl_denied(record, f"提交人对目标数据集 {ds_id} 已无访问权限")


def _worker_acl_denied(record: JobRecord, actual: str) -> AuthorizationError:
    """构造 Worker 执行前复验拦截的结构化五段诊断失败异常。"""
    return AuthorizationError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.INPUT,
                stage="作业执行前权限复验",
                source="平台",
                objects=(
                    DiagnosticObject(key="job_id", value=str(record.job_id)),
                    DiagnosticObject(key="type", value=record.type_name),
                ),
                rule="WORKER_ACL_RECHECK",
                actual=actual,
                expected="提交人账号保持启用、角色合规且仍具备作业所需的存储根与数据集权限",
                consequence="作业未执行，未访问磁盘或修改任何数据，已按失败终止",
                next_step="请确认账号状态及存储根权限配置后重新提交作业",
            ),
        )
    )
