"""工具接口的 HTTP 请求与响应模型（入口层，ADR 0013）。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from rdp.api.account_schemas import AccountId
from rdp.infra.ids import JOB_TYPE_KEY_PATTERN
from rdp.jobs.dataset_browser.schemas import DatasetId
from rdp.jobs.navwrite.create_models import EntryName
from rdp.jobs.tool_runner.manifest import (
    PARAM_KEY_PATTERN,
    IngestMode,
    ParamKind,
    ParamValue,
    ToolCategory,
)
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
        flag: CLI 正向标志名。
        false_flag: bool 参数取 False 时的反向 CLI 标志名。
        group: 可选前端分组名；None 表示常用参数。
        modes: 适用模式标识元组；空表示全部模式适用。
        required: 是否必填。
        help: 参数帮助说明。
    """

    key: str
    label: str
    kind: ParamKind
    default: ParamValue | None = None
    options: tuple[str, ...] = ()
    flag: str | None = None
    false_flag: str | None = None
    group: str | None = None
    modes: tuple[str, ...] = ()
    required: bool = False
    help: str | None = None


class ToolModeResponse(_ToolApiModel):
    """前端切换多子命令/多模式时展示的单个模式摘要。

    Attributes:
        id: 模式稳定标识。
        label: 中文展示名。
        description: 模式用途说明。
        requires_gpu: 该模式是否申请 GPU。
        timeout_s: 该模式默认超时秒数。
        output_format: 产物登记格式键。
        output_version: 产物格式版本或模板（如 `2.1` 或 `{param.format}`）。
        default_ingest_mode: 该模式默认登记方式（new_dataset 或 none）。
        has_preflight: 该模式是否声明只读预检命令。
        uses_output_dir: 该模式命令模板是否写入 `{output_dir}`。
        run_args: 执行命令参数模板元组（供前端实时预览完整命令）。
        preflight_args: 预检命令参数模板元组；无预检时为 None。
        preflight_append_flags: 预检命令是否自动追加 flag 参数。
    """

    id: str
    label: str
    description: str = ""
    requires_gpu: bool = False
    gpu_count: int | None = Field(default=None, ge=1, le=8)
    requires_input: bool = True
    timeout_s: int = 86_400
    output_format: str = "lerobot"
    output_version: str | None = None
    default_target_dir: str = "转换"
    default_ingest_mode: IngestMode = "new_dataset"
    has_preflight: bool = False
    uses_output_dir: bool = True
    modifies_input: bool = False
    run_args: tuple[str, ...] = ()
    preflight_args: tuple[str, ...] | None = None
    preflight_append_flags: bool = False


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
        tool_dir: 解析后的工具目录绝对路径（无效清单为 None）。
        executable_path: 可执行文件路径（无效清单为 None）。
        requires_gpu: 是否需要分配 GPU。
        allow_network: 是否允许联网。
        timeout_s: 超时秒数。
        formats: 适用输入格式提示。
        robot_models: 适用机器人型号提示。
        target_datasets: 适用数据集名称提示。
        output_format: 产物登记格式。
        output_version: 可选产物格式版本或模板。
        output_layout: 兼容历史清单的布局字段。
        default_ingest_mode: 默认登记方式（new_dataset 或 none）。
        has_preflight: 默认模式是否声明了只读预检命令。
        uses_output_dir: 默认模式命令模板是否写入 `{output_dir}`。
        run_args: 默认模式执行命令参数模板元组（供前端命令行预览）。
        preflight_args: 默认模式预检命令参数模板元组；无预检时为 None。
        preflight_append_flags: 默认模式预检是否自动追加 flag 参数。
        modes: 多模式工具的模式摘要元组；单模式工具为空元组。
        params: 参数表单定义元组。
    """

    tool_id: str
    name: str
    version: str
    description: str
    status: Literal["ready", "missing_executable", "invalid"]
    error: str | None = None
    manifest_path: str
    tool_dir: str | None = None
    executable_path: str | None = None
    category: ToolCategory | None = None
    requires_gpu: bool = False
    gpu_count: int | None = Field(default=None, ge=1, le=8)
    requires_input: bool = True
    allow_network: bool = False
    timeout_s: int = 86_400
    formats: tuple[str, ...] = ()
    robot_models: tuple[str, ...] = ()
    target_datasets: tuple[str, ...] = ()
    output_format: str = "lerobot"
    output_version: str | None = None
    default_target_dir: str = "转换"
    output_layout: Literal["single", "multi_subdir"] = "single"
    default_ingest_mode: IngestMode = "new_dataset"
    has_preflight: bool = False
    uses_output_dir: bool = True
    modifies_input: bool = False
    run_args: tuple[str, ...] = ()
    preflight_args: tuple[str, ...] | None = None
    preflight_append_flags: bool = False
    modes: tuple[ToolModeResponse, ...] = ()
    params: tuple[ToolParamResponse, ...] = ()


class ToolConflictResponse(_ToolApiModel):
    """递归扫描发现重复 `tool_id` 时的冲突提示。

    Attributes:
        tool_id: 发生重复声明的工具标识。
        selected_manifest_path: 当前优先选用并生效的清单路径（成员脱敏为工具库相对路径）。
        manifest_paths: 所有声明该 tool_id 的清单路径元组。
        message: 中文冲突说明。
    """

    tool_id: str
    selected_manifest_path: str
    manifest_paths: tuple[str, ...]
    message: str


class ToolListResponse(_ToolApiModel):
    """工具库动态扫描响应。

    Attributes:
        tools_dir: 扫描的导航层工具库目录绝对路径。
        items: 按 tool_id 升序排列的工具摘要元组。
        conflicts: 递归扫描发现的重复 tool_id 冲突明细元组。
    """

    tools_dir: str
    items: tuple[ToolSummaryResponse, ...]
    conflicts: tuple[ToolConflictResponse, ...] = ()


class UpdateToolCategoryPayload(_ToolApiModel):
    """管理员修改工具分类并迁移目录的请求体（不支持修改 tool_id）。

    Attributes:
        category: 目标单分类名称（非空、去首尾空白、禁止保留名与路径越界符）。
        overwrite: 目标分类下已存在同名目录时是否覆盖，默认 False。
    """

    category: ToolCategory
    overwrite: bool = False


class SubmitToolPreflightPayload(_ToolApiModel):
    """提交只读工具预检作业的请求体。

    Attributes:
        mode: 可选多模式工具的子命令模式标识。
        dataset_id: 可选输入数据集编号，与 input_path 二选一。
        link_name: 可选数据集内链接名。
        input_path: 可选存储根内绝对路径，与 dataset_id 二选一。
        params: 工具参数键值映射。
    """

    mode: str | None = Field(default=None, pattern=PARAM_KEY_PATTERN)
    dataset_id: DatasetId | None = None
    link_name: EntryName | None = None
    input_path: str | None = Field(
        default=None, min_length=1, max_length=2048, pattern=_PATH_PATTERN
    )
    params: dict[str, ParamValue] = Field(default_factory=dict)


class SubmitToolRunPayload(_ToolApiModel):
    """提交工具运行作业的请求体。

    Attributes:
        mode: 可选多模式工具的子命令模式标识。
        dataset_id: 可选输入数据集编号，与 input_path 二选一。
        link_name: 可选数据集内链接名。
        input_path: 可选存储根内绝对路径，与 dataset_id 二选一。
        params: 工具参数键值映射。
        output_root: 已登记可写存储根名称。
        target_dir: 正式入库相对目录，默认 `转换`。
        dataset_name: 整包新建 1 个数据集时的可选名称。
        ingest_mode: 退出码 0 后的登记方式（new_dataset 或 none）；未传时回退 auto_ingest 或模式默认。
        auto_ingest: 兼容字段；未传 ingest_mode 时 True 等价 new_dataset、False 等价 none。
    """

    mode: str | None = Field(default=None, pattern=PARAM_KEY_PATTERN)
    dataset_id: DatasetId | None = None
    link_name: EntryName | None = None
    input_path: str | None = Field(
        default=None, min_length=1, max_length=2048, pattern=_PATH_PATTERN
    )
    params: dict[str, ParamValue] = Field(default_factory=dict)
    output_root: str | None = Field(default=None, pattern=f"^{JOB_TYPE_KEY_PATTERN}$")
    target_dir: str = Field(default="转换", min_length=1, max_length=512)
    dataset_name: EntryName | None = None
    ingest_mode: IngestMode | None = None
    auto_ingest: bool | None = None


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
