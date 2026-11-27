"""工具接口的 HTTP 请求与响应模型（入口层，ADR 0013）。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from rdp.api.account_schemas import AccountId
from rdp.infra.ids import JOB_TYPE_KEY_PATTERN
from rdp.jobs.dataset_browser.schemas import DatasetId
from rdp.jobs.navwrite.create_models import EntryName
from rdp.jobs.tool_runner.manifest import ParamKind, ParamValue
from rdp.jobs.tool_runner.parameters import ToolIngestItem
from rdp.jobs.tool_runner.state import ToolRunState

_FROZEN = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
_PATH_PATTERN = r"^/[^\x00]*$"


class _ToolApiModel(BaseModel):
    """工具 HTTP 模型基类，禁止未知字段并隐藏异常输入值。"""

    model_config = _FROZEN


class ToolParamResponse(_ToolApiModel):
    """前端动态表单使用的单条工具参数定义。

    Attributes:
        key: 参数稳定键。
        label: 中文展示名。
        kind: 参数控件类型。
        default: 默认值，可为 None。
        options: select 候选列表。
        flag: CLI 标志名（说明用途）。
        required: 是否必填。
        help: 参数帮助说明。
    """

    key: str
    label: str
    kind: ParamKind
    default: ParamValue | None = None
    options: tuple[str, ...] = ()
    flag: str | None = None
    required: bool = False
    help: str | None = None


class ToolSummaryResponse(_ToolApiModel):
    """动态扫描得到的一条工具清单摘要。

    Attributes:
        tool_id: 稳定工具标识。
        name: 展示名。
        version: 说明性版本（只记录不阻断）。
        description: 简短说明。
        status: ready / missing_executable / invalid。
        error: 非 ready 时的中文原因。
        manifest_path: 清单文件路径。
        executable_path: 可执行文件路径（无效清单为 None）。
        requires_gpu: 是否需要分配 GPU。
        allow_network: 是否允许联网。
        timeout_s: 超时秒数。
        formats: 适用输入格式提示。
        robot_models: 适用机器人型号提示。
        output_format: 产物登记格式。
        output_layout: single 或 multi_subdir。
        has_preflight: 是否声明了只读预检命令。
        params: 参数表单定义元组。
    """

    tool_id: str
    name: str
    version: str
    description: str
    status: Literal["ready", "missing_executable", "invalid"]
    error: str | None = None
    manifest_path: str
    executable_path: str | None = None
    requires_gpu: bool = False
    allow_network: bool = False
    timeout_s: int = 86_400
    formats: tuple[str, ...] = ()
    robot_models: tuple[str, ...] = ()
    output_format: str = "lerobot"
    output_layout: Literal["single", "multi_subdir"] = "single"
    has_preflight: bool = False
    params: tuple[ToolParamResponse, ...] = ()


class ToolListResponse(_ToolApiModel):
    """工具库动态扫描响应。

    Attributes:
        tools_dir: 扫描的导航层工具库目录绝对路径。
        items: 按 tool_id 升序排列的工具摘要元组。
    """

    tools_dir: str
    items: tuple[ToolSummaryResponse, ...]


class SubmitToolPreflightPayload(_ToolApiModel):
    """提交只读工具预检作业的请求体。

    Attributes:
        dataset_id: 可选输入数据集编号，与 input_path 二选一。
        link_name: 可选数据集内链接名。
        input_path: 可选存储根内绝对路径，与 dataset_id 二选一。
        params: 工具参数键值映射。
    """

    dataset_id: DatasetId | None = None
    link_name: EntryName | None = None
    input_path: str | None = Field(
        default=None, min_length=1, max_length=2048, pattern=_PATH_PATTERN
    )
    params: dict[str, ParamValue] = Field(default_factory=dict)


class SubmitToolRunPayload(_ToolApiModel):
    """提交工具运行作业的请求体。

    Attributes:
        dataset_id: 可选输入数据集编号，与 input_path 二选一。
        link_name: 可选数据集内链接名。
        input_path: 可选存储根内绝对路径，与 dataset_id 二选一。
        params: 工具参数键值映射。
        output_root: 已登记可写存储根名称。
        target_dir: 正式入库相对目录，默认 `转换`。
        dataset_name: 单数据集工具可选指定数据集名。
        auto_ingest: 退出码为 0 时是否自动提交入库作业，默认 True。
    """

    dataset_id: DatasetId | None = None
    link_name: EntryName | None = None
    input_path: str | None = Field(
        default=None, min_length=1, max_length=2048, pattern=_PATH_PATTERN
    )
    params: dict[str, ParamValue] = Field(default_factory=dict)
    output_root: str = Field(pattern=f"^{JOB_TYPE_KEY_PATTERN}$")
    target_dir: str = Field(default="转换", min_length=1, max_length=512)
    dataset_name: EntryName | None = None
    auto_ingest: bool = True


class SubmitToolIngestPayload(_ToolApiModel):
    """手动触发工具暂存产物入库的请求体。

    Attributes:
        items: 指定要入库（并可改名）的条目元组；留空表示全部未入库条目。
        target_dir: 可选覆盖正式入库相对目录。
    """

    items: tuple[ToolIngestItem, ...] = ()
    target_dir: str | None = Field(default=None, min_length=1, max_length=512)


class ToolRunDetailResponse(_ToolApiModel):
    """工具运行作业的轻量产物与控制状态响应。

    Attributes:
        job_id: 作业编号文本。
        state: 轻量元数据快照；作业尚未开始执行时为 None。
    """

    job_id: AccountId
    state: ToolRunState | None = None
