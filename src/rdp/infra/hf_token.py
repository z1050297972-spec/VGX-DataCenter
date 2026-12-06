"""Hugging Face 访问凭据只读辅助（基础层）；不记录或回显密钥内容。"""

import os
import re
import stat
from contextlib import suppress
from pathlib import Path
from typing import NoReturn

from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
    InputError,
)

# 状态目录下存放 HF 令牌的固定文件名，权限必须为 0600。
CREDENTIAL_FILENAME = "hf_token"
# 令牌内容必须为非空 ASCII 可见字符，防止 HTTP 头注入。
_TOKEN_PATTERN = re.compile(r"[!-~]+")
# 凭据文件大小硬上限（4 KiB），防止误放巨型文件占用内存。
_MAX_CREDENTIAL_BYTES = 4096


def read_hf_token(state_root: Path) -> str | None:
    """从平台状态目录安全读取可选 Hugging Face 令牌。

    Args:
        state_root: 平台状态目录绝对路径。

    Returns:
        合法 ASCII 令牌文本；文件不存在返回 None，绝不把内容写入日志或异常。

    Raises:
        ExternalError: 文件不可读、非常规文件或权限不是 0600。
        InputError: 文件为空、非 ASCII 或含空白/控制字符。

    Side Effects:
        只读 `<state_root>/hf_token`，使用 O_NOFOLLOW|O_NONBLOCK 防止软链或 FIFO 阻塞。

    Time Semantics:
        每次调用现场读取，不缓存凭据。
    """
    try:
        descriptor = os.open(
            state_root / CREDENTIAL_FILENAME,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        )
    except FileNotFoundError:
        return None
    except OSError:
        _raise_credential_error(external=True)
    fd_owned = True
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            _raise_credential_error(external=True)
        stream = os.fdopen(descriptor, "rb")
        fd_owned = False
        with stream:
            raw = stream.read(_MAX_CREDENTIAL_BYTES + 1)
    except OSError:
        _raise_credential_error(external=True)
    finally:
        if fd_owned:
            with suppress(OSError):
                os.close(descriptor)
    if len(raw) > _MAX_CREDENTIAL_BYTES:
        _raise_credential_error(external=False)
    try:
        token = raw.decode("ascii").removesuffix("\n").removesuffix("\r")
    except UnicodeDecodeError:
        _raise_credential_error(external=False)
    if _TOKEN_PATTERN.fullmatch(token) is None:
        _raise_credential_error(external=False)
    return token


def _raise_credential_error(*, external: bool) -> NoReturn:
    """构造不含凭据正文的统一诊断错误。"""
    category = DiagnosticCategory.EXTERNAL if external else DiagnosticCategory.INPUT
    diagnostic = Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=category,
        stage="HF 凭据",
        source="平台",
        objects=(),
        rule="download.credential",
        actual="HF 凭据文件不可用或格式无效",
        expected="权限 0600 的普通文件且包含单行 ASCII 令牌",
        consequence="无法读取 Hugging Face 凭据",
        next_step="在平台账号页重新配置 HF 令牌或检查状态目录权限",
    )
    if external:
        raise ExternalError((diagnostic,))
    raise InputError((diagnostic,))
