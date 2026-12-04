"""转换作业（领域层，M4-03）；只写平台暂存区，入库和导航写入由独立作业负责。"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rdp.jobs.conversion import _cleaning as _cleaning_child

__all__ = ["_cleaning_child"]


def __getattr__(name: str) -> object:
    """兼容旧回归测试按包属性读取 _cleaning_child，避免顶层提前加载执行依赖。"""
    if name == "_cleaning_child":
        from rdp.jobs.conversion import _cleaning

        return _cleaning
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
