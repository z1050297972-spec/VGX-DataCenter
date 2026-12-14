"""作业全链路存储根 ACL 资源提取、Web 过滤与 Worker 执行前二次复验。

统一从作业类型声明、参数字典、级联引用作业与保存预览中提取涉及的读写存储根、路径与数据集，
确保 Web 提交/列表/详情/日志/取消/重跑与 Worker 执行前复验遵循同一套权限口径。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from sqlalchemy import Engine, select, text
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
from rdp.jobs._readonly_validation import readonly_validation_diagnostic
from rdp.jobs.datasets.lineage_models import DatasetLineageRow
from rdp.jobs.datasets.models import DatasetRow, LinkRow, SourceRow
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
    writable_root_names,
)
from rdp.storage_access.models import StorageRootRow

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
    mutating_dataset_ids: frozenset[str] = frozenset()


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


def _is_in_place_tool_mutation(type_name: str, parameters: Mapping[str, object]) -> bool:
    """判断工具运行作业是否会对输入数据集或输入路径做原位改写。"""
    if type_name not in {"tool_run", "tool_run_gpu"}:
        return False
    if parameters.get("modifies_input") is True:
        return True
    raw_mode = parameters.get("mode")
    if isinstance(raw_mode, str) and raw_mode:
        lowered = raw_mode.lower()
        if lowered.startswith(("fix_", "rw_")) or "inplace" in lowered or "in_place" in lowered:
            return True
    raw_params = parameters.get("params")
    if isinstance(raw_params, Mapping):
        inner = cast(Mapping[str, object], raw_params)
        if inner.get("in_place") is True or inner.get("inplace") is True:
            return True
    return False


@dataclass
class MemberJobAclSnapshot:
    """单次作业列表查询内复用的成员级存储根、路径前缀与可读数据集快照，消除逐行 N+1 查询。"""

    account_id: int
    role: str | None
    enforced: bool
    role_missing: bool = False
    readable_roots: frozenset[str] = frozenset()
    sorted_root_paths: tuple[tuple[str, Path], ...] = ()
    _dataset_sets: tuple[frozenset[str], frozenset[str]] | None = None
    arch_roots: dict[int, str | None] = field(default_factory=dict)
    ref_jobs: dict[int, tuple[str, Mapping[str, object]] | None] = field(default_factory=dict)

    def dataset_sets(self, session: Session) -> tuple[frozenset[str], frozenset[str]]:
        """按需一次性批量计算全部已索引数据集编号与当前成员可见数据集编号集合。"""
        if self._dataset_sets is None:
            all_ids = tuple(session.scalars(select(DatasetRow.dataset_id)))
            if not all_ids or self.role_missing:
                self._dataset_sets = (frozenset(all_ids), frozenset())
            else:
                scopes = resolve_dataset_access(
                    session, all_ids, account_id=self.account_id, role=self.role
                )
                visible = frozenset(ds_id for ds_id, sc in scopes.items() if sc.visible)
                self._dataset_sets = (frozenset(all_ids), visible)
        return self._dataset_sets


def build_member_acl_snapshot(
    session: Session,
    *,
    account_id: int,
    role: str | None = None,
) -> MemberJobAclSnapshot:
    """在遍历作业行前一次性构建成员存储根与路径前缀 ACL 快照。"""
    roots = tuple(session.scalars(select(StorageRootRow)))
    if not roots:
        return MemberJobAclSnapshot(account_id=account_id, role=role, enforced=False)
    resolved_role = (
        role
        if role is not None
        else session.scalar(select(AccountRow.role).where(AccountRow.account_id == account_id))
    )
    if resolved_role == "administrator":
        return MemberJobAclSnapshot(account_id=account_id, role=resolved_role, enforced=False)
    if resolved_role is None:
        return MemberJobAclSnapshot(
            account_id=account_id,
            role=None,
            enforced=True,
            role_missing=True,
        )
    readable = readable_root_names(session, account_id=account_id, role=resolved_role)
    sorted_paths = tuple(
        sorted(
            ((root.name, Path(root.path)) for root in roots),
            key=lambda item: len(item[1].parts),
            reverse=True,
        )
    )
    return MemberJobAclSnapshot(
        account_id=account_id,
        role=resolved_role,
        enforced=True,
        readable_roots=readable,
        sorted_root_paths=sorted_paths,
    )


def _match_snapshot_root_by_path(
    raw_path: str, root_paths: tuple[tuple[str, Path], ...]
) -> str | None:
    """在内存中按由深到浅词法前缀匹配路径所属已登记存储根名称。"""
    if not raw_path.startswith("/") or "\x00" in raw_path:
        return None
    target = Path(raw_path)
    for name, root_path in root_paths:
        if target.is_relative_to(root_path):
            return name
    return None


@dataclass
class _AccessAccumulator:
    """递归遍历作业引用树时累积收集的读写存储根、路径与数据集集合。"""

    read_roots: set[str] = field(default_factory=set)
    write_roots: set[str] = field(default_factory=set)
    read_paths: set[str] = field(default_factory=set)
    write_paths: set[str] = field(default_factory=set)
    dataset_ids: set[str] = field(default_factory=set)
    mutating_dataset_ids: set[str] = field(default_factory=set)


def _collect_dataset_link_targets(
    session: Session,
    dataset_id: str,
    link_name: str | None,
    *,
    require_write: bool,
    acc: _AccessAccumulator,
) -> None:
    """解析数据集指定链接（或原位修改时关联存储根）的目标根与路径，防止跨根裁剪数据集越权访问。"""
    target_roots = acc.write_roots if require_write else acc.read_roots
    target_paths = acc.write_paths if require_write else acc.read_paths
    if link_name:
        rows = session.execute(
            text(
                "SELECT dl.storage_root_name, dl.source_path, dl.observed_target "
                "FROM dataset_links AS dl "
                "JOIN dataset_entries AS de ON de.path = dl.entry_path "
                "WHERE de.dataset_id = :ds_id AND dl.name = :link_name"
            ),
            {"ds_id": dataset_id, "link_name": link_name},
        ).all()
        for root_name, source_path, observed_target in rows:
            if isinstance(root_name, str) and root_name:
                target_roots.add(root_name)
            for candidate in (source_path, observed_target):
                if isinstance(candidate, str) and candidate.startswith("/"):
                    target_paths.add(candidate)


def _collect_direct_fields(
    session: Session,
    type_name: str,
    parameters: Mapping[str, object],
    acc: _AccessAccumulator,
    *,
    snapshot: MemberJobAclSnapshot | None = None,
) -> None:
    """从单层作业参数中提取直接声明的存储根、路径与数据集编号。"""
    in_place_mutation = _is_in_place_tool_mutation(type_name, parameters)
    raw_storage_root = parameters.get("storage_root")
    if isinstance(raw_storage_root, str) and raw_storage_root:
        if type_name in _STORAGE_ROOT_WRITE_TYPES:
            acc.write_roots.add(raw_storage_root)
        else:
            acc.read_roots.add(raw_storage_root)

    _extend_non_empty_strs(acc.read_roots, parameters.get("root_names"))

    raw_output_root = parameters.get("output_root")
    if isinstance(raw_output_root, str) and raw_output_root:
        acc.write_roots.add(raw_output_root)

    raw_dataset_id = parameters.get("dataset_id")
    raw_link_name = parameters.get("link_name")
    link_name = raw_link_name if isinstance(raw_link_name, str) and raw_link_name else None
    if isinstance(raw_dataset_id, str) and raw_dataset_id:
        acc.dataset_ids.add(raw_dataset_id)
        if in_place_mutation or type_name == "dataset_validation":
            acc.mutating_dataset_ids.add(raw_dataset_id)
        if link_name is not None:
            _collect_dataset_link_targets(
                session,
                raw_dataset_id,
                link_name,
                require_write=in_place_mutation,
                acc=acc,
            )

    for list_key in ("dataset_ids", "input_dataset_ids"):
        _extend_non_empty_strs(acc.dataset_ids, parameters.get(list_key))

    for path_key in ("old_prefix", "new_prefix", "target_path", "source_path", "input_path"):
        raw_path = parameters.get(path_key)
        if isinstance(raw_path, str) and raw_path.startswith("/"):
            if path_key == "input_path" and in_place_mutation:
                acc.write_paths.add(raw_path)
            else:
                acc.read_paths.add(raw_path)

    raw_link = parameters.get("link")
    if isinstance(raw_link, Mapping):
        target = cast(Mapping[str, object], raw_link).get("target_path")
        if isinstance(target, str) and target.startswith("/"):
            acc.read_paths.add(target)

    # 模型架构目录创建需绑定根 read_write；权重扫描默认需 read，开启 auto_register 需 read_write。
    _collect_model_job_roots(
        session,
        type_name,
        parameters,
        read_roots=acc.read_roots,
        write_roots=acc.write_roots,
        snapshot=snapshot,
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
                acc.dataset_ids.add(item)


def _collect_model_job_roots(
    session: Session,
    type_name: str,
    parameters: Mapping[str, object],
    *,
    read_roots: set[str],
    write_roots: set[str],
    snapshot: MemberJobAclSnapshot | None = None,
) -> None:
    """为模型架构目录准备与权重扫描作业解析目标绑定存储根的读写需求。"""
    if type_name not in {"model_arch_ensure_dir", "model_weights_scan"}:
        return
    arch_id = _parse_job_ref(parameters.get("arch_id"))
    if arch_id is not None:
        if snapshot is not None and arch_id in snapshot.arch_roots:
            root_name = snapshot.arch_roots[arch_id]
        else:
            arch = session.get(ModelArchitectureRow, arch_id)
            root_name = arch.storage_root_name if arch is not None else None
            if snapshot is not None:
                snapshot.arch_roots[arch_id] = root_name
    elif type_name == "model_weights_scan":
        raw_root = parameters.get("storage_root_name")
        root_name = raw_root.strip() if isinstance(raw_root, str) and raw_root.strip() else None
    else:
        return
    if not root_name:
        return
    if type_name == "model_arch_ensure_dir" or parameters.get("auto_register") is True:
        write_roots.add(root_name)
    else:
        read_roots.add(root_name)


def extract_job_requirements(
    session: Session,
    type_name: str,
    parameters: Mapping[str, object],
    *,
    definition: JobDefinition | None = None,
    paths: StatePaths | None = None,
    snapshot: MemberJobAclSnapshot | None = None,
) -> JobAccessRequirements:
    """递归提取作业（含级联引用的预览/下载/转换作业及保存预览文件）涉及的全部 ACL 目标。"""
    acc = _AccessAccumulator()
    visited_jobs: set[int] = set()

    if definition is not None:
        for use in definition.storage:
            if use.write:
                acc.write_roots.add(use.name)
            else:
                acc.read_roots.add(use.name)

    def walk(current_type: str, current_params: Mapping[str, object], depth: int) -> None:
        if depth > _MAX_REFERENCE_DEPTH:
            return
        _collect_direct_fields(session, current_type, current_params, acc, snapshot=snapshot)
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
                    paths, ref_id, dataset_ids=acc.dataset_ids, read_paths=acc.read_paths
                )
            if snapshot is not None and ref_id in snapshot.ref_jobs:
                cached_ref = snapshot.ref_jobs[ref_id]
            else:
                ref_job = session.get(JobRow, ref_id)
                cached_ref = (
                    (ref_job.type_name, ref_job.parameters) if ref_job is not None else None
                )
                if snapshot is not None:
                    snapshot.ref_jobs[ref_id] = cached_ref
            if cached_ref is not None:
                walk(cached_ref[0], cached_ref[1], depth + 1)

    walk(type_name, parameters, 0)
    return JobAccessRequirements(
        read_roots=frozenset(acc.read_roots),
        write_roots=frozenset(acc.write_roots),
        read_paths=frozenset(acc.read_paths),
        write_paths=frozenset(acc.write_paths),
        dataset_ids=frozenset(acc.dataset_ids),
        mutating_dataset_ids=frozenset(acc.mutating_dataset_ids),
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
    snapshot: MemberJobAclSnapshot | None = None,
) -> bool:
    """判断指定作业对当前账号是否可见（读视角：全部关联根/路径可读且关联数据集可见）。"""
    if snapshot is not None:
        if not snapshot.enforced:
            return True
        if type_name in _ADMIN_ONLY_SYNC_TYPES:
            return False
        req = extract_job_requirements(
            session,
            type_name,
            parameters,
            definition=definition,
            paths=paths,
            snapshot=snapshot,
        )
        all_roots = req.read_roots | req.write_roots
        if all_roots and (snapshot.role_missing or not (all_roots <= snapshot.readable_roots)):
            return False
        for path in req.read_paths | req.write_paths:
            matched = _match_snapshot_root_by_path(path, snapshot.sorted_root_paths)
            if snapshot.role_missing or matched is None or matched not in snapshot.readable_roots:
                return False
        if req.dataset_ids:
            existing_ids, visible_ids = snapshot.dataset_sets(session)
            if not ((req.dataset_ids & existing_ids) <= visible_ids):
                return False
        return True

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
    if req.mutating_dataset_ids:
        writable = writable_root_names(session, account_id=account_id, role=role)
        existing_mut = tuple(
            ds_id for ds_id in sorted(req.mutating_dataset_ids) if session.get(DatasetRow, ds_id)
        )
        if existing_mut:
            scopes = resolve_dataset_access(session, existing_mut, account_id=account_id, role=role)
            for ds_id in existing_mut:
                if not (scopes[ds_id].readable_roots & writable):
                    if type_name == "dataset_validation":
                        _raise_if_validation_roots_readonly(
                            session,
                            dataset_id=ds_id,
                            readable_roots=scopes[ds_id].readable_roots,
                            stage="作业权限校验",
                        )
                    raise storage_access_denied(
                        "原位修改模式需要目标数据集所在存储根具备写入权限（read_write）",
                        stage="作业权限校验",
                        objects=(DiagnosticObject(key="dataset_id", value=ds_id),),
                    )


def require_job_cancellable(
    session: Session,
    record: JobRecord,
    *,
    account_id: int,
    role: str | None = None,
    definition: JobDefinition | None = None,
    paths: StatePaths | None = None,
) -> None:
    """校验当前账号可取消指定作业：首先须可见；非本人提交时禁取消系统/管理员作业且须具备同级写入权限。"""
    require_job_visible(
        session,
        job_id=record.job_id,
        type_name=record.type_name,
        parameters=record.parameters,
        account_id=account_id,
        role=role,
        definition=definition,
        paths=paths,
    )
    if role == "administrator":
        return
    account = session.get(AccountRow, account_id)
    effective_role = role or (None if account is None else account.role)
    if effective_role == "administrator":
        return
    submitter_id = record.submitted_by.account_id
    if submitter_id == account_id:
        return
    if submitter_id is None and has_dynamic_storage_roots(session):
        raise storage_access_denied(
            "普通成员无权取消系统后台自动触发的作业",
            stage="作业取消权限校验",
            objects=(DiagnosticObject(key="job_id", value=str(record.job_id)),),
        )
    if definition is not None and definition.submission_role is Role.ADMINISTRATOR:
        raise storage_access_denied(
            "普通成员无权取消管理员专属作业",
            stage="作业取消权限校验",
            objects=(DiagnosticObject(key="job_id", value=str(record.job_id)),),
        )
    require_job_submittable(
        session,
        type_name=record.type_name,
        parameters=record.parameters,
        account_id=account_id,
        role=effective_role,
        definition=definition,
        paths=paths,
    )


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
    if req.mutating_dataset_ids:
        writable = writable_root_names(session, account_id=submitter_id, role=role)
        existing_mut = tuple(
            ds_id
            for ds_id in sorted(req.mutating_dataset_ids)
            if session.get(DatasetRow, ds_id) is not None
        )
        if existing_mut:
            scopes = resolve_dataset_access(
                session, existing_mut, account_id=submitter_id, role=role
            )
            for ds_id in existing_mut:
                if not (scopes[ds_id].readable_roots & writable):
                    if record.type_name == "dataset_validation":
                        _raise_if_validation_roots_readonly(
                            session,
                            dataset_id=ds_id,
                            readable_roots=scopes[ds_id].readable_roots,
                            stage="作业执行前权限复验",
                        )
                    raise _worker_acl_denied(
                        record, f"提交人对原位修改目标数据集 {ds_id} 所在存储根已无写入权限"
                    )


def _raise_if_validation_roots_readonly(
    session: Session,
    *,
    dataset_id: str,
    readable_roots: frozenset[str],
    stage: str,
) -> None:
    """若数据集检查涉及的可读存储根全部本身登记为只读，则抛出只读盘专属诊断（保留 403 边界）。"""
    if not readable_roots:
        return
    roots_rows = tuple(
        session.scalars(
            select(StorageRootRow)
            .where(StorageRootRow.name.in_(readable_roots))
            .order_by(StorageRootRow.name)
        )
    )
    if not roots_rows or any(row.writable for row in roots_rows):
        return
    link_name, directory = _find_readonly_validation_target(session, dataset_id, roots_rows)
    raise AuthorizationError(
        (
            readonly_validation_diagnostic(
                stage=stage,
                root_names=tuple(row.name for row in roots_rows),
                dataset_id=dataset_id,
                link_name=link_name,
                directory=directory,
            ),
        )
    )


def _find_readonly_validation_target(
    session: Session,
    dataset_id: str,
    roots_rows: tuple[StorageRootRow, ...],
) -> tuple[str | None, Path | None]:
    """在不越出可读根的前提下提取代表性 LeRobot 链接名与路径，用于给出可执行的终端命令。"""
    entry = session.scalar(
        select(DatasetRow.canonical_entry_path).where(DatasetRow.dataset_id == dataset_id)
    )
    if not entry:
        return None, None
    links = session.execute(
        select(LinkRow.name, LinkRow.source_path)
        .where(LinkRow.entry_path == entry)
        .order_by(LinkRow.ordinal)
    ).all()
    formats = {
        row.direct_path: row.format
        for row in session.scalars(select(SourceRow).where(SourceRow.entry_path == entry))
    }
    ordered_roots = sorted(
        (Path(row.path) for row in roots_rows), key=lambda p: len(p.parts), reverse=True
    )
    matched: list[tuple[str, Path]] = []
    for name, source in links:
        if formats.get(source) not in (None, "lerobot"):
            continue
        directory = Path(source)
        if ".." in directory.parts:
            continue
        if any(directory.is_relative_to(root_path) for root_path in ordered_roots):
            matched.append((name, directory))
    if len(matched) == 1:
        return matched[0]
    return None, None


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
