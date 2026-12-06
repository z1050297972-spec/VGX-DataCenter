"""数据集内部五段诊断构造；只补对象和后果，不记录日志或改变作业结果。"""

from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
    InputError,
)
from rdp.jobs.datasets.types import EntrySnapshot, Finding, PanelGroup, PanelSeverity

# 诊断仅显示一个字段的短预览，单位字符；避免超大JSON值令每个有界样例仍占用大量内存。
VALUE_PREVIEW_CHARS = 256


def finding(path: str, rule: str, actual: str, *, notice: bool = False) -> Finding:
    """为导航读取问题提供稳定规则及有界、可公开的上下文，不回显文件全文。"""
    return Finding(
        PanelGroup.JSON,
        PanelSeverity.NOTICE if notice else PanelSeverity.ACTION_REQUIRED,
        Diagnostic(
            level=DiagnosticLevel.WARNING if notice else DiagnosticLevel.ERROR,
            category=DiagnosticCategory.INPUT,
            stage="读取导航层",
            source="平台",
            objects=(DiagnosticObject(key="entry_path", value=path),),
            rule=rule,
            actual=actual,
            expected="导航文件符合已登记的读取契约",
            consequence="保留入口展示；相关字段或检查结果不可用",
            next_step="核对该入口的文件或目录后重新扫描",
        ),
    )


def input_error(path: str, actual: str) -> InputError:
    """将路径或预算错误归入既有输入异常，避免另建异常体系。"""
    return InputError((finding(path, "NAV_INPUT", actual).diagnostic,))


def external_error(path: str, actual: str) -> ExternalError:
    """不可枚举整个导航是外部失败，诊断类别必须与异常基类一致。"""
    issue = finding(path, "NAV_UNREADABLE", actual).diagnostic
    diagnostic = Diagnostic.model_validate(
        issue.model_dump() | {"category": DiagnosticCategory.EXTERNAL}
    )
    return ExternalError((diagnostic,))


def difference(
    entry: EntrySnapshot,
    rule: str,
    detail: tuple[str, object, object],
    *,
    group: PanelGroup = PanelGroup.JSON,
    notice: bool = False,
) -> Finding:
    """保留入口、数据集和字段身份，正文不回显整份载荷。"""
    field, actual, expected = detail
    objects = (DiagnosticObject(key="entry_path", value=str(entry.location.path)),)
    if entry.dataset_id is not None:
        objects += (DiagnosticObject(key="dataset_id", value=entry.dataset_id),)
    objects += (DiagnosticObject(key="field", value=field),)
    return Finding(
        group,
        PanelSeverity.NOTICE if notice else PanelSeverity.ACTION_REQUIRED,
        Diagnostic(
            level=DiagnosticLevel.WARNING if notice else DiagnosticLevel.ERROR,
            category=DiagnosticCategory.INPUT,
            stage="检查导航一致性",
            source="平台",
            objects=objects,
            rule=rule,
            actual=_preview(actual),
            expected=_preview(expected),
            consequence="保留入口展示；有规范副本时以规范副本为准，不自动修改导航",
            next_step="核对指定入口和字段，修正后重新扫描",
        ),
    )


def _preview(value: object) -> str:
    """省略标记明确说明诊断预览被截短，完整文件仍由导航提供；纯字符串不再套外层 repr 单引号。"""
    rendered = value if isinstance(value, str) else repr(value)
    return (
        rendered if len(rendered) <= VALUE_PREVIEW_CHARS else rendered[:VALUE_PREVIEW_CHARS] + "…"
    )
