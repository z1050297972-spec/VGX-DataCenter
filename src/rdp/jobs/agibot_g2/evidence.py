"""worker 私有的冻结材料；服务端以原始 verify 字节而非网页投影驱动 clean。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from rdp.jobs.agibot_g2.report import Depth, Digest, FrozenReport, InputKind


@dataclass(frozen=True)
class FileStamp:
    """一次有界遍历中的普通文件，比较完整集合而非目录时间。

    Attributes:
        relative: 相对本快照根的唯一文件名，不接受链接和越界。
        size_bytes: 非负字节数。
        mtime_ns: 文件系统原始整数纳秒时间戳，不转换浮点秒。
    """

    relative: str
    size_bytes: int
    mtime_ns: int


@dataclass(frozen=True)
class RegisteredSource:
    """由 worker 解析的登记源，外部请求不可指定目录。

    Attributes:
        source_id: 所属数据集内唯一的登记源编号。
        storage_root: 登记存储根身份。
        registered_path: 登记的源位置；即使解析目标相同也须核对登记。
        logical_path: 登记入口内的相对坐标；旧登记缺失时按存储根定位。
        resolved_path: 解析后的真实只读文件或目录，须位于获准根内。
    """

    source_id: str
    storage_root: str
    registered_path: Path
    resolved_path: Path
    # 可选扩展为空时沿用已有 G2 信封的序列化，历史签名仍可从原字段复现。
    logical_path: Annotated[Path | None, Field(exclude_if=lambda v: v is None)] = None


@dataclass(frozen=True)
class InputGroup:
    """一次准备的独立输入单元，不把普通归档或分卷拼成旧式任务合并报告。

    Attributes:
        source: 目录源或同组首个登记文件。
        extra_sources: 共用同一准备单元的其余独立登记文件，按成员路径排序。
        kind: 普通归档、有序分卷或原子集目录。
        relative: 归档逻辑名或任务/子集的原相对位置。
        files: 完整成员及快照；分卷从 000 连续排序，子集含标注和数据。
    """

    source: RegisteredSource
    kind: InputKind
    relative: str
    files: tuple[FileStamp, ...]
    extra_sources: Annotated[tuple[RegisteredSource, ...], Field(exclude_if=lambda v: not v)] = ()


@dataclass(frozen=True)
class ToolIdentity:
    """复现本次执行的只读登记程序及规则身份。

    Attributes:
        version: 与登记匹配的工具实际版本，不以版本串代替源码指纹。
        launcher: 实际登记启动器的绝对路径。
        launcher_sha256: 启动器字节摘要。
        interpreter: 从获准运行环境解析的绝对 Python 路径，非平台 Python。
        library_root: 只读模块库的真实绝对路径。
        tree_sha256: 按相对路径和文件字节散列的登记源码树摘要。
        config: 该任务实际使用的登记配置全文（原字节）。
        config_sha256: 原配置摘要。
        rules: 实际清洗规则原字节，不以文件名或工具默认值代替。
        rules_sha256: 原规则摘要。
    """

    version: str
    launcher: Path
    launcher_sha256: Digest
    interpreter: Path
    library_root: Path
    tree_sha256: Digest
    config: bytes
    config_sha256: Digest
    rules: bytes
    rules_sha256: Digest


@dataclass(frozen=True)
class PreparedSubset:
    """源到 verify/clean 输入的唯一映射；路径相同不是报告可复用的充分条件。

    Attributes:
        task_key: 原任务身份。
        relative_dir: 原子集相对位置。
        inputs: 直接源、归档、全部分卷及适用补包的冻结映射。
        root: 两次工具调用所见的同一规范子集根（含 meta）。
        files: 实际工具输入完整文件集合、大小、mtime_ns，包括解压或去深度后的文件。
        marker_sha256: 受管完成标记摘要；仅直接只读的未准备子集可为空。
        revision: 编辑作业正整数编号；原生 verify 使用 None，在原位置只读保存。
        verify_sha256: 此子集 schema_version=2 原始 verify --result 字节摘要，不能用展示 JSON 代替。
    """

    task_key: str
    relative_dir: str
    inputs: tuple[InputGroup, ...]
    root: Path
    files: tuple[FileStamp, ...]
    marker_sha256: Digest | None
    verify_sha256: Digest
    revision: Annotated[int | None, Field(exclude_if=lambda v: v is None)] = None


@dataclass(frozen=True)
class FrozenEvidence:
    """仅服务端可装载的 G2 新报告信封，不兼容旧归档协议。

    Attributes:
        schema: 内部协议标签，旧报告不得推测升级。
        report: 全部报告、明确策略、版本、拟名及不可编辑的保留原帧序列。
        inventory: 全部登记源输入集合；即使某源为空也记录其身份。
        tools: 按任务键绑定的登记程序、配置和规则身份。
        subsets: 审计用源映射及准备身份，原始报告字节按摘要在作业暂存留存。
        sheets: 报告内的不透明编号和 PNG 内容摘要；不接受客户端给的文件名。
    """

    schema: Literal["agibot2026.verify/v1"]
    report: FrozenReport
    inventory: tuple[tuple[RegisteredSource, tuple[FileStamp, ...]], ...]
    tools: tuple[tuple[str, ToolIdentity], ...]
    subsets: tuple[PreparedSubset, ...]
    sheets: tuple[tuple[str, Digest], ...]


@dataclass(frozen=True)
class Workspace:
    """由 worker 依据登记和可用空间建立，不是 HTTP 请求模型。

    Attributes:
        preview_id: 拥有准备材料的正整数作业号。
        private_root: 本作业唯一可写暂存根，不含任何源或已入库物。
        readonly_roots: 全部需保护的登记根与源位置。
        depth: 同时约束补包提取、工作副本和产物验证的策略。
    """

    preview_id: int
    private_root: Path
    readonly_roots: tuple[Path, ...]
    depth: Depth
