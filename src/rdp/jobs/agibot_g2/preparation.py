"""worker 准备边界；复用登记根检查、sandbox_argv 和工具进程管理，不在宿主运行清洗。"""

from dataclasses import dataclass
from pathlib import Path

from rdp.infra.diagnostics import Diagnostic
from rdp.jobs.agibot_g2.adapter import Operation
from rdp.jobs.agibot_g2.evidence import InputGroup, RegisteredSource, ToolIdentity, Workspace
from rdp.jobs.processes import ToolCommand


@dataclass(frozen=True)
class Discovery:
    """保留局部失败的清单；错误不能导致遗漏整个有问题的输入。

    Attributes:
        inputs: 可直接检查或完整解压的输入，按登记源、相对路径稳定排序。
        blocked: 含源/任务/分卷对象的诊断；无法归属时阻断该登记范围，不假装成功。
    """

    inputs: tuple[InputGroup, ...]
    blocked: tuple[Diagnostic, ...]


def discover_inputs(sources: tuple[RegisteredSource, ...], workspace: Workspace) -> Discovery:
    """仅在已登记范围发现 G2 输入，保留任务、子集与归档补包关系。

    Args:
        sources: 当前数据集全部已登记的只读根或单文件，不可隐式扩到父目录。
        workspace: 当前作业的只读边界和显式深度策略。

    Returns:
        普通 .tar.gz、完整 .tar.gz.000/.001… 及含 meta/info.json 或 data/meta/info.json
        的 v2.1 子集；孤卷、断号、截断、任一 .aria2 或越界成员均给出阻断诊断。

    Raises:
        InputError: 登记源为空、重叠归属无法判定或无法保证无 atime 副作用。
        ExternalError: 登记根不可用或输入超出有界扫描的预算。

    Side Effects:
        无（在只读边界内枚举和校验完整 gzip/tar 流及成员；不以 tar 尾进程退出码判断完整）。

    Time Semantics:
        准备前获取集合、大小和原始 mtime_ns，解压及冻结时再次比对。
    """
    raise NotImplementedError


def prepare_input(group: InputGroup, workspace: Workspace, tool: ToolIdentity) -> tuple[Path, ...]:
    """解析一组输入对应的子集，拒绝未验证的完成标记或部分解压。

    Args:
        group: 登记范围内通过完整性、成员路径及链接检查的输入单元。
        workspace: 已核对登记、空间及权限的当前私有暂存。
        tool: 已验证的 G2 程序、配置和规则。

    Returns:
        已解压输入直接只读定位；归档只在暂存内生成，保留原任务下各子集的相对层级。

    Raises:
        ConflictError: 标记不属于当前预览、源、分卷集合、策略、工具或准备产物文件快照。
        ExternalError: 解压、独立工作副本或深度处理未成功，不返回部分子集。

    Side Effects:
        只向 extract 提供已选输入的受限视图，避免 rsync 扩大范围。keep 包含深度补包；
        remove 仅在私有独立副本调用 depth，元数据不可与源硬链接，不 purge、不覆盖。
        完成标记在全量验证后原子写；裸 .extract-ok 不代表成功，中断证据隔离留存。

    Time Semantics:
        解压前核验每卷，结束后重验源及产物；续跑只跳过身份完全一致的已完成单元。
    """
    raise NotImplementedError


def plan_names(
    task_dirs: tuple[Path, ...], workspace: Workspace, tool: ToolIdentity
) -> tuple[tuple[Path, str | Diagnostic], ...]:
    """为整批源任务分别拟名，不将输出名当作任务身份。

    Args:
        task_dirs: 已发现的全部真实任务目录，各自含原子集，不能为空目录的替身。
        workspace: 当前作业登记及暂存边界。
        tool: 只读 rename 模块所属的已核验工具。

    Returns:
        每个原任务及拟相对输出名或阻断诊断。先对所有 meta/tasks.jsonl 原字符串求精确
        非空交集，再向 rename 提供交集候选，绝不走 union_tasks；同名加 task_<ID> 后缀。

    Raises:
        InputError: 任务不属于登记范围；缺子集词表、交集为空、无安全拟名、仍撞名按任务返回阻断。

    Side Effects:
        无（只读词表并复用命名规则；不执行原地 rename 或 merge）。

    Time Semantics:
        在同批所有子集准备完毕后、冻结和任何任务输出创建前消歧。
    """
    raise NotImplementedError


def adapter_command(
    operation: Operation, request_file: Path, workspace: Workspace, tool: ToolIdentity
) -> ToolCommand:
    """构建真实 worker 可交给现有外部进程管理器的单次受管命令。

    Args:
        operation: 受管动作，只接受 info/extract/depth/rename/verify/clean。
        request_file: 私有作业清单的绝对路径，不从 HTTP 接受 argv。
        workspace: 本次唯一可写持久根，与所有只读输入无交叠。
        tool: 核验过的登记解释器、启动器和 agibot2026 源码根。

    Returns:
        有限正秒数超时的 ToolCommand；sandbox_argv 强制 bwrap、只读工具和源、私有 tmp，
        设置 PYTHONDONTWRITEBYTECODE=1，用工具 Python -B 加载平台脚本，只从登记树导入工具。

    Raises:
        InputError: 工具环境/路径不可验证、可写挂载越界或不能保证只读且不更新 atime。

    Side Effects:
        无（只校验并构造命令，不启动进程，不继承不受信 PYTHONPATH）。

    Time Semantics:
        每次启动前核验；沙箱不可用立即失败，无宿主降级路径。
    """
    raise NotImplementedError
