"""仅由登记 agibot2026 解释器按脚本文件加载的适配入口，不依赖已安装的 rdp。

脚本自身仅用标准库；阶段 B 在函数内只读 import agibot2026 的 cli、cleaning、
extract、depth、rename 和 config。复用工具的算法，不复制三层规则、不 monkey-patch。
宿主负责强制 bwrap、-B 和 PYTHONDONTWRITEBYTECODE=1，不在 Web/worker 解释器加载工具。
"""

from pathlib import Path
from typing import Literal

type Operation = Literal["info", "extract", "depth", "rename", "verify", "clean"]


def run_operation(operation: Operation, request_file: Path) -> int:
    """在工具解释器中完成一个明确的受管操作。

    Args:
        operation: 白名单动作；rename 只对已核交集拟名，depth 只操作独立工作副本。
        request_file: worker 在私有暂存内写入的操作清单；不是任意 CLI 参数或 shell 命令。

    Returns:
        原工具退出码，只有零才可进入下一阶段；不吞掉错误或回退 pipeline。

    Raises:
        ValueError: 请求类型错误、缺少路径或尝试强制覆盖、合并、清除备份及直接发布。
        OSError: 工具输入、结果文件或子进程不可用。

    Side Effects:
        运行指定 agibot2026 模块。verify 写 --result 与各子集独占的 --export-contact-sheets；
        clean 必须用原始 --from-report，不传 exclude；所有可写文件限于暂存。

    Time Semantics:
        同步执行，不启动游离后台进程；超时、取消与回收由宿主作业控制。
    """
    raise NotImplementedError
