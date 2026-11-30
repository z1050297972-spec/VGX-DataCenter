"""作业展示的诊断与日志透传边界（已移除成员脱敏，全员可见完整路径、命令和 stderr）。"""

from rdp.infra.diagnostics import Diagnostic, DiagnosticGroup
from rdp.jobs.logs import LogTail


def member_diagnostic(value: Diagnostic) -> Diagnostic:
    """内部平台不对成员隐藏诊断路径、命令或错误链，原样返回。

    Args:
        value: 原始五段诊断对象。

    Returns:
        原样返回 value，不做正则脱敏。

    Raises:
        无。

    Side Effects:
        无。

    Time Semantics:
        同步返回，无等待。
    """
    return value


def member_diagnostic_group(value: DiagnosticGroup) -> DiagnosticGroup:
    """内部平台不对成员隐藏诊断组细节，原样返回。

    Args:
        value: 原始诊断分组对象。

    Returns:
        原样返回 value，不做脱敏。

    Raises:
        无。

    Side Effects:
        无。

    Time Semantics:
        同步返回，无等待。
    """
    return value


def member_log_tail(tail: LogTail) -> LogTail:
    """内部平台不对成员隐藏作业日志 stderr 或命令参数，原样返回。

    Args:
        tail: 原始日志尾部快照。

    Returns:
        原样返回 tail，不做行级脱敏。

    Raises:
        无。

    Side Effects:
        无。

    Time Semantics:
        同步返回，无等待。
    """
    return tail
