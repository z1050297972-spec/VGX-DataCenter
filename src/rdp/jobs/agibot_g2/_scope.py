"""兼容重导出：G2 任务坐标查询已并入 rdp.jobs.agibot_g2._runtime。"""

from rdp.jobs.agibot_g2._runtime import (
    dataset_names,
    key,
    output_subset_dir,
    output_subset_dirs,
    rows,
    task,
)

__all__ = [
    "dataset_names",
    "key",
    "output_subset_dir",
    "output_subset_dirs",
    "rows",
    "task",
]
