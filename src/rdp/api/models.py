"""模型架构准入检测与 NAS 权重仓库 HTTP 入口（入口层，M2-B）。

严格遵守入口层边界：
- 仅操作数据库、读取状态目录扫描快照与通过 JobService 提交异步作业，绝不直接触碰存储根或物理删除权重文件；
- 管理员写端点通过 get_admin_context + 写事务内 authorize(..., admin=True) 双重拦截；
- 成员端点全部执行 F3 存储根与数据集 ACL 严格过滤/拦截。
"""

import json
import os
import secrets
import stat
import tempfile
from collections import OrderedDict
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from time import monotonic as _monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, FastAPI, Query, Request
from sqlalchemy import Engine, func, select

from rdp.accounts._sessions import authorize
from rdp.accounts.types import Role
from rdp.api._account_context import identity
from rdp.api._job_views import response as _job_response
from rdp.api.account_auth import (
    AccountRequestContext,
    get_admin_context,
    get_authenticated_context,
)
from rdp.api.job_schemas import JobResponse
from rdp.api.model_schemas import (
    AutoReviewChecksRequest,
    CreateArchitectureRequest,
    CreateWeightRequest,
    ExportManifestQuery,
    LatestWeightsScanResponse,
    ListWeightsQuery,
    ModelArchitecturesResponse,
    ModelTemplatesResponse,
    RunArchChecksRequest,
    SavedManifestResponse,
    SaveManifestRequest,
    SaveManualReviewRequest,
    ScanModelWeightsRequest,
    ScanStandaloneWeightsRequest,
    SetWeightStatusRequest,
    UpdateArchitectureRequest,
    UpdateModelSettingsRequest,
    UpdateWeightRequest,
)
from rdp.infra.actors import ActorRef
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
)
from rdp.infra.ids import MAX_SQLITE_INTEGER
from rdp.infra.state import StatePaths
from rdp.jobs.model_registry.dependencies import (
    DATASET_ARCH_CHECK_TYPE,
    MODEL_ARCH_ENSURE_DIR_TYPE,
    MODEL_WEIGHTS_SCAN_TYPE,
)
from rdp.jobs.model_registry.weights_scan import read_weights_scan_snapshot
from rdp.jobs.models import JobRow
from rdp.jobs.records import find_job
from rdp.jobs.service import JobRequest, JobService
from rdp.models.errors import model_conflict, model_input_error, model_not_found
from rdp.models.models import ModelArchitectureRow, ModelSettingsRow
from rdp.models.schemas import (
    AdmissionMatrixResult,
    AutoReviewResult,
    AutoVerdict,
    DatasetArchCheckView,
    DatasetModelSummary,
    DeleteModelArchitectureResult,
    ModelArchitectureView,
    ModelSettingsView,
    ModelWeightListResult,
    ModelWeightView,
    PassedManifestExport,
    PipelineDecision,
)
from rdp.models.service import (
    UNSET,
    ActorScope,
    AdmissionMatrixFilter,
    CreateArchitectureInput,
    CreateWeightInput,
    ManifestExportOptions,
    ManualReviewInput,
    UpdateArchitectureInput,
    UpdateWeightInput,
    WeightFilter,
    WriteContext,
    auto_review_pending_checks,
    create_architecture,
    create_weight,
    delete_architecture,
    export_passed_manifest,
    get_architecture,
    get_dataset_arch_check,
    get_dataset_model_summary,
    get_model_settings,
    get_weight,
    list_admission_matrix,
    list_architectures,
    list_weights,
    reactivate_architecture,
    resolve_arch_weights_rel_dir,
    retire_architecture,
    save_manual_review,
    set_weight_status,
    update_architecture,
    update_model_settings,
    update_weight,
)
from rdp.models.templates import list_templates
from rdp.storage_access.acl import (
    require_dataset_visible,
    require_root_readable,
    require_root_writable,
)
from rdp.storage_access.models import StorageRootRow, StorageUsageKind
from rdp.storage_access.reserved import normalize_ignore_rel_path

router = APIRouter(prefix="/api/models", tags=["models"])
AuthenticatedContext = Annotated[AccountRequestContext, Depends(get_authenticated_context)]
AdminContext = Annotated[AccountRequestContext, Depends(get_admin_context)]
_WEIGHT_USAGES = frozenset({StorageUsageKind.MODEL_WEIGHTS.value, StorageUsageKind.MIXED.value})
# 受控状态目录中保存通过子集清单的子目录名与历史文件保留上限，防止状态盘无限增长（规范 2.7）。
_MODEL_MANIFESTS_DIRNAME = "model-manifests"
_MAX_SAVED_MANIFEST_FILES = 50
# 追踪账号与架构最近一次保存清单单调时间的 LRU 映射，严格限定最多 256 项防止进程常驻内存泄漏。
_MANIFEST_SAVE_TS_LIMIT = 256
_MANIFEST_SAVE_LOCK = Lock()
_MANIFEST_SAVE_TS: OrderedDict[tuple[int, int], float] = OrderedDict()


def configure_models(
    app: FastAPI,
    *,
    engine: Engine | None = None,
    job_service: JobService | None = None,
    paths: StatePaths | None = None,
    state_dir: Path | None = None,
) -> None:
    """显式装配模型管理路由可选覆盖依赖；默认直接复用应用已配置的数据库与作业服务。"""
    if app.middleware_stack is not None:
        raise DefectError()
    if engine is not None:
        app.state.models_engine = engine
    if job_service is not None:
        app.state.models_job_service = job_service
    if paths is not None:
        app.state.models_paths = paths
    if state_dir is not None:
        app.state.models_state_dir = state_dir


@router.get(
    "/templates",
    response_model=ModelTemplatesResponse,
    operation_id="list_model_templates",
)
def get_model_templates(context: AuthenticatedContext) -> ModelTemplatesResponse:
    """返回内置预置模型架构模板（含 LingBot-VLA v2 与 LeRobot 各版本基础档位）。"""
    del context
    return ModelTemplatesResponse(items=list_templates())


@router.get(
    "/settings",
    response_model=ModelSettingsView,
    operation_id="get_model_settings",
)
def read_model_settings(request: Request, context: AuthenticatedContext) -> ModelSettingsView:
    """读取全局默认模型权重存储设置（所有已登录账号可读）。"""
    del context
    engine = _require_engine(request)
    with session_scope(engine, read_only=True) as session:
        return get_model_settings(session)


@router.put(
    "/settings",
    response_model=ModelSettingsView,
    operation_id="update_model_settings",
)
def put_model_settings(
    body: UpdateModelSettingsRequest, request: Request, context: AdminContext
) -> ModelSettingsView:
    """管理员更新全局默认模型权重存储设置并写审计日志。"""
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        ctx = WriteContext(
            actor=ActorRef(actor_row.account_id, actor_row.display_name),
            audit=context.audit,
            now=context.now,
            role=actor_row.role,
        )
        return update_model_settings(
            session,
            default_storage_root_name=body.default_storage_root_name,
            default_base_rel_dir=body.default_base_rel_dir,
            ctx=ctx,
        )


@router.get(
    "/architectures",
    response_model=ModelArchitecturesResponse,
    operation_id="list_model_architectures",
)
def get_model_architectures(
    request: Request,
    context: AuthenticatedContext,
    include_retired: Annotated[bool, Query()] = False,
) -> ModelArchitecturesResponse:
    """列出模型架构及当前账号可见的权重汇总（对成员自动屏蔽禁访根路径）。"""
    engine = _require_engine(request)
    scope = _actor_scope(context)
    with session_scope(engine, read_only=True) as session:
        items = list_architectures(session, include_retired=include_retired, scope=scope)
    return ModelArchitecturesResponse(items=items)


@router.post(
    "/architectures",
    response_model=ModelArchitectureView,
    status_code=201,
    operation_id="create_model_architecture",
)
def post_model_architecture(
    body: CreateArchitectureRequest, request: Request, context: AdminContext
) -> ModelArchitectureView:
    """管理员新建模型架构（支持空白、模板或克隆，支持先留空或继承全局默认权重根）。"""
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        ctx = WriteContext(
            actor=ActorRef(actor_row.account_id, actor_row.display_name),
            audit=context.audit,
            now=context.now,
            role=actor_row.role,
        )
        return create_architecture(
            session,
            CreateArchitectureInput(
                slug=body.slug,
                name=body.name,
                description=body.description,
                storage_root_name=body.storage_root_name,
                base_rel_dir=body.base_rel_dir,
                weights_rel_dir=body.weights_rel_dir,
                inherit_default_storage=body.inherit_default_storage,
                template_id=body.template_id,
                clone_from_arch_id=body.clone_from_arch_id,
                check_spec=body.check_spec,
            ),
            ctx=ctx,
        )


@router.get(
    "/architectures/{arch_id}",
    response_model=ModelArchitectureView,
    operation_id="get_model_architecture",
)
def get_model_architecture_detail(
    arch_id: int, request: Request, context: AuthenticatedContext
) -> ModelArchitectureView:
    """读取单个模型架构详情。"""
    _validate_positive_id(arch_id, "arch_id")
    engine = _require_engine(request)
    scope = _actor_scope(context)
    with session_scope(engine, read_only=True) as session:
        return get_architecture(session, arch_id, scope=scope)


@router.patch(
    "/architectures/{arch_id}",
    response_model=ModelArchitectureView,
    operation_id="update_model_architecture",
)
def patch_model_architecture(
    arch_id: int,
    body: UpdateArchitectureRequest,
    request: Request,
    context: AdminContext,
) -> ModelArchitectureView:
    """管理员更新模型架构；修改检测规范自动递增 spec_version，变更目录绑定重置 pending_create。"""
    _validate_positive_id(arch_id, "arch_id")
    fields = body.model_fields_set
    if "name" in fields and body.name is None:
        raise model_input_error(
            stage="更新模型架构",
            field="name",
            actual="name 不允许为 null",
            expected="1-64 字符非空显示名",
        )
    if "check_spec" in fields and body.check_spec is None:
        raise model_input_error(
            stage="更新模型架构",
            field="check_spec",
            actual="check_spec 不允许为 null",
            expected="合法的 CheckSpec 对象",
        )
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        ctx = WriteContext(
            actor=ActorRef(actor_row.account_id, actor_row.display_name),
            audit=context.audit,
            now=context.now,
            role=actor_row.role,
        )
        return update_architecture(
            session,
            arch_id,
            UpdateArchitectureInput(
                name=body.name if "name" in fields and body.name is not None else UNSET,
                description=body.description if "description" in fields else UNSET,
                storage_root_name=body.storage_root_name
                if "storage_root_name" in fields
                else UNSET,
                base_rel_dir=body.base_rel_dir if "base_rel_dir" in fields else UNSET,
                weights_rel_dir=body.weights_rel_dir if "weights_rel_dir" in fields else UNSET,
                check_spec=(
                    body.check_spec
                    if "check_spec" in fields and body.check_spec is not None
                    else UNSET
                ),
            ),
            ctx=ctx,
        )


@router.post(
    "/architectures/{arch_id}/retire",
    response_model=ModelArchitectureView,
    operation_id="retire_model_architecture",
)
def post_retire_model_architecture(
    arch_id: int, request: Request, context: AdminContext
) -> ModelArchitectureView:
    """管理员停用模型架构（绝不删除物理目录）。"""
    _validate_positive_id(arch_id, "arch_id")
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        ctx = WriteContext(
            actor=ActorRef(actor_row.account_id, actor_row.display_name),
            audit=context.audit,
            now=context.now,
            role=actor_row.role,
        )
        return retire_architecture(session, arch_id, ctx=ctx)


@router.post(
    "/architectures/{arch_id}/reactivate",
    response_model=ModelArchitectureView,
    operation_id="reactivate_model_architecture",
)
def post_reactivate_model_architecture(
    arch_id: int, request: Request, context: AdminContext
) -> ModelArchitectureView:
    """管理员重新启用已停用的模型架构。"""
    _validate_positive_id(arch_id, "arch_id")
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        ctx = WriteContext(
            actor=ActorRef(actor_row.account_id, actor_row.display_name),
            audit=context.audit,
            now=context.now,
            role=actor_row.role,
        )
        return reactivate_architecture(session, arch_id, ctx=ctx)


@router.delete(
    "/architectures/{arch_id}",
    response_model=DeleteModelArchitectureResult,
    operation_id="delete_model_architecture",
)
def delete_model_architecture_endpoint(
    arch_id: int, request: Request, context: AdminContext
) -> DeleteModelArchitectureResult:
    """管理员删除无关联权重且无活跃作业的模型架构记录（绝不删除磁盘物理目录与权重文件）。"""
    _validate_positive_id(arch_id, "arch_id")
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        active_job_id = session.scalar(
            select(JobRow.job_id)
            .where(
                JobRow.state.in_(("queued", "running", "cancelling")),
                JobRow.type_name.in_(
                    (
                        MODEL_ARCH_ENSURE_DIR_TYPE,
                        MODEL_WEIGHTS_SCAN_TYPE,
                        DATASET_ARCH_CHECK_TYPE,
                    )
                ),
                func.json_extract(JobRow.parameters, "$.arch_id") == arch_id,
            )
            .order_by(JobRow.job_id.desc())
            .limit(1)
        )
        if active_job_id is not None:
            raise model_conflict(
                stage="删除模型架构",
                key="arch_id",
                value=str(arch_id),
                rule="model_architecture.active_job_in_progress",
                actual=f"该架构仍有后台作业 #{active_job_id} 正在排队或运行中",
                expected="等待相关检测或扫描作业结束后再删除架构",
            )
        ctx = WriteContext(
            actor=ActorRef(actor_row.account_id, actor_row.display_name),
            audit=context.audit,
            now=context.now,
            role=actor_row.role,
        )
        return delete_architecture(session, arch_id, ctx=ctx)


@router.post(
    "/architectures/{arch_id}/ensure-dir",
    response_model=JobResponse,
    status_code=202,
    operation_id="ensure_model_architecture_dir",
)
def post_ensure_model_architecture_dir(
    arch_id: int, request: Request, context: AuthenticatedContext
) -> JobResponse:
    """提交创建架构物理目录作业（需对绑定权重根具备 read_write 权限或管理员角色）。"""
    _validate_positive_id(arch_id, "arch_id")
    engine = _require_engine(request)
    job_service = _require_job_service(request)
    actor_identity = identity(context)
    scope = _actor_scope(context)

    with session_scope(engine, read_only=True) as session:
        arch = _require_arch_row(session, arch_id, stage="创建模型架构目录")
        if not arch.storage_root_name or not arch.base_rel_dir:
            raise model_input_error(
                stage="创建模型架构目录",
                field="storage_root_name",
                actual="该模型架构尚未配置权重存储根与基础目录",
                expected="先为架构绑定权重存储根与基础目录",
            )
        root = session.get(StorageRootRow, arch.storage_root_name)
        if root is None or root.usage_kind not in _WEIGHT_USAGES or not root.writable:
            raise model_input_error(
                stage="创建模型架构目录",
                field="storage_root_name",
                actual="目标权重存储根不存在、用途不匹配或处于只读状态",
                expected="可写且用途为 model_weights 或 mixed 的存储根",
            )
        require_root_writable(session, root.name, account_id=scope.account_id, role=scope.role)

    record = job_service.submit(
        JobRequest(actor_identity, context.now, context.audit),
        MODEL_ARCH_ENSURE_DIR_TYPE,
        {"arch_id": arch_id},
    )
    return _job_response(record, role=actor_identity.account.role)


@router.get(
    "/architectures/{arch_id}/admission-matrix",
    response_model=AdmissionMatrixResult,
    operation_id="get_model_admission_matrix",
)
def get_model_admission_matrix(
    arch_id: int,
    request: Request,
    context: AuthenticatedContext,
    only_stale: Annotated[bool, Query()] = False,
    auto_verdict: Annotated[AutoVerdict | None, Query()] = None,
    pipeline_decision: Annotated[PipelineDecision | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=128)] = None,
    include_removed: Annotated[bool, Query()] = False,
) -> AdmissionMatrixResult:
    """获取某模型架构下的全部可见数据集准入矩阵与实时新鲜度（ACL 彻底隔离）。"""
    _validate_positive_id(arch_id, "arch_id")
    engine = _require_engine(request)
    scope = _actor_scope(context)
    with session_scope(engine, read_only=True) as session:
        return list_admission_matrix(
            session,
            arch_id,
            scope=scope,
            filters=AdmissionMatrixFilter(
                only_stale=only_stale,
                auto_verdict=auto_verdict,
                pipeline_decision=pipeline_decision,
                search=search,
                include_removed=include_removed,
            ),
        )


@router.post(
    "/architectures/{arch_id}/checks",
    response_model=JobResponse,
    status_code=202,
    operation_id="submit_dataset_arch_checks",
)
def post_dataset_arch_checks(
    arch_id: int,
    body: RunArchChecksRequest,
    request: Request,
    context: AuthenticatedContext,
) -> JobResponse:
    """提交多版本 LeRobot 准入检测作业（校验架构存在且全部目标数据集对调用方可见）。"""
    _validate_positive_id(arch_id, "arch_id")
    engine = _require_engine(request)
    job_service = _require_job_service(request)
    actor_identity = identity(context)
    scope = _actor_scope(context)

    with session_scope(engine, read_only=True) as session:
        _require_arch_row(session, arch_id, stage="提交准入检测")
        for ds_id in body.dataset_ids:
            require_dataset_visible(session, ds_id, account_id=scope.account_id, role=scope.role)

    record = job_service.submit(
        JobRequest(actor_identity, context.now, context.audit),
        DATASET_ARCH_CHECK_TYPE,
        {
            "arch_id": arch_id,
            "dataset_ids": list(body.dataset_ids),
            "deep": body.deep,
        },
    )
    return _job_response(record, role=actor_identity.account.role)


@router.get(
    "/architectures/{arch_id}/checks/{dataset_id}",
    response_model=DatasetArchCheckView,
    operation_id="get_dataset_arch_check",
)
def get_dataset_arch_check_detail(
    arch_id: int, dataset_id: str, request: Request, context: AuthenticatedContext
) -> DatasetArchCheckView:
    """获取单数据集在指定模型架构下的完整自动检测报告（L1/L2/L3）与人工审核状态。"""
    _validate_positive_id(arch_id, "arch_id")
    engine = _require_engine(request)
    scope = _actor_scope(context)
    with session_scope(engine, read_only=True) as session:
        return get_dataset_arch_check(session, arch_id, dataset_id, scope=scope)


@router.put(
    "/architectures/{arch_id}/checks/{dataset_id}/review",
    response_model=DatasetArchCheckView,
    operation_id="save_dataset_arch_review",
)
def put_dataset_arch_review(
    arch_id: int,
    dataset_id: str,
    body: SaveManualReviewRequest,
    request: Request,
    context: AuthenticatedContext,
) -> DatasetArchCheckView:
    """保存人工复核清单与放行结论，并记录操作审计日志。"""
    _validate_positive_id(arch_id, "arch_id")
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=False)
        ctx = WriteContext(
            actor=ActorRef(actor_row.account_id, actor_row.display_name),
            audit=context.audit,
            now=context.now,
            role=actor_row.role,
        )
        return save_manual_review(
            session,
            arch_id,
            dataset_id,
            ManualReviewInput(
                manual_checklist=body.manual_checklist,
                pipeline_decision=body.pipeline_decision,
                decision_note=body.decision_note,
            ),
            ctx=ctx,
        )


@router.post(
    "/architectures/{arch_id}/checks/auto-review",
    response_model=AutoReviewResult,
    operation_id="auto_review_dataset_arch_checks",
)
def post_auto_review_dataset_arch_checks(
    arch_id: int,
    request: Request,
    context: AuthenticatedContext,
    body: AutoReviewChecksRequest | None = None,
) -> AutoReviewResult:
    """对当前账号可见且处于「待人工审核」的已检数据集按 L1/L2 规则批量执行智能初审。"""
    _validate_positive_id(arch_id, "arch_id")
    payload = AutoReviewChecksRequest() if body is None else body
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=False)
        ctx = WriteContext(
            actor=ActorRef(actor_row.account_id, actor_row.display_name),
            audit=context.audit,
            now=context.now,
            role=actor_row.role,
        )
        return auto_review_pending_checks(
            session,
            arch_id,
            dataset_ids=payload.dataset_ids,
            ctx=ctx,
        )


@router.get(
    "/architectures/{arch_id}/manifest",
    response_model=PassedManifestExport,
    operation_id="export_model_passed_manifest",
)
def get_model_passed_manifest(
    arch_id: int,
    request: Request,
    context: AuthenticatedContext,
    query: Annotated[ExportManifestQuery, Query()],
) -> PassedManifestExport:
    """导出经 ACL 严格过滤、跨根子集裁剪及可选勾选切片后的通过子集清单 JSON。"""
    _validate_positive_id(arch_id, "arch_id")
    engine = _require_engine(request)
    scope = _actor_scope(context)
    effective_only_ready = query.only_ready or query.only_ready_decision
    effective_exclude_stale = query.exclude_stale or query.only_fresh
    with session_scope(engine, read_only=True) as session:
        return export_passed_manifest(
            session,
            arch_id,
            scope=scope,
            now=context.now,
            options=ManifestExportOptions(
                only_ready=effective_only_ready,
                include_warn=query.include_warn,
                exclude_stale=effective_exclude_stale,
                dataset_ids=tuple(query.dataset_ids or ()),
                subset_paths=tuple(query.subset_paths or ()),
            ),
        )


@router.post(
    "/architectures/{arch_id}/manifest/save",
    response_model=SavedManifestResponse,
    operation_id="save_model_passed_manifest",
)
def post_save_model_passed_manifest(
    arch_id: int,
    request: Request,
    context: AuthenticatedContext,
    body: Annotated[SaveManifestRequest | None, Body()] = None,
) -> SavedManifestResponse:
    """将与 GET 完全同口径 ACL 过滤与切片后的通过子集清单原子保存到受控状态目录，供训练/工具直接读取。"""
    _validate_positive_id(arch_id, "arch_id")
    payload = body or SaveManifestRequest()
    engine = _require_engine(request)
    state_dir = _require_state_dir(request)
    scope = _actor_scope(context)
    with session_scope(engine, read_only=True) as session:
        from rdp.storage_access.acl import (
            is_acl_enforced_for_member,
            readable_root_names,
            storage_access_denied,
        )

        if is_acl_enforced_for_member(
            session, account_id=scope.account_id, role=scope.role
        ) and not readable_root_names(session, account_id=scope.account_id, role=scope.role):
            raise storage_access_denied(
                "当前账号未授权访问任何存储根，无法在服务端落盘保存训练清单",
                stage="导出模型通过子集清单",
            )
        manifest = export_passed_manifest(
            session,
            arch_id,
            scope=scope,
            now=context.now,
            options=ManifestExportOptions(
                only_ready=payload.only_ready,
                include_warn=payload.include_warn,
                exclude_stale=payload.exclude_stale,
                dataset_ids=payload.dataset_ids or (),
                subset_paths=payload.subset_paths or (),
            ),
        )
    file_path, filename, size_bytes = _write_saved_manifest(state_dir, manifest)
    _record_manifest_save_timestamp(scope.account_id, arch_id)
    return SavedManifestResponse(
        file_path=str(file_path),
        filename=filename,
        size_bytes=size_bytes,
        exported_at=manifest.exported_at,
        manifest=manifest,
    )


@router.get(
    "/datasets/{dataset_id}/summary",
    response_model=DatasetModelSummary,
    operation_id="get_dataset_model_summary",
)
def get_dataset_model_summary_endpoint(
    dataset_id: str, request: Request, context: AuthenticatedContext
) -> DatasetModelSummary:
    """供数据集详情页嵌入卡片消费：返回各架构准入状态与 ACL 过滤后的关联权重列表。"""
    engine = _require_engine(request)
    scope = _actor_scope(context)
    with session_scope(engine, read_only=True) as session:
        return get_dataset_model_summary(session, dataset_id, scope=scope)


@router.get(
    "/weights",
    response_model=ModelWeightListResult,
    operation_id="list_model_weights",
)
def get_model_weights(
    request: Request,
    context: AuthenticatedContext,
    query: Annotated[ListWeightsQuery, Query()],
) -> ModelWeightListResult:
    """列出当前账号有权读取的权重台账及总计数/总字节数（ACL 过滤，支持筛选独立通用模型）。"""
    engine = _require_engine(request)
    scope = _actor_scope(context)
    with session_scope(engine, read_only=True) as session:
        return list_weights(
            session,
            scope=scope,
            filters=WeightFilter(
                arch_id=query.arch_id,
                standalone_only=query.standalone_only,
                weight_kind=query.weight_kind,
                disk_status=query.disk_status,
                status=query.status,
                storage_root_name=query.storage_root_name,
                search=query.search,
            ),
        )


def _resolve_standalone_scan_location(
    session: object,
    raw_root_name: str | None,
    raw_base_rel_dir: str | None,
    *,
    stage: str,
) -> tuple[StorageRootRow, str]:
    """解析并校验独立模型目录扫描所使用的存储根与规范相对目录。"""
    from sqlalchemy.orm import Session

    if not isinstance(session, Session):
        raise DefectError()
    settings = session.get(ModelSettingsRow, 1)
    cleaned_root = raw_root_name.strip() if raw_root_name else None
    root_name = cleaned_root or (
        settings.default_storage_root_name if settings is not None else None
    )
    if not root_name:
        raise model_input_error(
            stage=stage,
            field="storage_root_name",
            actual="未指定权重存储根，且尚未配置全局默认权重存储根",
            expected="选择用途为 model_weights 或 mixed 的存储根",
        )
    root = session.get(StorageRootRow, root_name)
    if root is None or root.usage_kind not in _WEIGHT_USAGES:
        raise model_input_error(
            stage=stage,
            field="storage_root_name",
            actual="目标权重存储根不存在或用途不支持权重扫描",
            expected="usage_kind 为 model_weights 或 mixed 的存储根",
        )
    raw_rel = (
        raw_base_rel_dir
        if raw_base_rel_dir is not None
        else (settings.default_base_rel_dir if settings is not None else None)
    )
    if raw_rel is None or not raw_rel.strip():
        norm_rel = ""
    else:
        try:
            norm_rel = normalize_ignore_rel_path(raw_rel.strip())
        except Exception as error:
            raise model_input_error(
                stage=stage,
                field="base_rel_dir",
                actual="独立模型分类子目录路径非法",
                expected="不含前导 /、.. 或控制字符的规范相对路径",
            ) from error
    return root, norm_rel


@router.post(
    "/weights/scan",
    response_model=JobResponse,
    status_code=202,
    operation_id="scan_standalone_model_weights",
)
def post_scan_standalone_weights(
    request: Request,
    context: AuthenticatedContext,
    body: Annotated[ScanStandaloneWeightsRequest | None, Body()] = None,
) -> JobResponse:
    """提交独立通用模型（不绑定准入架构）一级权重目录扫描作业。"""
    payload = body or ScanStandaloneWeightsRequest()
    engine = _require_engine(request)
    job_service = _require_job_service(request)
    actor_identity = identity(context)
    scope = _actor_scope(context)

    with session_scope(engine, read_only=True) as session:
        root, norm_rel = _resolve_standalone_scan_location(
            session,
            payload.storage_root_name,
            payload.base_rel_dir,
            stage="扫描独立模型权重",
        )
        if payload.auto_register:
            if not root.writable:
                raise model_input_error(
                    stage="扫描独立模型权重",
                    field="auto_register",
                    actual="只读存储根不允许开启 auto_register 自动入账",
                    expected="可写存储根或关闭 auto_register",
                )
            require_root_writable(session, root.name, account_id=scope.account_id, role=scope.role)
        else:
            require_root_readable(session, root.name, account_id=scope.account_id, role=scope.role)
        resolved_root_name = root.name

    record = job_service.submit(
        JobRequest(actor_identity, context.now, context.audit),
        MODEL_WEIGHTS_SCAN_TYPE,
        {
            "arch_id": None,
            "storage_root_name": resolved_root_name,
            "base_rel_dir": norm_rel,
            "auto_register": payload.auto_register,
            "default_weight_kind": payload.default_weight_kind,
        },
    )
    return _job_response(record, role=actor_identity.account.role)


@router.get(
    "/weights/scan/latest",
    response_model=LatestWeightsScanResponse,
    operation_id="get_latest_standalone_weights_scan",
)
def get_latest_standalone_weights_scan(
    request: Request,
    context: AuthenticatedContext,
    storage_root_name: Annotated[str | None, Query(max_length=64)] = None,
    base_rel_dir: Annotated[str | None, Query(max_length=512)] = None,
) -> LatestWeightsScanResponse:
    """返回指定存储根与分类子目录下最近一次独立模型权重扫描作业状态及候选快照。"""
    engine = _require_engine(request)
    paths = _optional_paths(request)
    actor_identity = identity(context)
    scope = _actor_scope(context)

    latest_record = None
    with session_scope(engine, read_only=True) as session:
        root, norm_rel = _resolve_standalone_scan_location(
            session,
            storage_root_name,
            base_rel_dir,
            stage="读取独立模型扫描结果",
        )
        require_root_readable(session, root.name, account_id=scope.account_id, role=scope.role)
        resolved_root_name = root.name
        matched_job_id = session.scalar(
            select(JobRow.job_id)
            .where(
                JobRow.type_name == MODEL_WEIGHTS_SCAN_TYPE,
                func.json_extract(JobRow.parameters, "$.arch_id").is_(None),
                func.json_extract(JobRow.parameters, "$.storage_root_name") == resolved_root_name,
                func.coalesce(func.json_extract(JobRow.parameters, "$.base_rel_dir"), "")
                == norm_rel,
            )
            .order_by(JobRow.job_id.desc())
            .limit(1)
        )
        if matched_job_id is not None:
            latest_record = find_job(session, matched_job_id)

    if latest_record is None:
        return LatestWeightsScanResponse(
            arch_id=None,
            storage_root_name=resolved_root_name,
            base_rel_dir=norm_rel,
            job=None,
            snapshot=None,
        )
    snapshot = (
        read_weights_scan_snapshot(paths, latest_record.job_id) if paths is not None else None
    )
    return LatestWeightsScanResponse(
        arch_id=None,
        storage_root_name=resolved_root_name,
        base_rel_dir=norm_rel,
        job=_job_response(latest_record, role=Role(actor_identity.account.role)),
        snapshot=snapshot,
    )


@router.get(
    "/weights/{weight_id}",
    response_model=ModelWeightView,
    operation_id="get_model_weight",
)
def get_model_weight_detail(
    weight_id: int, request: Request, context: AuthenticatedContext
) -> ModelWeightView:
    """读取单条权重详情（无对应存储根读权限报 403）。"""
    _validate_positive_id(weight_id, "weight_id")
    engine = _require_engine(request)
    scope = _actor_scope(context)
    with session_scope(engine, read_only=True) as session:
        return get_weight(session, weight_id, scope=scope)


@router.post(
    "/weights",
    response_model=ModelWeightView,
    status_code=201,
    operation_id="create_model_weight",
)
def post_model_weight(
    body: CreateWeightRequest, request: Request, context: AuthenticatedContext
) -> ModelWeightView:
    """手动登记或占位模型权重并返回完整落盘路径（若命中最近一次扫描快照则直接带入就绪体积与文件数）。"""
    engine = _require_engine(request)
    paths = _optional_paths(request)
    # 在进入 BEGIN IMMEDIATE 排他写事务前先完成扫描作业查询与磁盘快照读取，避免文件 I/O 期间长持写锁。
    initial_scan = _lookup_scanned_weight_candidate(
        engine,
        paths,
        body.arch_id,
        body.storage_rel_path,
        storage_root_name=body.storage_root_name,
        base_rel_dir=body.base_rel_dir,
    )
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=False)
        ctx = WriteContext(
            actor=ActorRef(actor_row.account_id, actor_row.display_name),
            audit=context.audit,
            now=context.now,
            role=actor_row.role,
        )
        return create_weight(
            session,
            CreateWeightInput(
                arch_id=body.arch_id,
                name=body.name,
                storage_rel_path=body.storage_rel_path,
                description=body.description,
                weight_kind=body.weight_kind,
                dataset_ids=body.dataset_ids,
                storage_root_name=body.storage_root_name,
                base_rel_dir=body.base_rel_dir,
            ),
            ctx=ctx,
            initial_scan=initial_scan,
        )


def _lookup_scanned_weight_candidate(
    engine: Engine,
    paths: StatePaths | None,
    arch_id: int | None,
    raw_rel_path: str,
    *,
    storage_root_name: str | None = None,
    base_rel_dir: str | None = None,
) -> tuple[Literal["present"], int | None, int | None, datetime | None] | None:
    """在写事务外先按只读查询定位最近一次权重扫描作业编号，再于无事务状态读取快照候选。"""
    if paths is None:
        return None
    cleaned = raw_rel_path.strip().strip("/")
    if not cleaned:
        return None
    with session_scope(engine, read_only=True) as session:
        if arch_id is not None:
            matched_job_id = session.scalar(
                select(JobRow.job_id)
                .where(
                    JobRow.type_name == MODEL_WEIGHTS_SCAN_TYPE,
                    func.json_extract(JobRow.parameters, "$.arch_id") == arch_id,
                )
                .order_by(JobRow.job_id.desc())
                .limit(1)
            )
        else:
            settings = session.get(ModelSettingsRow, 1)
            eff_root = (storage_root_name.strip() if storage_root_name else None) or (
                settings.default_storage_root_name if settings is not None else None
            )
            if not eff_root:
                return None
            raw_base = (
                base_rel_dir
                if base_rel_dir is not None
                else (settings.default_base_rel_dir if settings is not None else None)
            )
            eff_base = ""
            if raw_base and raw_base.strip():
                try:
                    eff_base = normalize_ignore_rel_path(raw_base.strip())
                except Exception:
                    return None
            matched_job_id = session.scalar(
                select(JobRow.job_id)
                .where(
                    JobRow.type_name == MODEL_WEIGHTS_SCAN_TYPE,
                    func.json_extract(JobRow.parameters, "$.arch_id").is_(None),
                    func.json_extract(JobRow.parameters, "$.storage_root_name") == eff_root,
                    func.coalesce(func.json_extract(JobRow.parameters, "$.base_rel_dir"), "")
                    == eff_base,
                )
                .order_by(JobRow.job_id.desc())
                .limit(1)
            )
    if matched_job_id is None:
        return None
    snapshot = read_weights_scan_snapshot(paths, matched_job_id)
    if snapshot is None:
        return None
    for cand in snapshot.unregistered_candidates:
        if cand.storage_rel_path == cleaned and cand.disk_status == "present":
            return ("present", cand.size_bytes, cand.file_count, snapshot.scanned_at)
    return None


@router.patch(
    "/weights/{weight_id}",
    response_model=ModelWeightView,
    operation_id="update_model_weight",
)
def patch_model_weight(
    weight_id: int,
    body: UpdateWeightRequest,
    request: Request,
    context: AuthenticatedContext,
) -> ModelWeightView:
    """编辑权重元数据（name/description/weight_kind/dataset_ids/status），不触碰磁盘。"""
    _validate_positive_id(weight_id, "weight_id")
    fields = body.model_fields_set
    if "name" in fields and body.name is None:
        raise model_input_error(
            stage="更新模型权重", field="name", actual="name 不允许为 null", expected="非空权重名"
        )
    if "weight_kind" in fields and body.weight_kind is None:
        raise model_input_error(
            stage="更新模型权重",
            field="weight_kind",
            actual="weight_kind 不允许为 null",
            expected="合法权重类别",
        )
    if "dataset_ids" in fields and body.dataset_ids is None:
        raise model_input_error(
            stage="更新模型权重",
            field="dataset_ids",
            actual="dataset_ids 不允许为 null",
            expected="字符串数组",
        )
    if "status" in fields and body.status is None:
        raise model_input_error(
            stage="更新模型权重", field="status", actual="status 不允许为 null", expected="合法状态"
        )
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=False)
        ctx = WriteContext(
            actor=ActorRef(actor_row.account_id, actor_row.display_name),
            audit=context.audit,
            now=context.now,
            role=actor_row.role,
        )
        return update_weight(
            session,
            weight_id,
            UpdateWeightInput(
                name=body.name if "name" in fields and body.name is not None else UNSET,
                description=body.description if "description" in fields else UNSET,
                weight_kind=(
                    body.weight_kind
                    if "weight_kind" in fields and body.weight_kind is not None
                    else UNSET
                ),
                dataset_ids=(
                    body.dataset_ids
                    if "dataset_ids" in fields and body.dataset_ids is not None
                    else UNSET
                ),
                status=body.status if "status" in fields and body.status is not None else UNSET,
                arch_id=body.arch_id if "arch_id" in fields else UNSET,
            ),
            ctx=ctx,
        )


@router.post(
    "/weights/{weight_id}/status",
    response_model=ModelWeightView,
    operation_id="set_model_weight_status",
)
def post_model_weight_status(
    weight_id: int,
    body: SetWeightStatusRequest,
    request: Request,
    context: AuthenticatedContext,
) -> ModelWeightView:
    """归档、停用或恢复权重状态（绝不提供物理删盘）。"""
    _validate_positive_id(weight_id, "weight_id")
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=False)
        ctx = WriteContext(
            actor=ActorRef(actor_row.account_id, actor_row.display_name),
            audit=context.audit,
            now=context.now,
            role=actor_row.role,
        )
        return set_weight_status(session, weight_id, status=body.status, ctx=ctx)


@router.post(
    "/architectures/{arch_id}/weights/scan",
    response_model=JobResponse,
    status_code=202,
    operation_id="scan_model_architecture_weights",
)
def post_scan_model_weights(
    arch_id: int,
    request: Request,
    context: AuthenticatedContext,
    body: Annotated[ScanModelWeightsRequest | None, Body()] = None,
) -> JobResponse:
    """提交模型架构一级权重目录扫描作业（普通扫描需权重根 read，auto_register 需 read_write）。"""
    _validate_positive_id(arch_id, "arch_id")
    payload = body or ScanModelWeightsRequest()
    engine = _require_engine(request)
    job_service = _require_job_service(request)
    actor_identity = identity(context)
    scope = _actor_scope(context)

    with session_scope(engine, read_only=True) as session:
        arch = _require_arch_row(session, arch_id, stage="扫描模型权重")
        weights_rel = resolve_arch_weights_rel_dir(arch.base_rel_dir, arch.weights_rel_dir)
        if not arch.storage_root_name or not weights_rel:
            raise model_input_error(
                stage="扫描模型权重",
                field="storage_root_name",
                actual="该模型架构尚未配置权重存储根与基础目录",
                expected="先为架构绑定权重存储根与目录",
            )
        root = session.get(StorageRootRow, arch.storage_root_name)
        if root is None or root.usage_kind not in _WEIGHT_USAGES:
            raise model_input_error(
                stage="扫描模型权重",
                field="storage_root_name",
                actual="目标权重存储根不存在或用途不支持权重扫描",
                expected="usage_kind 为 model_weights 或 mixed 的存储根",
            )
        if payload.auto_register:
            if not root.writable:
                raise model_input_error(
                    stage="扫描模型权重",
                    field="auto_register",
                    actual="只读存储根不允许开启 auto_register 自动入账",
                    expected="可写存储根或关闭 auto_register",
                )
            require_root_writable(session, root.name, account_id=scope.account_id, role=scope.role)
        else:
            require_root_readable(session, root.name, account_id=scope.account_id, role=scope.role)

    record = job_service.submit(
        JobRequest(actor_identity, context.now, context.audit),
        MODEL_WEIGHTS_SCAN_TYPE,
        {
            "arch_id": arch_id,
            "auto_register": payload.auto_register,
            "default_weight_kind": payload.default_weight_kind,
        },
    )
    return _job_response(record, role=actor_identity.account.role)


@router.get(
    "/architectures/{arch_id}/weights/scan/latest",
    response_model=LatestWeightsScanResponse,
    operation_id="get_latest_model_weights_scan",
)
def get_latest_model_weights_scan(
    arch_id: int, request: Request, context: AuthenticatedContext
) -> LatestWeightsScanResponse:
    """返回指定模型架构最近一次权重扫描作业状态及未登记一级目录候选快照。"""
    _validate_positive_id(arch_id, "arch_id")
    engine = _require_engine(request)
    paths = _optional_paths(request)
    actor_identity = identity(context)
    scope = _actor_scope(context)

    latest_record = None
    with session_scope(engine, read_only=True) as session:
        arch = _require_arch_row(session, arch_id, stage="读取权重扫描结果")
        if arch.storage_root_name:
            require_root_readable(
                session, arch.storage_root_name, account_id=scope.account_id, role=scope.role
            )
        matched_job_id = session.scalar(
            select(JobRow.job_id)
            .where(
                JobRow.type_name == MODEL_WEIGHTS_SCAN_TYPE,
                func.json_extract(JobRow.parameters, "$.arch_id") == arch_id,
            )
            .order_by(JobRow.job_id.desc())
            .limit(1)
        )
        if matched_job_id is not None:
            latest_record = find_job(session, matched_job_id)

    if latest_record is None:
        return LatestWeightsScanResponse(arch_id=arch_id, job=None, snapshot=None)
    snapshot = (
        read_weights_scan_snapshot(paths, latest_record.job_id) if paths is not None else None
    )
    return LatestWeightsScanResponse(
        arch_id=arch_id,
        job=_job_response(latest_record, role=Role(actor_identity.account.role)),
        snapshot=snapshot,
    )


def _actor_scope(context: AccountRequestContext) -> ActorScope:
    """提取已认证账号的 ACL 查询视角。"""
    ident = identity(context)
    return ActorScope(account_id=ident.account.account_id, role=ident.account.role.value)


def _require_arch_row(session: object, arch_id: int, *, stage: str) -> ModelArchitectureRow:
    """在当前 Session 中查架构行，不存在抛 404。"""
    from sqlalchemy.orm import Session

    if not isinstance(session, Session):
        raise DefectError()
    row = session.get(ModelArchitectureRow, arch_id)
    if row is None:
        raise model_not_found(
            stage=stage, key="arch_id", value=str(arch_id), actual=f"模型架构 #{arch_id} 不存在"
        )
    return row


def _validate_positive_id(value: int, field: str) -> None:
    """校验路径参数为 SQLite 合法正整数编号。"""
    if value < 1 or value > MAX_SQLITE_INTEGER:
        raise model_input_error(
            stage="参数校验",
            field=field,
            actual=f"{field} 必须是合法正整数编号",
            expected=f"1 至 {MAX_SQLITE_INTEGER} 之间的整数",
        )


def _require_engine(request: Request) -> Engine:
    """提取应用数据库引擎；离线或未装配时返回 502。"""
    engine = getattr(request.app.state, "models_engine", None) or getattr(
        request.app.state, "database_engine", None
    )
    if engine is None:
        raise _service_unavailable("数据库未启用，无法处理模型管理请求")
    if not isinstance(engine, Engine):
        raise DefectError()
    return engine


def _require_job_service(request: Request) -> JobService:
    """提取应用作业提交服务；未装配时返回 502。"""
    service = getattr(request.app.state, "models_job_service", None) or getattr(
        request.app.state, "job_service", None
    )
    if service is None:
        raise _service_unavailable("作业服务尚未装配，无法提交后台检测或扫描任务")
    if not isinstance(service, JobService):
        raise DefectError()
    return service


def _optional_paths(request: Request) -> StatePaths | None:
    """提取可选状态目录布局（用于读取权重扫描结果快照）。"""
    paths = getattr(request.app.state, "models_paths", None) or getattr(
        request.app.state, "job_paths", None
    )
    if paths is None:
        return None
    if not isinstance(paths, StatePaths):
        raise DefectError()
    return paths


def _require_state_dir(request: Request) -> Path:
    """提取模型清单保存使用的受控状态根目录；未装配时返回结构化 502。"""
    explicit = getattr(request.app.state, "models_state_dir", None)
    if explicit is not None:
        if not isinstance(explicit, Path):
            raise DefectError()
        return explicit
    for attr in ("models_paths", "paths", "job_paths"):
        candidate = getattr(request.app.state, attr, None)
        if candidate is not None:
            if not isinstance(candidate, StatePaths):
                raise DefectError()
            return candidate.root
    raise _service_unavailable("状态目录尚未装配，无法保存模型通过子集清单文件")


def _write_saved_manifest(state_dir: Path, manifest: PassedManifestExport) -> tuple[Path, str, int]:
    """将通过子集清单原子写入 <state_dir>/model-manifests/ 并按修改时间清理超出上限的历史文件。"""
    manifests_dir = state_dir / _MODEL_MANIFESTS_DIRNAME
    if manifests_dir.is_symlink():
        raise _manifest_save_error(
            actual=f"受控清单目录 {manifests_dir} 为软链接，拒绝写入",
            expected="位于平台状态目录下的普通目录",
        )
    timestamp = manifest.exported_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    filename = f"{manifest.arch_slug}-{timestamp}-{secrets.token_hex(4)}.json"
    target = manifests_dir / filename
    payload_bytes = (
        json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    temporary: Path | None = None
    try:
        manifests_dir.mkdir(parents=True, exist_ok=True)
        # 先写入同目录临时文件并 fsync，再原子替换，确保调用方绝不读到半截 JSON（规范 2.6）。
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=manifests_dir,
            prefix=".manifest-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(payload_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
    except OSError as error:
        raise _manifest_save_error(
            actual=f"写入清单文件失败：{error}",
            expected="受控状态目录可写且磁盘空间充足",
        ) from error
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    _prune_saved_manifests(manifests_dir, keep_path=target)
    return target, filename, len(payload_bytes)


def _record_manifest_save_timestamp(account_id: int, arch_id: int) -> None:
    """记录账号在指定架构下最近一次保存清单的单调时间，并严格将缓存大小约束在 256 项以内。"""
    key = (account_id, arch_id)
    with _MANIFEST_SAVE_LOCK:
        _MANIFEST_SAVE_TS[key] = _monotonic()
        _MANIFEST_SAVE_TS.move_to_end(key)
        while len(_MANIFEST_SAVE_TS) > _MANIFEST_SAVE_TS_LIMIT:
            _MANIFEST_SAVE_TS.popitem(last=False)


def _prune_saved_manifests(manifests_dir: Path, *, keep_path: Path) -> None:
    """当历史清单文件超过保留上限时，按修改时间从旧到新清理多余文件，始终保留刚写入文件。"""
    candidates: list[tuple[int, str, Path]] = []
    try:
        entries = list(manifests_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(".") or not entry.name.endswith(".json") or entry.is_symlink():
            continue
        try:
            stat_info = entry.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(stat_info.st_mode):
            continue
        candidates.append((stat_info.st_mtime_ns, entry.name, entry))
    excess = len(candidates) - _MAX_SAVED_MANIFEST_FILES
    if excess <= 0:
        return
    candidates.sort(key=lambda item: (item[0], item[1]))
    removed = 0
    for _, _, path in candidates:
        if path == keep_path:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            continue
        removed += 1
        if removed >= excess:
            break


def _manifest_save_error(*, actual: str, expected: str) -> ExternalError:
    """构造受控清单落盘失败的 502 结构化诊断。"""
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="保存通过子集清单",
                source="平台",
                objects=(),
                rule="models.manifest.save",
                actual=actual,
                expected=expected,
                consequence="本次清单未写入受控状态目录，既有历史文件保持不变",
                next_step="检查平台状态目录权限与磁盘空间后重试",
            ),
        )
    )


def _service_unavailable(actual: str) -> ExternalError:
    """构造 502 外部依赖未就绪诊断。"""
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="模型管理入口",
                source="平台",
                objects=(),
                rule="models.configuration",
                actual=actual,
                expected="Web 服务已完整装配数据库与作业服务",
                consequence="当前请求未执行",
                next_step="检查服务启动装配并重试",
            ),
        )
    )
