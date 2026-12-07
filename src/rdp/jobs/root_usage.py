"""存储根活跃作业占用、受影响数据集与模型引用查询（领域层 rdp.jobs）。

处于 rdp.jobs 分层，允许只读查询 jobs、dataset_entries/links/sources 与 model_architectures/weights，
并通过 RootUsageInspector 协议注入给纯 DB 的 rdp.storage_access.service，严格遵守 import-linter 分层边界。
"""

import posixpath
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.jobs.datasets.models import EntryRow, LinkRow, SourceRow
from rdp.jobs.models import JobRow
from rdp.models.models import ModelArchitectureRow, ModelWeightRow
from rdp.storage_access.models import StorageRootRow
from rdp.storage_access.service import (
    ActiveRootJob,
    ModelArchitectureRef,
    ModelRootReferences,
    ModelWeightRef,
)

# 仍处于未终结状态的作业视为活跃，占用相关存储根时硬阻断删除、改路径、改用途与切只读。
ACTIVE_JOB_STATES: tuple[str, ...] = ("queued", "running", "cancelling")

# 作业参数中直接引用单个存储根名称的常见字段键。
_SCALAR_ROOT_KEYS: tuple[str, ...] = (
    "storage_root",
    "output_root",
    "target_root",
    "root_name",
    "source_root",
    "storage_root_name",
)
# 作业参数中引用存储根名称列表的常见字段键。
_LIST_ROOT_KEYS: tuple[str, ...] = ("root_names", "storage_roots")
# 作业参数中直接携带存储路径的常见字段键。
_SCALAR_PATH_KEYS: tuple[str, ...] = (
    "target_path",
    "source_path",
    "input_path",
    "old_prefix",
    "new_prefix",
    "path",
    "output_path",
)
# 扫描或维护全部已登记存储根（未限定单数据集/单根时）的全局作业类型。
_GLOBAL_ROOT_JOB_TYPES: frozenset[str] = frozenset(
    {
        "dataset_rescan",
        "dataset_sizing",
        "dataset_enrich_metadata",
        "storage_sync",
        "storage_sync_scan",
        "storage_sync_apply",
    }
)
# Platform v2 模型架构与权重相关作业类型（预留统一识别）。
_MODEL_JOB_TYPES: frozenset[str] = frozenset(
    {"model_weights_scan", "model_arch_ensure_dir", "dataset_arch_check"}
)
# 关联工具运行父作业的参数键，用于识别活跃的 tool_ingest / tool_cleanup / 原地续跑作业占用。
_PARENT_JOB_REF_KEYS: tuple[str, ...] = ("run_job_id", "resume_from_job_id")
_MAX_PARENT_REF_DEPTH = 4


@dataclass(frozen=True)
class _RootUsageContext:
    """判定活跃作业是否占用某存储根时复用的只读上下文。"""

    session: Session
    root_name: str
    norm_root: Path | None
    affected_datasets: frozenset[str]
    arch_ids: frozenset[int]
    weight_ids: frozenset[int]


def _normalize_abs_path(value: object) -> Path | None:
    """将绝对 POSIX 路径文本做词法规范化；非法或非字符串返回 None。"""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped.startswith("/") or "\x00" in stripped:
        return None
    return Path(posixpath.normpath(stripped))


def _path_under_root(candidate: object, root_path: Path | None) -> bool:
    """判断候选路径是否位于 root_path 之下（词法前缀比较，不访问磁盘）。"""
    if root_path is None:
        return False
    norm = _normalize_abs_path(candidate)
    return norm is not None and norm.is_relative_to(root_path)


def _resolve_root_path(session: Session, root_name: str, root_path: str | None) -> Path | None:
    """优先使用调用方传入的 root_path；未传时从 storage_roots 表补查当前路径。"""
    if root_path is not None:
        return _normalize_abs_path(root_path)
    row = session.get(StorageRootRow, root_name)
    return None if row is None else _normalize_abs_path(row.path)


def affected_datasets_by_root(
    session: Session,
    root_name: str,
    *,
    root_path: str | None = None,
) -> tuple[str, ...]:
    """查询 dataset_links / dataset_sources / dataset_entries 中受该存储根影响的永久 dataset_id。"""
    norm_root = _resolve_root_path(session, root_name, root_path)
    found: set[str] = set()

    link_rows = session.execute(
        select(
            EntryRow.dataset_id,
            LinkRow.storage_root_name,
            LinkRow.source_path,
            LinkRow.observed_target,
        )
        .join(EntryRow, EntryRow.path == LinkRow.entry_path)
        .where(EntryRow.dataset_id.is_not(None))
    ).all()
    for dataset_id, link_root_name, source_path, observed_target in link_rows:
        if dataset_id is None:
            continue
        if (
            link_root_name == root_name
            or _path_under_root(source_path, norm_root)
            or _path_under_root(observed_target, norm_root)
        ):
            found.add(dataset_id)

    source_rows = session.execute(
        select(EntryRow.dataset_id, SourceRow.storage_root_name, SourceRow.direct_path)
        .join(EntryRow, EntryRow.path == SourceRow.entry_path)
        .where(EntryRow.dataset_id.is_not(None))
    ).all()
    for dataset_id, src_root_name, direct_path in source_rows:
        if dataset_id is None:
            continue
        if src_root_name == root_name or _path_under_root(direct_path, norm_root):
            found.add(dataset_id)

    if norm_root is not None:
        entry_rows = session.execute(
            select(EntryRow.dataset_id, EntryRow.dataset_roots).where(
                EntryRow.dataset_id.is_not(None)
            )
        ).all()
        for dataset_id, dataset_roots in entry_rows:
            if dataset_id is None or dataset_id in found:
                continue
            if any(_path_under_root(item, norm_root) for item in dataset_roots):
                found.add(dataset_id)

    return tuple(sorted(found))


def model_references_by_root(session: Session, root_name: str) -> ModelRootReferences:
    """查询引用该存储根的全部模型架构与模型权重清单。"""
    arch_rows = session.scalars(
        select(ModelArchitectureRow)
        .where(ModelArchitectureRow.storage_root_name == root_name)
        .order_by(ModelArchitectureRow.arch_id)
    )
    architectures = tuple(
        ModelArchitectureRef(
            arch_id=row.arch_id,
            slug=row.slug,
            name=row.name,
            status=row.status,
        )
        for row in arch_rows
    )
    weight_rows = session.scalars(
        select(ModelWeightRow)
        .where(ModelWeightRow.storage_root_name == root_name)
        .order_by(ModelWeightRow.weight_id)
    )
    weights = tuple(
        ModelWeightRef(
            weight_id=row.weight_id,
            arch_id=row.arch_id,
            name=row.name,
            status=row.status,
        )
        for row in weight_rows
    )
    return ModelRootReferences(architectures=architectures, weights=weights)


def active_jobs_using_root(
    session: Session,
    root_name: str,
    *,
    root_path: str | None = None,
) -> tuple[ActiveRootJob, ...]:
    """扫描所有未终结作业（queued/running/cancelling），定位占用指定存储根的活跃作业列表。"""
    active_rows = tuple(
        session.scalars(
            select(JobRow).where(JobRow.state.in_(ACTIVE_JOB_STATES)).order_by(JobRow.job_id)
        )
    )
    if not active_rows:
        return ()

    norm_root = _resolve_root_path(session, root_name, root_path)
    affected_ds = frozenset(affected_datasets_by_root(session, root_name, root_path=root_path))
    model_refs = model_references_by_root(session, root_name)
    arch_ids = frozenset(item.arch_id for item in model_refs.architectures)
    weight_ids = frozenset(item.weight_id for item in model_refs.weights)

    scope = _RootUsageContext(
        session=session,
        root_name=root_name,
        norm_root=norm_root,
        affected_datasets=affected_ds,
        arch_ids=arch_ids,
        weight_ids=weight_ids,
    )
    matched: list[ActiveRootJob] = []
    for row in active_rows:
        if _job_uses_root(row, scope):
            matched.append(
                ActiveRootJob(job_id=row.job_id, job_type=row.type_name, status=row.state)
            )
    return tuple(matched)


def _job_uses_root(
    row: JobRow,
    scope: _RootUsageContext,
    *,
    visited: set[int] | None = None,
    depth: int = 0,
) -> bool:
    """判定单条活跃作业记录（含引用的工具运行父作业）是否占用目标存储根。"""
    params = row.parameters
    if _params_reference_root_name(params, scope.root_name):
        return True
    if _params_reference_root_path(params, scope.norm_root):
        return True
    if any(_path_under_root(artifact, scope.norm_root) for artifact in row.artifacts):
        return True
    if _params_reference_datasets(params, scope.affected_datasets):
        return True
    if row.type_name in _GLOBAL_ROOT_JOB_TYPES and _is_unscoped_global_job(row.type_name, params):
        return True
    if row.type_name in _MODEL_JOB_TYPES:
        return _model_job_uses_root(
            row.type_name, params, arch_ids=scope.arch_ids, weight_ids=scope.weight_ids
        )
    if depth >= _MAX_PARENT_REF_DEPTH:
        return False
    seen = {row.job_id} if visited is None else visited
    for key in _PARENT_JOB_REF_KEYS:
        ref_id = params.get(key)
        if type(ref_id) is int and ref_id > 0 and ref_id not in seen:
            seen.add(ref_id)
            parent = scope.session.get(JobRow, ref_id)
            if parent is not None and _job_uses_root(parent, scope, visited=seen, depth=depth + 1):
                return True
    return False


def _params_reference_root_name(params: Mapping[str, object], root_name: str) -> bool:
    """检查作业参数中的单值或数组存储根名称字段。"""
    for key in _SCALAR_ROOT_KEYS:
        if params.get(key) == root_name:
            return True
    for key in _LIST_ROOT_KEYS:
        value = params.get(key)
        if isinstance(value, list) and root_name in value:
            return True
    return False


def _params_reference_root_path(params: Mapping[str, object], norm_root: Path | None) -> bool:
    """检查作业参数中直接或嵌套结构内的绝对路径是否落入目标存储根。"""
    if norm_root is None:
        return False
    for key in _SCALAR_PATH_KEYS:
        if _path_under_root(params.get(key), norm_root):
            return True
    for key in ("paths", "targets", "links", "sources"):
        value = params.get(key)
        if isinstance(value, list) and _nested_contains_root_path(
            cast(list[object], value), norm_root
        ):
            return True
    return False


def _nested_contains_root_path(items: Iterable[object], norm_root: Path) -> bool:
    """检查列表元素（字符串路径或字典条目）是否指向目标存储根内路径。"""
    for item in items:
        if isinstance(item, str) and _path_under_root(item, norm_root):
            return True
        if isinstance(item, Mapping):
            mapping = cast(Mapping[str, object], item)
            for key in ("target", "source_path", "direct_path", "path", "target_path"):
                if _path_under_root(mapping.get(key), norm_root):
                    return True
    return False


def _params_reference_datasets(
    params: Mapping[str, object], affected_datasets: frozenset[str]
) -> bool:
    """检查作业目标数据集编号是否属于受该存储根影响的数据集集合。"""
    if not affected_datasets:
        return False
    ds_id = params.get("dataset_id")
    if isinstance(ds_id, str) and ds_id in affected_datasets:
        return True
    ds_ids = params.get("dataset_ids")
    if isinstance(ds_ids, list):
        return any(
            isinstance(item, str) and item in affected_datasets
            for item in cast(list[object], ds_ids)
        )
    return False


def _is_unscoped_global_job(job_type: str, params: Mapping[str, object]) -> bool:
    """判断全量扫描或全根同步作业是否未限定特定数据集/特定根。"""
    if job_type in {"dataset_rescan", "dataset_sizing", "dataset_enrich_metadata"}:
        return params.get("dataset_id") is None and params.get("dataset_ids") is None
    if job_type in {"storage_sync", "storage_sync_scan"}:
        has_scope = any(
            params.get(key) is not None for key in (*_SCALAR_ROOT_KEYS, *_LIST_ROOT_KEYS)
        )
        return not has_scope
    return job_type == "storage_sync_apply"


def _model_job_uses_root(
    job_type: str,
    params: Mapping[str, object],
    *,
    arch_ids: frozenset[int],
    weight_ids: frozenset[int],
) -> bool:
    """识别 model_weights_scan / model_arch_ensure_dir / dataset_arch_check 对目标根的占用。"""
    arch_id = params.get("arch_id")
    if type(arch_id) is int and arch_id in arch_ids:
        return True
    weight_id = params.get("weight_id")
    if type(weight_id) is int and weight_id in weight_ids:
        return True
    if job_type == "model_weights_scan":
        has_explicit_scope = (
            arch_id is not None
            or weight_id is not None
            or any(params.get(key) is not None for key in (*_SCALAR_ROOT_KEYS, *_LIST_ROOT_KEYS))
        )
        # 未指定作用域的全量权重扫描默认触及所有含模型引用的存储根。
        return not has_explicit_scope and bool(arch_ids or weight_ids)
    return False


class DefaultRootUsageInspector:
    """供 API 与服务层注入的标准 RootUsageInspector 实现。"""

    def active_jobs_using_root(
        self, session: Session, root_name: str, *, root_path: str | None = None
    ) -> tuple[ActiveRootJob, ...]:
        """委托 active_jobs_using_root 识别全部未终结占用作业。"""
        return active_jobs_using_root(session, root_name, root_path=root_path)

    def affected_datasets_by_root(
        self, session: Session, root_name: str, *, root_path: str | None = None
    ) -> tuple[str, ...]:
        """委托 affected_datasets_by_root 查询受影响数据集编号。"""
        return affected_datasets_by_root(session, root_name, root_path=root_path)

    def model_references_by_root(self, session: Session, root_name: str) -> ModelRootReferences:
        """委托 model_references_by_root 查询关联模型架构与权重。"""
        return model_references_by_root(session, root_name)
