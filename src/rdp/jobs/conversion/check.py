"""LeRobot 入库检查的 worker 边界与有界检查入口（领域层，M4-04、ADR 0008）。

文件解析使用已有 pyarrow 和系统 ffprobe，子进程用标准库限时并回收进程组。
本模块只读产物，不写报告、不改名、不写导航；调用作业负责发布同一份结果。
"""

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from rdp.infra.diagnostics import Diagnostic, DiagnosticCategory, DiagnosticLevel
from rdp.jobs.conversion import _check_data as data
from rdp.jobs.conversion._check_video import videos
from rdp.jobs.conversion._process import CHECK_TIMEOUT_S as CHECK_TIMEOUT_S
from rdp.jobs.conversion._process import run_bounded as run_bounded
from rdp.jobs.conversion.check_models import CheckLayer, CheckReport
from rdp.jobs.navwrite.errors import nav_external_error

_NAMES = ("结构", "计数", "视频", "内容")


def diagnostic(
    layer: Literal["结构", "计数", "视频", "内容"], actual: str, *, warning: bool = False
) -> Diagnostic:
    """只生成统一诊断，细节与层名一同进入报告和作业结果。"""
    return Diagnostic(
        level=DiagnosticLevel.WARNING if warning else DiagnosticLevel.ERROR,
        category=DiagnosticCategory.INPUT,
        stage=layer,
        source="平台",
        objects=(),
        rule="conversion.check."
        + dict(zip(_NAMES, ("structure", "counts", "video", "content"), strict=True))[layer],
        actual=actual,
        expected="产物结构、计数、视频与内容符合声明的LeRobot版本",
        consequence="等待人工确认" if warning else "产物保留在暂存区，禁止入库",
        next_step="核对检查报告后确认入库" if warning else "修正转换输入或工具后重新转换",
    )


def check(
    root: Path,
    expected: str,
    scratch: Path,
    *,
    source_root: Path | None = None,
) -> CheckReport:
    """前置层失败后明确停止，避免用不可信元信息继续解释数据。"""
    layers: list[CheckLayer] = []
    layer = "结构"
    try:
        info, warnings = data.structure(root, expected)
        layers.append(
            CheckLayer(
                name="结构",
                result="有警告" if warnings else "通过",
                diagnostics=tuple(diagnostic(layer, w, warning=True) for w in warnings),
            )
        )
        layer = "计数"
        data.counts(root, info)
        layers.append(CheckLayer(name="计数", result="通过"))
        layer = "视频"
        warnings = videos(root, info, scratch, source_root=source_root)
        layers.append(
            CheckLayer(
                name="视频",
                result="有警告" if warnings else "通过",
                diagnostics=tuple(diagnostic(layer, w, warning=True) for w in warnings),
            )
        )
        layer = "内容"
        data.content(root, info)
        layers.append(CheckLayer(name="内容", result="通过"))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        subprocess.SubprocessError,
    ) as error:
        layers.append(
            CheckLayer(name=layer, result="不通过", diagnostics=(diagnostic(layer, str(error)),))
        )
    for name in _NAMES[len(layers) :]:
        layers.append(CheckLayer(name=name, result="未检查"))
    warnings = sum(len(layer.diagnostics) for layer in layers if layer.result == "有警告")
    failed = any(layer.result == "不通过" for layer in layers)
    return CheckReport(
        result="不通过" if failed else "有警告" if warnings else "通过",
        warning_count=warnings,
        layers=tuple(layers),
    )


def check_output(
    output: Path,
    expected_version: str,
    *,
    source_root: Path | None = None,
) -> CheckReport:
    """只读检查 LeRobot 结构、计数、视频与抽样内容，返回同一份四层结论。"""
    try:
        with TemporaryDirectory(prefix="rdp-ingest-check-") as scratch:
            command = [
                sys.executable,
                "-m",
                "rdp.jobs.conversion.check",
                str(output),
                expected_version,
                scratch,
            ]
            if source_root is not None:
                command.append(str(source_root))
            stdout, stderr, returncode = run_bounded(tuple(command))
    except (OSError, subprocess.TimeoutExpired) as error:
        problem = nav_external_error(
            "CONVERSION_CHECK", "入库检查进程无法运行、检查超时或进程组回收超时"
        )
        raise problem from error
    if returncode != 0:
        problem = nav_external_error("CONVERSION_CHECK", stderr.decode(errors="replace")[-4096:])
        raise problem
    return CheckReport.model_validate_json(stdout)


if __name__ == "__main__":
    source = Path(sys.argv[4]) if len(sys.argv) > 4 else None
    sys.stdout.write(
        check(
            Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), source_root=source
        ).model_dump_json()
    )
