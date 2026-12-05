"""模型架构、权重仓库与数据集准入领域异常（领域层，Platform v2 M2-B）。

复用基础层统一五段诊断与四类错误映射，将业务错误精确对应到 404 / 409 / 422。
"""

from http import HTTPStatus
from typing import ClassVar

from rdp.infra.diagnostics import (
    ConflictError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    InputError,
)


class ModelNotFoundError(InputError):
    """目标模型架构、权重或准入核验记录不存在，由统一边界映射为 HTTP 404。"""

    http_status: ClassVar[HTTPStatus] = HTTPStatus.NOT_FOUND


class ModelInputError(InputError):
    """模型管理或核验参数不满足领域契约，由统一边界映射为 HTTP 422。"""

    http_status: ClassVar[HTTPStatus] = HTTPStatus.UNPROCESSABLE_ENTITY


class ModelConflictError(ConflictError):
    """模型名称、标识或物理目录绑定与现有记录冲突，由统一边界映射为 HTTP 409。"""

    http_status: ClassVar[HTTPStatus] = HTTPStatus.CONFLICT


def model_not_found(
    *,
    stage: str,
    key: str,
    value: str,
    actual: str,
    next_step: str = "请刷新列表核对目标编号后重试",
) -> ModelNotFoundError:
    """构造带统一五段诊断的 404 异常。"""
    return ModelNotFoundError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.INPUT,
                stage=stage,
                source="平台",
                objects=(DiagnosticObject(key=key, value=value),),
                rule="model_registry.not_found",
                actual=actual,
                expected="目标记录已存在",
                consequence="请求未执行任何修改",
                next_step=next_step,
            ),
        )
    )


def model_input_error(
    *,
    stage: str,
    field: str,
    actual: str,
    expected: str,
    rule: str = "model_registry.invalid_input",
    next_step: str = "请按约束修正参数后重试",
) -> ModelInputError:
    """构造带统一五段诊断的 422 输入异常。"""
    return ModelInputError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.INPUT,
                stage=stage,
                source="平台",
                objects=(DiagnosticObject(key="field", value=field),),
                rule=rule,
                actual=actual,
                expected=expected,
                consequence="请求被拒绝，未修改任何记录",
                next_step=next_step,
            ),
        )
    )


def model_conflict(
    *,
    stage: str,
    key: str,
    value: str,
    rule: str,
    actual: str,
    expected: str,
    next_step: str = "请调整名称或目录配置后重试",
) -> ModelConflictError:
    """构造带统一五段诊断的 409 冲突异常。"""
    return ModelConflictError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.CONFLICT,
                stage=stage,
                source="平台",
                objects=(DiagnosticObject(key=key, value=value),),
                rule=rule,
                actual=actual,
                expected=expected,
                consequence="操作已取消，既有数据未改动",
                next_step=next_step,
            ),
        )
    )
