"""M5-09 离线 wheel 安装入口；标准库校验、临时文件及原子替换，不访问网络。"""

import shutil
import zipfile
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


def install_viz_relay_wheel(package: Path, *, state_dir: Path) -> Path:
    """校验本地 .whl 压缩包后原子存入平台状态目录，不锁死单一版本或 SHA-256。

    Args:
        package: 本地 .whl 文件路径，不接受 URL。
        state_dir: 已解析的本地状态根绝对路径，不可指向数据盘。

    Returns:
        viz_relay/wheels 下的已安装 wheel 文件路径。

    Raises:
        InputError: 不是合法 .whl 压缩包。
        ExternalError: 本地读取或写入失败。

    Side Effects:
        校验通过后创建父目录并原子复制到 viz_relay/wheels/<文件名>；不初始化数据库。

    Time Semantics:
        同步本地文件操作，不联网、不重试。
    """
    destination = state_dir / "viz_relay" / "wheels" / package.name
    try:
        if package.suffix != ".whl" or not package.is_file():
            raise InputError((_diagnostic("filename", "需要本地 .whl 文件"),))
        if not zipfile.is_zipfile(package):
            raise InputError((_diagnostic("archive", "文件不是合法的 wheel 压缩包"),))
        with package.open("rb") as source:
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
    """仅报告锁定身份和分类，不回显本地文件内容。"""
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=DiagnosticCategory.EXTERNAL if rule == "io" else DiagnosticCategory.INPUT,
        stage="安装预览 wheel",
        source="平台",
        objects=(DiagnosticObject(key="version", value=viz_relay.SDK_VERSION),),
        rule=f"viz_relay.{rule}",
        actual=actual,
        expected="固定文件名且 sha256 匹配的机器人 wheel",
        consequence="没有发布新的 wheel",
        next_step=f"rdp install-viz-relay-wheel /本地路径/{viz_relay.WHEEL_FILENAME}",
    )
