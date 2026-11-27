"""GPU 存在性核对（领域层，09）；复用标准库 subprocess.run 简化探活，不自写非阻塞选择器循环。"""

import logging
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from rdp.infra.config import MAX_GPU_INDEX
from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
)
from rdp.jobs import policy
from rdp.jobs.logs import JobLog

logger = logging.getLogger(__name__)


def verify_gpu(gpu_index: int, nvidia_smi: Path, *, log: JobLog | None) -> None:
    """在有界时间内确认指定物理卡号可被 nvidia-smi 查询。

    Args:
        gpu_index: 严格整数 0 至 MAX_GPU_INDEX，PCI_BUS_ID 顺序的物理编号。
        nvidia_smi: 入口注入的绝对可执行路径；测试只提供临时假脚本。
        log: 作业执行时可传 JobLog，启动核对传 None。

    Returns:
        无；工具零退出且输出包含此卡号时成功。

    Raises:
        ExternalError: 启动失败、超时、非零退出、缺卡或输出损坏。
        DefectError: 卡号、路径或调用依赖不合法。

    Side Effects:
        调用 subprocess.run 执行 nvidia-smi --query-gpu=index --format=csv,noheader,nounits。

    Time Semantics:
        超时 GPU_PROBE_TIMEOUT_S=5 秒。
    """
    if (
        type(gpu_index) is not int
        or not 0 <= gpu_index <= MAX_GPU_INDEX
        or not isinstance(cast(object, nvidia_smi), Path)
        or not nvidia_smi.is_absolute()
        or (log is not None and not isinstance(cast(object, log), JobLog))
    ):
        raise DefectError()
    argv = (str(nvidia_smi), "--query-gpu=index", "--format=csv,noheader,nounits")
    try:
        completed = subprocess.run(  # noqa: S603  # 理由：注入绝对可执行路径与固定只读查询参数，禁止 shell。
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=policy.GPU_PROBE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        problem = _failure(gpu_index, argv, None, "", "nvidia-smi核对超时")
        raise problem from error
    except (OSError, subprocess.SubprocessError) as error:
        problem = _failure(gpu_index, argv, None, "", "核对进程启动或读取失败")
        raise problem from error
    _record_output(log, completed.stdout, completed.stderr)
    if completed.returncode != 0:
        problem = _failure(
            gpu_index, argv, completed.returncode, completed.stderr, "nvidia-smi非零退出"
        )
        raise problem
    _check_indices(gpu_index, argv, completed.stdout, completed.stderr)


def _record_output(log: JobLog | None, stdout: str, stderr: str) -> None:
    """将探活输出记录到作业日志或运行日志。"""
    now = datetime.now(UTC)
    for prefix, text in (("stdout nvidia-smi│", stdout), ("stderr nvidia-smi│", stderr)):
        for line in text.splitlines():
            if log is not None:
                log.write_line(prefix + line, now=now)
            else:
                logger.info("%s%s", prefix, line)


def _check_indices(gpu_index: int, argv: tuple[str, ...], stdout: str, stderr: str) -> None:
    """解析 nvidia-smi 输出的整数卡号列表并确认目标卡在列。"""
    indices: set[int] = set()
    for raw in stdout.splitlines():
        token = raw.strip()
        if not token:
            continue
        if not token.isascii() or not token.isdecimal():
            raise _failure(gpu_index, argv, 0, stderr, "nvidia-smi输出格式损坏")
        indices.add(int(token))
    if gpu_index not in indices:
        raise _failure(gpu_index, argv, 0, stderr, "nvidia-smi看不到指定卡")


def _failure(
    gpu_index: int, argv: tuple[str, ...], code: int | None, stderr: str, actual: str
) -> ExternalError:
    """构造五段 GPU 探活诊断。"""
    tail = stderr.strip() or "（无stderr输出）"
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="核对GPU",
                source="平台",
                objects=(
                    DiagnosticObject(key="gpu_index", value=str(gpu_index)),
                    DiagnosticObject(key="command", value=repr(argv)),
                    DiagnosticObject(key="returncode", value=str(code)),
                    DiagnosticObject(key="stderr_tail", value=tail[:1024]),
                ),
                rule="GPU必须在nvidia-smi可见",
                actual=actual,
                expected=f"nvidia-smi返回卡号{gpu_index}",
                consequence="GPU探测告警",
                next_step="检查显卡驱动、设备映射和nvidia-smi输出",
            ),
        )
    )
