"""M5-09 离线 wheel 安装入口；标准库记录摘要、临时文件及原子替换，不访问网络。"""

import hashlib
import logging
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from rdp.infra import viz_relay
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
    InputError,
)
from rdp.infra.state import STATE_DIRECTORY_MODE

logger = logging.getLogger(__name__)


def install_viz_relay_wheel(package: Path, *, state_dir: Path) -> Path:
    """检查 wheel 文件名、记录实际 sha256 后原子存入平台状态目录。

    Args:
        package: 本地 whl 文件路径，名称必须等于约定文件名；不接受 URL。
        state_dir: 已解析的本地状态根绝对路径，不可指向数据盘。

    Returns:
        viz_relay/wheels 下的已存放文件路径；同内容文件已存在时不重复写入。

    Raises:
        InputError: 文件名与约定不符。
        ExternalError: 本地读取或写入失败。

    Side Effects:
        计算本地 wheel 的 sha256 并记录日志（不作硬编码准入阻断）；内容变化时创建父目录并
        原子替换；失败清理临时文件，可能留下空父目录。文件名不符不写任何文件；不初始化数据库。

    Time Semantics:
        同步本地文件操作，不联网、不重试。
    """
    destination = state_dir / "viz_relay" / "wheels" / viz_relay.WHEEL_FILENAME
    try:
        if package.name != viz_relay.WHEEL_FILENAME:
            raise InputError((_diagnostic("filename", "wheel 文件名不匹配"),))
        with package.open("rb") as source:
            # ADR 0012：去掉硬编码 sha256 准入锁，仅计算实际摘要用于留痕与幂等比对。
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            logger.info(
                "安装预览 wheel",
                extra={"fields": {"filename": package.name, "sha256": digest}},
            )
            if destination.is_file():
                with destination.open("rb") as existing:
                    if hashlib.file_digest(existing, "sha256").hexdigest() == digest:
                        return destination
            source.seek(0)
            destination.parent.mkdir(parents=True, exist_ok=True, mode=STATE_DIRECTORY_MODE)
            with TemporaryDirectory(prefix=".install-", dir=destination.parent) as temporary:
                staged = Path(temporary) / package.name
                with staged.open("wb") as output:
                    shutil.copyfileobj(source, output)
                staged.replace(destination)
        return destination
    except OSError as error:
        raise ExternalError((_diagnostic("io", "本地 wheel 读取或发布失败"),)) from error


def _diagnostic(rule: str, actual: str) -> Diagnostic:
    """仅报告目标文件名和分类，不回显本地文件内容。"""
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=DiagnosticCategory.EXTERNAL if rule == "io" else DiagnosticCategory.INPUT,
        stage="安装预览 wheel",
        source="平台",
        objects=(DiagnosticObject(key="version", value=viz_relay.SDK_VERSION),),
        rule=f"viz_relay.{rule}",
        actual=actual,
        expected="匹配约定文件名的机器人离线 wheel",
        consequence="没有发布新的 wheel",
        next_step=f"rdp install-viz-relay-wheel /本地路径/{viz_relay.WHEEL_FILENAME}",
    )
