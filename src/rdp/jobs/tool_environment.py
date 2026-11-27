"""外部工具的环境参数（领域层）；保留正常 .pyc 与共享 HF 缓存，不再强制离线与临时空缓存。"""

from pathlib import Path


def offline_tool_argv(scratch: Path, argv: tuple[str, ...]) -> tuple[str, ...]:
    """透传工具参数，不再注入 PYTHONDONTWRITEBYTECODE=1 或临时销毁的 HF_HOME。

    Args:
        scratch: 本次执行的私有可写目录（保留参数兼容既有调用方）。
        argv: 非空的程序及参数元组，首项为程序路径。

    Returns:
        原样返回 argv，允许工具复用 .pyc 字节码与宿主共享缓存。

    Raises:
        无。

    Side Effects:
        无。

    Time Semantics:
        纯参数透传，不读取时钟。
    """
    del scratch
    return argv
