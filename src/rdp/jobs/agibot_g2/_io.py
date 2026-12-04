"""兼容重导出：G2 证据读取辅助已并入 rdp.jobs.agibot_g2._runtime。"""

from rdp.jobs.agibot_g2._runtime import (
    STORAGE_READ_RULE,
    diagnostic,
    directory,
    metadata,
    obj,
    reader,
    storage_diagnostic,
    warm_directory_tree,
)

__all__ = [
    "STORAGE_READ_RULE",
    "diagnostic",
    "directory",
    "metadata",
    "obj",
    "reader",
    "storage_diagnostic",
    "warm_directory_tree",
]
