"""管理服务端冻结身份：先封存实际报告与计划，再确认，执行前独立重验。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from rdp.jobs.agibot_workflow.report import (
    DepthPolicy,
    RegisteredSource,
    SourceScope,
    WorkflowReport,
)
from rdp.jobs.conversion.job import ConversionDependencies


@dataclass(frozen=True)
class FileIdentity:
    """两次清点都从登记根重新枚举，不用旧清单驱动遍历。

    Attributes:
        path: 根内规范相对文件名，拒绝逃逸、链接和重复成员。
        size_bytes: 实际普通文件字节数，非负。
        mtime_ns: 文件系统原始整型纳秒修改时刻。
        sha256: 实际内容摘要，防止等长且恢复时间的替换。
    """

    path: str
    size_bytes: int
    mtime_ns: int
    sha256: str


@dataclass(frozen=True)
class ManifestRef:
    """大文件集合逐条流式写入和比对，不把整库的数百万项装进内存或响应。

    Attributes:
        path: 作业私有清单路径，读取时验证归属、普通文件和摘要。
        sha256: 按源标识、根内路径排序的规范清单内容摘要。
        count: 清单记录数，包括零；不单独作为身份。
    """

    path: Path
    sha256: str
    count: int


@dataclass(frozen=True)
class PreparationMarker:
    """仅完整落盘并校验后生成；工具自身按归档名跳过的 manifest 不足为凭。

    Attributes:
        owner_job_id: 准备暂存的预览作业编号。
        task_id: 原任务编号。
        source: 归档所属的单一登记来源。
        archive: 已完成观测或本体归档身份。
        depth: 解压时实际选择，不能把仅 RGB 的暂存用于 keep。
        recipe_sha256: 工具、型号配置与规则共同决定的准备身份。
        members: 已准备的成员清单及内容身份，路径相对独立作业暂存。
    """

    owner_job_id: int
    task_id: str
    source: RegisteredSource
    archive: FileIdentity
    depth: DepthPolicy
    recipe_sha256: str
    members: ManifestRef


@dataclass(frozen=True)
class InputSnapshot:
    """按规范相对路径排序的完整清点；完成标记不是实际文件核验的替代品。

    Attributes:
        files: 完整清单，逐行含登记源标识和 FileIdentity，覆盖 task_info、观测、H5、归档。
        markers: 经逐项验证的暂存完成标记；直接只读输入无需标记。
    """

    files: ManifestRef
    markers: tuple[PreparationMarker, ...]


@dataclass(frozen=True)
class ReportRef:
    """只引用服务端的整份封存件，不携带可执行的客户端载荷。

    Attributes:
        preview_job_id: 成功且未失效的预览作业正编号。
        report_sha256: 整份规范报告的 SHA-256，间接绑定清单与每个原生计划。
    """

    preview_job_id: int
    report_sha256: str


def freeze_report(
    deps: ConversionDependencies, report: WorkflowReport, snapshot: InputSnapshot
) -> ReportRef:
    """在预览 worker 中封存完整报告及其来源清单，完成前不可见为可确认。

    Args:
        deps: worker 受管引擎、工具及存储根登记，用于定位暂存与保存报告。
        report: 含全部任务和执行投影的服务端报告，允许全阻断以便展示原因。
        snapshot: 规划前后独立采集且一致的实际文件与暂存清单。

    Returns:
        规范序列化的报告引用；任务原生计划及准备凭据均由摘要传递绑定。

    Raises:
        ConflictError: 源在规划中变化、快照摘要不符、计划与投影不一致或封存件缺失。

    Side Effects:
        仅在当前作业托管空间提交不可变封存件，不写登记源。

    Time Semantics:
        所有任务规划完成并重验后才发布引用，不用生成时刻代替内容身份。
    """
    raise NotImplementedError


def revalidate_report(
    deps: ConversionDependencies,
    ref: ReportRef,
    source: SourceScope,
    gate: Literal["confirm", "execute"],
) -> WorkflowReport:
    """在 worker 的两个关口分别读取服务端原件并独立核验，不信客户端或旧验证结果。

    Args:
        deps: 当前 worker 的登记、存储访问器及数据库，不从确认载荷提供。
        ref: 用户看到的报告引用；执行时来自已持久化的整份确认。
        source: 根据当前登记重新解析的授权源，不接受客户端路径。
        gate: confirm 核验并记录整份确认；execute 还要求该确认存在。

    Returns:
        服务端完整报告，仅其中列出的全部可执行任务进入执行队列。

    Raises:
        ConflictError: 报告失效、未就绪、零可执行任务、无对应确认或任一绑定不同；
            包括完整文件集合、准备标记及成员、深度、拟名、工具、配置、规则和原生计划变化。

    Side Effects:
        只读重采当前身份并校验报告字节；确认关口原子记录引用，不改报告、不重算裁剪。

    Time Semantics:
        确认时与开始执行前分别重验，排队时间不能延长有效性；冲突必须重新预览。
    """
    raise NotImplementedError
