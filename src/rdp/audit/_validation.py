"""日志领域的纯字段校验，复用Pydantic、UTC与诊断工具；不读库或记录输入原文。"""

import json
from dataclasses import replace
from datetime import datetime

from pydantic import ValidationError

from rdp.audit._context import validate_context
from rdp.audit.errors import AuditInputError
from rdp.audit.job_contracts import validate_job_operation
from rdp.audit.policy import MAX_DETAILS_BYTES
from rdp.audit.types import (
    AUDIT_OBJECT_KINDS,
    NAVIGATION_OPERATIONS,
    OPERATION_DETAIL_FIELDS,
    AuditValues,
    LoginEvent,
    LoginKind,
    LoginResult,
    ObjectRef,
    OperationDetails,
    OperationEvent,
    OperationResult,
    OperationType,
)
from rdp.infra.actors import OPS_ACTOR, SYSTEM_ACTOR, ActorRef, is_display_name
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import DefectError, DiagnosticCategory
from rdp.infra.ids import MAX_SQLITE_INTEGER
from rdp.infra.timeutil import ensure_utc


def invalid(field: str) -> AuditInputError:
    """仅用可信字段名构造安全诊断，不把任意拒绝值或序列化异常挂到错误链。"""
    return AuditInputError(invalid_field(field, "符合日志字段类型、范围和组合约束").diagnostics)


def identifier(value: object) -> int:
    """严格限制SQLite正整数编号，拒绝bool与浮点等隐式转换。"""
    if type(value) is not int or not 1 <= value <= MAX_SQLITE_INTEGER:
        raise invalid("account_id")
    return value


def moment(value: datetime) -> datetime:
    """沿用基础层UTC换算，日期边界溢出与naive值都不回显。"""
    try:
        return ensure_utc(value)
    except (TypeError, ValueError, OverflowError):
        raise invalid("occurred_at") from None


def name(value: object) -> str:
    """历史名字保留原文但拒绝空白边界和不可显示的控制字符。"""
    if not is_display_name(value):
        raise invalid("name")
    return value


def actor(value: object) -> None:
    """账号身份保持原编号；空编号只允许 OPS_ACTOR 或 SYSTEM_ACTOR 两个固定身份。"""
    if not isinstance(value, ActorRef):
        raise invalid("actor")
    name(value.name)
    if value.account_id is None:
        if value.name not in {OPS_ACTOR.name, SYSTEM_ACTOR.name}:
            raise invalid("actor")
    else:
        identifier(value.account_id)


# Platform v2 新增的 5 类对象允许使用非纯数字稳定标识（如存储根名、复合核验键或 settings）。
_NON_DECIMAL_OBJECT_KINDS = frozenset(
    {
        "storage_root",
        "storage_root_acl",
        "model_architecture",
        "model_weight",
        "dataset_arch_check",
    }
)


def target(value: object) -> None:
    """限定对象类型及规范账号/作业编号文本，不把设置对象的键当作账号。"""
    if not isinstance(value, ObjectRef) or value.kind not in AUDIT_OBJECT_KINDS:
        raise invalid("target")
    name(value.name)
    if value.kind == "dataset_index":
        if value.object_id != "all" or value.name != "数据集索引":
            raise invalid("target")
    elif value.kind == "audit_settings":
        if value.object_id != "retention" or value.name != "日志保留期":
            raise invalid("target")
    elif value.kind in _NON_DECIMAL_OBJECT_KINDS:
        if value.object_id is not None and not is_display_name(value.object_id):
            raise invalid("target")
    elif value.object_id is not None:
        key = value.object_id
        if len(key) > 19 or not key.isascii() or not key.isdecimal() or str(int(key)) != key:
            raise invalid("target")
        identifier(int(key))
        if value.kind == "navigation_write" and value.name not in {
            f"写导航层 #{key}",
            f"平台自动：写导航层 #{key}",
        }:
            raise invalid("target")
    elif value.kind == "navigation_write":
        raise invalid("target")


def details(value: object, operation: OperationType) -> OperationDetails:
    """重验已构造模型，防止model_construct/model_copy绕过边界及逐操作白名单。"""
    if not isinstance(value, OperationDetails):
        raise invalid("details")
    try:
        checked = OperationDetails.model_validate(
            value.model_dump(exclude_none=True, warnings=False)
        )
        encoded = checked.model_dump(mode="json", exclude_none=True)
        if len(json.dumps(encoded, ensure_ascii=False).encode("utf-8")) > MAX_DETAILS_BYTES:
            raise invalid("details")
    except (ValidationError, TypeError, ValueError, UnicodeError):
        raise invalid("details") from None
    allowed = OPERATION_DETAIL_FIELDS[operation]
    if not (checked.before.model_fields_set | checked.after.model_fields_set) <= allowed:
        raise invalid("details")
    return checked


def operation(value: OperationEvent) -> OperationEvent:
    """验证一条操作事件的类型、上下文和成功/失败结构，返回UTC副本。"""
    validate_context(value.context, request=False)
    actor(value.actor)
    target(value.target)
    checked = details(value.details, value.operation)
    operation_shape(value, checked)
    if value.result is OperationResult.SUCCESS:
        if value.failure_category is not None:
            raise invalid("failure_category")
    elif not isinstance(value.failure_category, DiagnosticCategory) or checked.after.model_dump(
        exclude_none=True
    ):
        raise invalid("failure_category")
    return replace(value, occurred_at=moment(value.occurred_at), details=checked)


def operation_shape(value: OperationEvent, checked: OperationDetails) -> None:
    """区分创建、删除与设置的前后值，避免撤回结构把未提交状态当成事实。"""
    if value.target.kind == "job" or value.operation in {
        OperationType.SUBMIT_JOB,
        OperationType.CANCEL_JOB,
    }:
        validate_job_operation(value, checked)
        return
    if value.operation is OperationType.REBUILD_INDEX or value.target.kind == "dataset_index":
        if (
            value.operation is not OperationType.REBUILD_INDEX
            or value.target.kind != "dataset_index"
            or value.actor != OPS_ACTOR
        ):
            raise invalid("target")
        return
    if (value.operation in NAVIGATION_OPERATIONS) != (value.target.kind == "navigation_write"):
        raise invalid("target")
    _collection_target(value)
    _platform_v2_target(value)
    creating = value.operation in {OperationType.CREATE_ACCOUNT, OperationType.CREATE_FIRST_ADMIN}
    if creating and checked.before.model_dump(exclude_none=True):
        raise invalid("before")
    if value.operation in {
        OperationType.DELETE_ACCOUNT,
        OperationType.DELETE_MODEL_ARCHITECTURE,
    } and checked.after.model_dump(exclude_none=True):
        raise invalid("after")
    if (value.operation is OperationType.SET_RETENTION) != (value.target.kind == "audit_settings"):
        raise invalid("target")
    if value.result is OperationResult.SUCCESS and value.target.object_id is None:
        raise invalid("target")


def _collection_target(value: OperationEvent) -> None:
    """机器人及词表操作必须使用各自对象类型，防止编号空间混淆。"""
    robot_operations = {
        OperationType.CREATE_ROBOT,
        OperationType.UPDATE_ROBOT,
        OperationType.RETIRE_ROBOT,
        OperationType.RESTORE_ROBOT,
        OperationType.DELETE_ROBOT,
    }
    term_operations = {
        OperationType.CREATE_COLLECTION_TERM,
        OperationType.UPDATE_COLLECTION_TERM,
        OperationType.RETIRE_COLLECTION_TERM,
        OperationType.RESTORE_COLLECTION_TERM,
        OperationType.DELETE_COLLECTION_TERM,
    }
    if (value.operation in robot_operations) != (value.target.kind == "robot"):
        raise invalid("target")
    if (value.operation in term_operations) != (
        value.target.kind in {"collection_method", "collection_purpose"}
    ):
        raise invalid("target")


def _platform_v2_target(value: OperationEvent) -> None:
    """Platform v2 的存储根、权限及模型操作须与各自对象种类严格对应。"""
    groups = (
        (
            {
                OperationType.CREATE_STORAGE_ROOT,
                OperationType.UPDATE_STORAGE_ROOT,
                OperationType.DELETE_STORAGE_ROOT,
                OperationType.ADD_STORAGE_SCAN_IGNORE,
                OperationType.REMOVE_STORAGE_SCAN_IGNORE,
                OperationType.DISMISS_STORAGE_PATH_MIGRATION,
            },
            "storage_root",
        ),
        ({OperationType.SET_STORAGE_ROOT_PERMISSIONS}, "storage_root_acl"),
        (
            {
                OperationType.CREATE_MODEL_ARCHITECTURE,
                OperationType.UPDATE_MODEL_ARCHITECTURE,
                OperationType.RETIRE_MODEL_ARCHITECTURE,
                OperationType.RESTORE_MODEL_ARCHITECTURE,
                OperationType.DELETE_MODEL_ARCHITECTURE,
                OperationType.UPDATE_MODEL_SETTINGS,
            },
            "model_architecture",
        ),
        (
            {
                OperationType.CREATE_MODEL_WEIGHT,
                OperationType.UPDATE_MODEL_WEIGHT,
                OperationType.RETIRE_MODEL_WEIGHT,
                OperationType.RESTORE_MODEL_WEIGHT,
            },
            "model_weight",
        ),
        ({OperationType.REVIEW_DATASET_ARCHITECTURE}, "dataset_arch_check"),
    )
    for operations, kind in groups:
        if (value.operation in operations) != (value.target.kind == kind):
            raise invalid("target")


def login(value: LoginEvent) -> LoginEvent:
    """登录类型与结果必须相容，未知身份不允许通过任何名字字段保存输入原文。"""
    validate_context(value.context, request=False)
    if value.kind is not LoginKind.LOGIN and value.result is not LoginResult.SUCCESS:
        raise invalid("login_result")
    if value.result is LoginResult.FAILURE:
        if not isinstance(value.failure_category, DiagnosticCategory):
            raise invalid("failure_category")
    elif value.failure_category is not None:
        raise invalid("failure_category")
    login_identity(value)
    return replace(value, occurred_at=moment(value.occurred_at))


def login_identity(value: LoginEvent) -> None:
    """未知账号或未确认身份的执行故障必须匿名，已确认身份保留完整快照。"""
    if value.account is None:
        if (
            value.result not in {LoginResult.ACCOUNT_MISSING, LoginResult.FAILURE}
            or value.login_name is not None
        ):
            raise invalid("account")
        if value.context.request_id is not None:
            raise DefectError()
    else:
        actor(value.account)
        identifier(value.account.account_id)
        if value.result is LoginResult.ACCOUNT_MISSING or value.login_name is None:
            raise invalid("login_name")
        try:
            AuditValues(login_name=value.login_name)
        except ValidationError:
            raise invalid("login_name") from None
