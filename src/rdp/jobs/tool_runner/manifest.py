"""工具自描述清单 `rdp-tool.toml` 的动态发现与命令组装（领域层，ADR 0012 / ADR 0013）。

递归只读扫描 `<nav_root>/工具/` 下所有文件名严格为 `rdp-tool.toml` 的清单，
跳过隐藏目录、构建缓存目录、所有软链接及 `实验/` 目录，不修改任何工具文件、不校验硬编码指纹；
TOML 解析直接使用标准库 tomllib，校验使用 Pydantic。
"""

import os
import re
import shlex
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, Self, cast

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    InputError,
)
from rdp.infra.fs_readonly import read_bytes_limited
from rdp.jobs.datasets.catalog import SOURCE_FORMATS
from rdp.jobs.errors import JobInputError, JobNotFoundError

# 导航层工具库目录名及清单约定，均位于非数据集目录 `工具/` 下（GLOSSARY.md、ADR 0013）。
TOOLS_SUBDIR = "工具"
EXTERNAL_MANIFESTS_DIR = "_manifests"
MANIFEST_FILENAME = "rdp-tool.toml"
# 递归扫描默认跳过的目录名：实验目录、历史外置清单目录及常见语言缓存/依赖/测试目录。
IGNORED_TOOL_SCAN_DIRS = frozenset(
    {
        "__pycache__",
        "node_modules",
        "target",
        "tests",
        "实验",
        EXTERNAL_MANIFESTS_DIR,
    }
)
# 单分类保留名：避免与实验目录、历史保留目录、扫描跳过目录或前端「全部/未分类」胶囊冲突。
RESERVED_TOOL_CATEGORIES = frozenset(
    {
        "实验",
        EXTERNAL_MANIFESTS_DIR,
        "未分类",
        "all",
        "全部",
        "__pycache__",
        "node_modules",
        "target",
        "tests",
    }
)
# 递归扫描最大目录深度，防止极端目录结构造成无界遍历（规范 2.7）。
MAX_TOOL_SCAN_DEPTH = 16
MAX_TOOL_CATEGORY_CHARS = 64
# 单份清单上限 256 KiB，防止误读超大文件拖慢请求。
MAX_MANIFEST_BYTES = 256 * 1024
# 默认超时 24 小时，上限 7 天，覆盖大规模数据集（如 36 任务流式转换）。
DEFAULT_TOOL_TIMEOUT_S = 86_400
MAX_TOOL_TIMEOUT_S = 7 * 86_400

TOOL_ID_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
PARAM_KEY_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_.]+)\}")
_VALID_FORMATS = frozenset(SOURCE_FORMATS)
_FROZEN = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
type ParamValue = str | int | float | bool
type ParamKind = Literal["string", "text", "select", "int", "float", "bool", "tokens"]
type IngestMode = Literal["new_dataset", "none"]


def validate_tool_category(raw: str) -> str:
    """校验单分类名称：去首尾空白后非空、单层安全目录名，且不得使用保留名。

    Args:
        raw: 原始分类名称文本。

    Returns:
        去除首尾空白后的合法单分类名称。

    Raises:
        ValueError: 分类为空、超长、含路径分隔符/控制字符/`..`/`.` 开头或命中保留名。

    Side Effects:
        无。

    Time Semantics:
        同步纯校验。
    """
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("分类名称不能为空")
    if len(cleaned) > MAX_TOOL_CATEGORY_CHARS:
        raise ValueError(f"分类名称长度不能超过 {MAX_TOOL_CATEGORY_CHARS} 个字符")
    if (
        "\0" in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or cleaned.startswith(".")
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
    ):
        raise ValueError("分类名称不能包含路径分隔符、..、控制字符或以 . 开头")
    if cleaned in RESERVED_TOOL_CATEGORIES or cleaned.casefold() in RESERVED_TOOL_CATEGORIES:
        raise ValueError(f"分类名称 {cleaned!r} 为平台保留名，请改用其他名称")
    return cleaned


ToolCategory = Annotated[
    str,
    Field(strict=True, min_length=1, max_length=MAX_TOOL_CATEGORY_CHARS),
    AfterValidator(validate_tool_category),
]


class ToolParamSpec(BaseModel):
    """清单中声明的一个用户可填参数，供前端动态渲染表单和后端校验。

    Attributes:
        key: 参数英文键，匹配 `[a-z][a-z0-9_]{0,63}`。
        label: 前端展示的中文名称，1-64 字符。
        kind: 参数类型：string/text/select/int/float/bool/tokens。
        default: 默认值，类型需与 kind 相符；None 表示无默认值。
        options: kind 为 select 时的候选字符串元组。
        flag: 可选 CLI 选项名（如 `--episodes`、`--skip-depth`）；设值时由平台自动追加。
        false_flag: 仅 bool 参数可用，取 False 时追加的反向 CLI 选项名（如 `--with-depth`）。
        group: 可选前端分组名（如 `三层清洗规则`）；None 表示常用参数直接展开显示。
        modes: 适用模式标识元组；为空表示对全部模式生效。
        required: True 表示运行前必须提供非空值。
        help: 可选参数说明文字。
    """

    model_config = _FROZEN
    key: str = Field(pattern=PARAM_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=64)
    kind: ParamKind = "string"
    default: ParamValue | None = None
    options: tuple[str, ...] = ()
    flag: str | None = Field(default=None, min_length=1, max_length=64)
    false_flag: str | None = Field(default=None, min_length=1, max_length=64)
    group: str | None = Field(default=None, min_length=1, max_length=32)
    modes: tuple[str, ...] = ()
    required: bool = False
    help: str | None = Field(default=None, max_length=256)

    @model_validator(mode="after")
    def validate_spec(self) -> Self:
        """核对 select 候选、flag/false_flag、模式归属与默认值合法性。

        Args:
            无。

        Returns:
            校验通过的参数定义。

        Raises:
            ValueError: 选项非法、非 bool 使用 false_flag、模式名不合法或 default 与 kind 冲突。

        Side Effects:
            无。

        Time Semantics:
            清单解析期同步校验。
        """
        if self.kind == "select" and not self.options:
            raise ValueError("select 参数必须提供非空 options")
        _validate_cli_flag(self.flag, "flag")
        if self.false_flag is not None:
            if self.kind != "bool":
                raise ValueError("仅 bool 参数支持 false_flag")
            _validate_cli_flag(self.false_flag, "false_flag")
        if len(self.modes) != len(set(self.modes)):
            raise ValueError("参数 modes 中存在重复模式标识")
        for mode_id in self.modes:
            if re.fullmatch(PARAM_KEY_PATTERN, mode_id) is None:
                raise ValueError(f"参数 modes 含非法模式标识 {mode_id!r}")
        if self.default is not None:
            _validate_param_value(self, self.default)
        return self


class ToolCommandSpec(BaseModel):
    """一条非 shell 的工具命令模板，由参数数组与可选超时组成。

    Attributes:
        args: 传给可执行文件的参数模板元组，不含可执行文件本身，至少 1 项。
        timeout_s: 可选超时覆盖秒数，1 至 MAX_TOOL_TIMEOUT_S；None 沿用清单或模式默认值。
        append_flags: 是否自动追加未在 args 中显式引用的 flag 参数；None 时 run/resume 为 True、preflight 为 False。
    """

    model_config = _FROZEN
    args: tuple[str, ...] = Field(min_length=1)
    timeout_s: int | None = Field(default=None, ge=1, le=MAX_TOOL_TIMEOUT_S)
    append_flags: bool | None = None


class ToolModeSpec(BaseModel):
    """单个工具下的一个运行模式（对应 CLI 子命令或独立用途）。

    Attributes:
        id: 模式英文标识，匹配 PARAM_KEY_PATTERN（如 `pipeline`、`verify`、`extract`）。
        label: 前端展示的中文名称，1-64 字符。
        description: 一句话用途说明，最多 256 字符。
        run: 该模式对应的执行命令模板。
        resume: 可选原地续跑命令模板；None 时复用该模式的 run。
        preflight: 可选该模式专属的只读预检命令；None 时该模式无预检入口。
        requires_gpu: 可选覆盖工具级 requires_gpu；None 沿用工具级配置。
        timeout_s: 可选覆盖工具级 timeout_s；None 沿用工具级配置。
        output_format: 可选覆盖产物格式键；None 沿用工具级配置。
        output_version: 可选覆盖产物格式版本或模板（如 `2.1` 或 `{param.format}`）；None 沿用工具级配置。
        default_ingest_mode: 可选覆盖该模式默认登记方式；None 沿用工具级 default_ingest_mode。
    """

    model_config = _FROZEN
    id: str = Field(pattern=PARAM_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=256)
    run: ToolCommandSpec
    resume: ToolCommandSpec | None = None
    preflight: ToolCommandSpec | None = None
    requires_gpu: bool | None = None
    gpu_count: int | None = Field(default=None, ge=1, le=8)
    requires_input: bool | None = None
    timeout_s: int | None = Field(default=None, ge=1, le=MAX_TOOL_TIMEOUT_S)
    output_format: str | None = None
    output_version: str | None = Field(default=None, min_length=1, max_length=64)
    default_target_dir: str | None = Field(default=None, min_length=1, max_length=512)
    default_ingest_mode: IngestMode | None = None
    modifies_input: bool | None = None

    @model_validator(mode="after")
    def validate_mode(self) -> Self:
        """核对模式覆盖的输出格式已登记且默认目标相对目录安全。"""
        if self.output_format is not None and self.output_format not in _VALID_FORMATS:
            raise ValueError(f"模式 {self.id} 的 output_format={self.output_format!r} 未登记")
        if self.default_target_dir is not None:
            _validate_default_target_dir(self.default_target_dir)
        return self


class ToolManifest(BaseModel):
    """单个工具的自描述清单（schema_version = 1，ADR 0013）。

    Attributes:
        schema_version: 固定为 1。
        id: 稳定英文标识，匹配 TOOL_ID_PATTERN。
        name: 前端展示名称，1-64 字符。
        version: 说明性版本文字，只记录不阻断（ADR 0012）。
        description: 一句话用途说明，最多 256 字符。
        tool_dir: 工具目录（相对清单所在目录或绝对路径），默认 `.`。
        executable: 可执行文件路径（相对 tool_dir 或绝对路径）。
        requires_gpu: True 时自动从 worker 资源池申请 GPU 并注入 CUDA_VISIBLE_DEVICES。
        allow_network: False（默认）时向子进程注入 HF_HUB_OFFLINE=1 等离线变量。
        timeout_s: 运行超时秒数，默认 DEFAULT_TOOL_TIMEOUT_S。
        formats: 适用输入格式提示元组（空表示不限）。
        robot_models: 适用机器人型号提示元组（空表示不限）。
        target_datasets: 适用数据集名称提示元组（空表示通用或不限特定数据集）。
        output_format: 产出数据集入库时使用的已登记格式键，默认 lerobot。
        output_version: 可选产物格式版本或模板（如 `2.1` 或 `{param.format}`），用于无顶层 info.json 时记录数据块版本。
        output_layout: 兼容历史清单的布局提示（平台统一按整包登记为 1 个数据集，不再拆平级子集）。
        default_ingest_mode: 退出码为 0 时的默认登记方式：new_dataset（整包新建 1 个数据集）或 none（不动列表）。
        preflight: 单模式工具的可选只读预检命令；多模式工具请在各 mode 下声明。
        run: 单模式工具的执行命令模板；声明 modes 时可省略。
        resume: 单模式工具的可选原地续跑命令模板；省略时复用 run。
        modes: 可选多子命令/多模式定义元组；非空时优先按模式解析。
        params: 参数表单与选项定义元组，键不可重复。
    """

    model_config = _FROZEN
    schema_version: Literal[1] = 1
    id: str = Field(pattern=TOOL_ID_PATTERN)
    name: str = Field(min_length=1, max_length=64)
    version: str = Field(default="unknown", min_length=1, max_length=64)
    description: str = Field(default="", max_length=256)
    tool_dir: str = Field(default=".", min_length=1, max_length=512)
    executable: str = Field(min_length=1, max_length=512)
    category: ToolCategory | None = None
    requires_gpu: bool = False
    gpu_count: int | None = Field(default=None, ge=1, le=8)
    requires_input: bool = True
    allow_network: bool = False
    timeout_s: int = Field(default=DEFAULT_TOOL_TIMEOUT_S, ge=1, le=MAX_TOOL_TIMEOUT_S)
    formats: tuple[str, ...] = ()
    robot_models: tuple[str, ...] = ()
    target_datasets: tuple[str, ...] = ()
    output_format: str = "lerobot"
    output_version: str | None = Field(default=None, min_length=1, max_length=64)
    default_target_dir: str = Field(default="转换", min_length=1, max_length=512)
    output_layout: Literal["single", "multi_subdir"] = "single"
    default_ingest_mode: IngestMode = "new_dataset"
    modifies_input: bool = False
    preflight: ToolCommandSpec | None = None
    run: ToolCommandSpec | None = None
    resume: ToolCommandSpec | None = None
    modes: tuple[ToolModeSpec, ...] = ()
    params: tuple[ToolParamSpec, ...] = ()

    @field_validator("category", mode="before")
    @classmethod
    def _normalize_optional_category(cls, value: object) -> object:
        """清单未填或为空白字符串时统一视作未分类（None），不将旧清单判为无效。"""
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def validate_manifest(self) -> Self:
        """核对参数键唯一性、模式引用关系、命令段及输出格式已登记。

        Args:
            无。

        Returns:
            校验通过的不可变清单。

        Raises:
            ValueError: 参数键或模式标识重复、缺少 run/modes、参数引用未知模式或 output_format 未登记。

        Side Effects:
            无。

        Time Semantics:
            清单解析期同步校验。
        """
        keys = [item.key for item in self.params]
        if len(keys) != len(set(keys)):
            raise ValueError("params 中存在重复的参数 key")
        if self.output_format not in _VALID_FORMATS:
            raise ValueError(f"output_format={self.output_format!r} 未在导航格式表中登记")
        _validate_default_target_dir(self.default_target_dir)
        if self.run is None and not self.modes:
            raise ValueError("必须配置 [run] 或至少一个 [[modes]]")
        mode_ids = [item.id for item in self.modes]
        if len(mode_ids) != len(set(mode_ids)):
            raise ValueError("modes 中存在重复的模式 id")
        known_modes = set(mode_ids)
        for param in self.params:
            unknown = [mid for mid in param.modes if mid not in known_modes]
            if unknown:
                raise ValueError(f"参数 {param.key} 引用了未声明的模式：{', '.join(unknown)}")
        return self


@dataclass(frozen=True)
class DiscoveredTool:
    """扫描到的一条工具清单快照，坏清单隔离报告而不阻断其他工具。

    Attributes:
        tool_id: 工具标识；无效清单时回退目录或文件名。
        manifest_path: 清单文件绝对路径。
        tool_dir: 解析后的工具目录绝对路径；清单无效时为 None。
        executable_path: 解析后的可执行文件绝对路径；清单无效时为 None。
        status: ready（可执行）、missing_executable（程序缺失/不可执行）、invalid（清单无效）。
        error: 非 ready 时的中文原因说明；ready 时为 None。
        manifest: 校验通过的 ToolManifest；invalid 时为 None。
    """

    tool_id: str
    manifest_path: Path
    tool_dir: Path | None
    executable_path: Path | None
    status: Literal["ready", "missing_executable", "invalid"]
    error: str | None
    manifest: ToolManifest | None


@dataclass(frozen=True)
class DuplicateToolConflict:
    """递归扫描发现多个 `rdp-tool.toml` 声明相同 `tool_id` 时的冲突记录。

    Attributes:
        tool_id: 发生重复声明的工具标识。
        selected_manifest_path: 平台优先选用并保留的清单绝对路径。
        manifest_paths: 声明该 tool_id 的全部清单绝对路径元组（按路径排序）。
    """

    tool_id: str
    selected_manifest_path: Path
    manifest_paths: tuple[Path, ...]


@dataclass(frozen=True)
class ToolDiscoveryResult:
    """工具库动态扫描结果，同时返回去重后的工具清单与重复 `tool_id` 冲突明细。

    Attributes:
        items: 按 tool_id 升序排列的去重后工具摘要元组。
        conflicts: 按 tool_id 升序排列的重复工具标识冲突元组。
    """

    items: tuple[DiscoveredTool, ...]
    conflicts: tuple[DuplicateToolConflict, ...]


@dataclass(frozen=True)
class ResolvedToolMode:
    """解析后的当前运行模式配置，统一封装单模式与多模式工具的有效字段。

    Attributes:
        mode_id: 模式标识；单模式工具为 None。
        label: 模式展示名；单模式工具为 None。
        description: 模式说明文本。
        run: 当前模式执行命令模板。
        resume: 当前模式续跑命令模板；None 时复用 run。
        preflight: 当前模式只读预检命令模板；None 表示不支持预检。
        requires_gpu: 当前模式是否需要 GPU。
        timeout_s: 当前模式默认超时秒数。
        output_format: 当前模式登记格式键。
        output_version: 当前模式格式版本模板或字面量；None 表示自动推断。
        default_ingest_mode: 当前模式默认登记方式。
        params: 当前模式适用的参数定义元组。
        uses_output_dir: 当前模式执行命令是否引用 `{output_dir}` 占位符。
    """

    mode_id: str | None
    label: str | None
    description: str
    run: ToolCommandSpec
    resume: ToolCommandSpec | None
    preflight: ToolCommandSpec | None
    requires_gpu: bool
    requires_input: bool
    timeout_s: int
    output_format: str
    output_version: str | None
    default_target_dir: str
    default_ingest_mode: IngestMode
    params: tuple[ToolParamSpec, ...]
    uses_output_dir: bool
    modifies_input: bool = False
    gpu_count: int | None = None


@dataclass(frozen=True)
class ToolContext:
    """组装一次工具命令行 argv 所需的全部显式路径和参数值。

    Attributes:
        tool: 已就绪的 DiscoveredTool，manifest 与 executable_path 非空。
        input_path: 原始数据目录或文件的绝对路径；无需本地输入的模式为 None。
        output_dir: 暂存输出目录绝对路径（预检时可传本机临时目录）。
        scratch_dir: 本机高速临时目录绝对路径。
        params: 经 normalize_params 校验过的参数值映射。
        mode_id: 可选多模式工具的目标模式标识；None 时取默认模式。
    """

    tool: DiscoveredTool
    input_path: Path | None
    output_dir: Path
    scratch_dir: Path
    params: Mapping[str, ParamValue]
    mode_id: str | None = None


def tools_library_root(nav_root: Path) -> Path:
    """返回导航层工具库目录 `<nav_root>/工具` 的绝对路径。

    Args:
        nav_root: 导航层根目录绝对路径。

    Returns:
        工具库目录绝对路径，不要求已存在。

    Raises:
        无。

    Side Effects:
        无（纯路径拼接）。

    Time Semantics:
        无。
    """
    return nav_root / TOOLS_SUBDIR


def scan_tools(nav_root: Path) -> ToolDiscoveryResult:
    """递归只读扫描 `<nav_root>/工具/` 下的全部 `rdp-tool.toml`，并报告重复 `tool_id` 冲突。

    Args:
        nav_root: 导航层根目录绝对路径；`<nav_root>/工具` 不存在时返回空结果。

    Returns:
        ToolDiscoveryResult，包含去重后的工具元组及重复 tool_id 冲突明细；
        存在重复声明时优先保留状态可用（ready > missing_executable > invalid）的清单，
        确保内置依赖按 tool_id 查找仍可正常工作，同时在 conflicts 中完整保留冲突提示。

    Raises:
        无（单份清单损坏只在该项标记 status="invalid"，不阻断其他工具）。

    Side Effects:
        无（只读目录与不超过 MAX_MANIFEST_BYTES 的清单文件，跳过软链接与忽略目录）。

    Time Semantics:
        每次调用现场扫描文件系统，新增、修改或移动清单立即生效，无需重启服务。
    """
    library = tools_library_root(nav_root)
    if library.is_symlink() or not library.is_dir():
        return ToolDiscoveryResult(items=(), conflicts=())
    candidates = _collect_manifest_paths(library)
    grouped: dict[str, list[DiscoveredTool]] = {}
    for manifest_path, fallback_id in candidates:
        item = _load_one(manifest_path, fallback_id)
        grouped.setdefault(item.tool_id, []).append(item)

    items: list[DiscoveredTool] = []
    conflicts: list[DuplicateToolConflict] = []
    status_rank = {"ready": 0, "missing_executable": 1, "invalid": 2}
    for tool_id in sorted(grouped):
        group = grouped[tool_id]
        ordered = sorted(
            group,
            key=lambda candidate: (
                status_rank[candidate.status],
                len(candidate.manifest_path.parts),
                candidate.manifest_path.as_posix(),
            ),
        )
        selected = ordered[0]
        items.append(selected)
        if len(group) > 1:
            conflicts.append(
                DuplicateToolConflict(
                    tool_id=tool_id,
                    selected_manifest_path=selected.manifest_path,
                    manifest_paths=tuple(
                        sorted(
                            (candidate.manifest_path for candidate in group),
                            key=lambda path: path.as_posix(),
                        )
                    ),
                )
            )
    return ToolDiscoveryResult(items=tuple(items), conflicts=tuple(conflicts))


def discover_tools(nav_root: Path) -> tuple[DiscoveredTool, ...]:
    """动态只读扫描导航层工具库下的全部自描述清单。

    Args:
        nav_root: 导航层根目录绝对路径；`<nav_root>/工具` 不存在时返回空元组。

    Returns:
        按 tool_id 升序排列的 DiscoveredTool 元组；递归扫描 `<nav_root>/工具/` 下所有 `rdp-tool.toml`。

    Raises:
        无（单份清单损坏只在该项标记 status="invalid"，不阻断其他工具）。

    Side Effects:
        无（只读目录与不超过 MAX_MANIFEST_BYTES 的清单文件，不修改工具目录，不校验指纹）。

    Time Semantics:
        每次调用现场扫描文件系统，新增或修改清单立即生效，无需重启服务。
    """
    return scan_tools(nav_root).items


def find_tool(nav_root: Path, tool_id: str) -> DiscoveredTool:
    """按 tool_id 动态查找一个已就绪的工具，不存在或不可用时抛出统一 InputError。

    Args:
        nav_root: 导航层根目录绝对路径。
        tool_id: 目标工具标识字符串。

    Returns:
        status 为 ready 的 DiscoveredTool。

    Raises:
        InputError: 未找到该 tool_id、清单无效或可执行文件不可执行（404/400）。

    Side Effects:
        无（只读扫描工具库）。

    Time Semantics:
        现场读取磁盘清单，不依赖启动期缓存。
    """
    matched = next((item for item in discover_tools(nav_root) if item.tool_id == tool_id), None)
    if matched is None:
        failure = _tool_input_error(
            "TOOL_NOT_FOUND",
            f"工具库中未找到工具 {tool_id}",
            expected="在 <导航层>/工具/ 下的工具目录中提供 rdp-tool.toml 清单",
            tool_id=tool_id,
            status_code=404,
        )
        raise failure
    if matched.status != "ready" or matched.manifest is None or matched.executable_path is None:
        failure = _tool_input_error(
            "TOOL_UNAVAILABLE",
            matched.error or "工具当前不可用",
            expected="清单格式合法且可执行文件存在并具备执行权限",
            tool_id=tool_id,
            status_code=400,
        )
        raise failure
    return matched


def resolve_tool_mode(manifest: ToolManifest, mode_id: str | None = None) -> ResolvedToolMode:
    """解析工具清单当前生效的模式配置（兼容无 modes 的单模式清单）。

    Args:
        manifest: 已校验的工具清单。
        mode_id: 可选目标模式标识；None 时对多模式工具默认取首个模式。

    Returns:
        合并工具级默认值与模式覆盖项后的 ResolvedToolMode。

    Raises:
        InputError: 指定的 mode_id 不存在，或单模式工具传入了非空 mode_id（422）。
        DefectError: 单模式清单缺少必需的 run 命令定义。

    Side Effects:
        无（纯计算）。

    Time Semantics:
        同步纯函数。
    """
    if not manifest.modes:
        if mode_id is not None:
            failure = _tool_input_error(
                "TOOL_MODE_UNKNOWN",
                f"工具 {manifest.id} 未声明多模式，不支持指定 mode={mode_id!r}",
                expected="省略 mode 字段",
                tool_id=manifest.id,
                status_code=422,
            )
            raise failure
        if manifest.run is None:
            raise DefectError()
        return ResolvedToolMode(
            mode_id=None,
            label=None,
            description=manifest.description,
            run=manifest.run,
            resume=manifest.resume,
            preflight=manifest.preflight,
            requires_gpu=manifest.requires_gpu,
            requires_input=manifest.requires_input,
            timeout_s=manifest.timeout_s,
            output_format=manifest.output_format,
            output_version=manifest.output_version,
            default_target_dir=manifest.default_target_dir,
            default_ingest_mode=manifest.default_ingest_mode,
            params=manifest.params,
            uses_output_dir=_uses_output_dir(manifest.run.args),
            modifies_input=_infer_modifies_input(
                explicit=manifest.modifies_input,
                requires_input=manifest.requires_input,
                uses_output_dir=_uses_output_dir(manifest.run.args),
                mode_id=None,
                label=manifest.name,
                description=manifest.description,
                run_args=manifest.run.args,
            ),
            gpu_count=(manifest.gpu_count or 1) if manifest.requires_gpu else None,
        )
    chosen = _find_mode_spec(manifest, mode_id)
    scoped_params = tuple(
        spec for spec in manifest.params if not spec.modes or chosen.id in spec.modes
    )
    eff_requires_gpu = manifest.requires_gpu if chosen.requires_gpu is None else chosen.requires_gpu
    eff_gpu_count = (
        (chosen.gpu_count if chosen.gpu_count is not None else (manifest.gpu_count or 1))
        if eff_requires_gpu
        else None
    )
    eff_requires_input = (
        manifest.requires_input if chosen.requires_input is None else chosen.requires_input
    )
    eff_uses_output = _uses_output_dir(chosen.run.args)
    eff_desc = chosen.description or manifest.description
    return ResolvedToolMode(
        mode_id=chosen.id,
        label=chosen.label,
        description=eff_desc,
        run=chosen.run,
        resume=chosen.resume,
        preflight=chosen.preflight,
        requires_gpu=eff_requires_gpu,
        requires_input=eff_requires_input,
        timeout_s=manifest.timeout_s if chosen.timeout_s is None else chosen.timeout_s,
        output_format=chosen.output_format or manifest.output_format,
        output_version=(
            chosen.output_version if chosen.output_version is not None else manifest.output_version
        ),
        default_target_dir=chosen.default_target_dir or manifest.default_target_dir,
        default_ingest_mode=chosen.default_ingest_mode or manifest.default_ingest_mode,
        params=scoped_params,
        uses_output_dir=eff_uses_output,
        modifies_input=_infer_modifies_input(
            explicit=(
                manifest.modifies_input if chosen.modifies_input is None else chosen.modifies_input
            ),
            requires_input=eff_requires_input,
            uses_output_dir=eff_uses_output,
            mode_id=chosen.id,
            label=chosen.label,
            description=eff_desc,
            run_args=chosen.run.args,
        ),
        gpu_count=eff_gpu_count,
    )


def resolve_output_version(
    resolved: ResolvedToolMode, params: Mapping[str, ParamValue]
) -> str | None:
    """结合运行参数解析清单声明的产物格式版本号（如 v2.1 归一为 2.1）。

    Args:
        resolved: 当前已解析的工具模式。
        params: 经 normalize_params 校验过的运行参数映射。

    Returns:
        去掉前导 v 的版本号文本（如 `2.1`、`3.0`）；未声明或占位符未填时返回 None。

    Raises:
        无。

    Side Effects:
        无（纯计算）。

    Time Semantics:
        同步纯函数。
    """
    template = resolved.output_version
    if not template:
        return None
    missing = False

    def replace(match: re.Match[str]) -> str:
        nonlocal missing
        name = match.group(1)
        if name.startswith("param."):
            key = name.removeprefix("param.")
            if key in params:
                return str(params[key])
        missing = True
        return ""

    rendered = _PLACEHOLDER_RE.sub(replace, template).strip()
    if missing or not rendered:
        return None
    cleaned = rendered.removeprefix("v").strip()
    return cleaned or None


def normalize_params(
    manifest: ToolManifest,
    raw_params: Mapping[str, object],
    *,
    mode_id: str | None = None,
) -> dict[str, ParamValue]:
    """依据清单及当前模式适用的 `[[params]]` 校验并补齐默认值，返回干净的参数映射。

    Args:
        manifest: 已校验的工具清单。
        raw_params: 客户端提交的参数键值映射。
        mode_id: 可选目标模式标识；多模式工具按该模式过滤适用参数。

    Returns:
        仅含当前模式已声明参数键、类型严格的字典（省略未填且无默认值的可选参数）。

    Raises:
        InputError: 模式不存在、传入未知参数键、缺少必填项、值类型不符、不在候选内或含 NUL 字节。

    Side Effects:
        无（纯校验）。

    Time Semantics:
        同步纯函数。
    """
    resolved = resolve_tool_mode(manifest, mode_id)
    specs = {spec.key: spec for spec in resolved.params}
    unknown = sorted(set(raw_params) - set(specs))
    if unknown:
        failure = _tool_input_error(
            "TOOL_PARAM_UNKNOWN",
            f"存在未声明的工具参数：{', '.join(unknown)}",
            expected="仅提交当前工具模式 params 中声明的参数键",
            tool_id=manifest.id,
            status_code=422,
        )
        raise failure
    normalized: dict[str, ParamValue] = {}
    for spec in resolved.params:
        value = raw_params.get(spec.key, spec.default)
        if value is None or (isinstance(value, str) and value == "" and not spec.required):
            if spec.required:
                failure = _tool_input_error(
                    "TOOL_PARAM_REQUIRED",
                    f"缺少必填参数：{spec.label}（{spec.key}）",
                    expected="填写非空参数值",
                    tool_id=manifest.id,
                    status_code=422,
                )
                raise failure
            continue
        try:
            normalized[spec.key] = _validate_param_value(spec, value)
        except ValueError as error:
            failure = _tool_input_error(
                "TOOL_PARAM_INVALID",
                f"参数 {spec.label}（{spec.key}）不合法：{error}",
                expected="按清单声明的类型和候选范围填写",
                tool_id=manifest.id,
                status_code=422,
            )
            raise failure from error
    return normalized


def build_command_argv(
    context: ToolContext, *, mode: Literal["preflight", "run", "resume"]
) -> tuple[str, ...]:
    """把清单命令模板与显式路径/参数组装为非 shell 的绝对 argv 元组。

    Args:
        context: 包含就绪工具、输入路径、暂存输出目录、临时目录、模式及已校验参数的上下文。
        mode: preflight（只读预检）、run（首次运行）或 resume（原地续跑，无专用段时复用 run）。

    Returns:
        以可执行文件绝对路径开头的非空 argv 字符串元组；所有项不含 NUL 字节。

    Raises:
        InputError: 请求 preflight 但模式未配置、模式不存在、引用未提供参数或占位符非法。

    Side Effects:
        无（纯函数，不访问文件系统或执行子进程）。

    Time Semantics:
        同步纯函数。
    """
    manifest = context.tool.manifest
    executable = context.tool.executable_path
    tool_dir = context.tool.tool_dir
    if manifest is None or executable is None or tool_dir is None:
        failure = _tool_input_error(
            "TOOL_UNAVAILABLE",
            "工具未处于可用状态",
            expected="status 为 ready 的工具清单",
            tool_id=context.tool.tool_id,
            status_code=400,
        )
        raise failure
    resolved = resolve_tool_mode(manifest, context.mode_id)
    spec = _select_command_spec(manifest.id, resolved, mode)
    variables = _template_variables(context, tool_dir)
    used_params: set[str] = set()
    argv: list[str] = [str(executable)]
    for token in spec.args:
        argv.extend(_expand_token(token, variables, manifest.id, resolved.params, used_params))
    should_append = spec.append_flags if spec.append_flags is not None else (mode != "preflight")
    if should_append:
        _append_flag_params(argv, resolved.params, context.params, used_params)
    return tuple(argv)


def _collect_manifest_paths(library: Path) -> list[tuple[Path, str]]:
    """递归枚举 `<工具>/` 下全部 `rdp-tool.toml` 清单，跳过软链接、隐藏目录及忽略目录。"""
    results: list[tuple[Path, str]] = []
    stack: list[tuple[Path, int]] = [(library, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            with os.scandir(current) as scanner:
                entries = sorted(scanner, key=lambda item: item.name)
        except OSError:
            continue
        subdirs: list[Path] = []
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.name == MANIFEST_FILENAME:
                    if entry.is_file(follow_symlinks=False):
                        results.append((Path(entry.path), current.name))
                    continue
                if entry.name.startswith(".") or entry.name in IGNORED_TOOL_SCAN_DIRS:
                    continue
                if depth < MAX_TOOL_SCAN_DEPTH and entry.is_dir(follow_symlinks=False):
                    subdirs.append(Path(entry.path))
            except OSError:
                continue
        # 逆序压栈使出栈遍历保持字典序稳定。
        for subdir in reversed(subdirs):
            stack.append((subdir, depth + 1))
    results.sort(key=lambda item: item[0].as_posix())
    return results


def _load_one(manifest_path: Path, fallback_id: str) -> DiscoveredTool:
    """只读解析单份清单并探测可执行文件是否存在且可执行。"""
    try:
        try:
            raw = read_bytes_limited(manifest_path, max_bytes=MAX_MANIFEST_BYTES, retry_delays=())
        except ValueError:
            return _invalid_tool(fallback_id, manifest_path, "清单文件超过 256 KiB 大小上限")
        loaded = tomllib.loads(raw.decode("utf-8-sig"))
        manifest = ToolManifest.model_validate(loaded)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValidationError) as error:
        return _invalid_tool(fallback_id, manifest_path, f"清单解析失败：{error}")
    base_dir = manifest_path.parent
    raw_dir = Path(manifest.tool_dir)
    tool_dir = raw_dir if raw_dir.is_absolute() else (base_dir / raw_dir).resolve()
    raw_exec = Path(manifest.executable)
    exec_path = raw_exec if raw_exec.is_absolute() else (tool_dir / raw_exec).resolve()
    if not tool_dir.is_dir():
        return DiscoveredTool(
            manifest.id,
            manifest_path,
            tool_dir,
            exec_path,
            "missing_executable",
            f"工具目录不存在：{tool_dir}",
            manifest,
        )
    if not exec_path.is_file() or not os.access(exec_path, os.X_OK):
        return DiscoveredTool(
            manifest.id,
            manifest_path,
            tool_dir,
            exec_path,
            "missing_executable",
            f"可执行文件不存在或无执行权限：{exec_path}",
            manifest,
        )
    return DiscoveredTool(manifest.id, manifest_path, tool_dir, exec_path, "ready", None, manifest)


def _invalid_tool(tool_id: str, manifest_path: Path, reason: str) -> DiscoveredTool:
    """构造单份坏清单的隔离结果。"""
    return DiscoveredTool(tool_id, manifest_path, None, None, "invalid", reason, None)


def _validate_param_value(spec: ToolParamSpec, value: object) -> ParamValue:
    """严格校验单个参数值，拒绝 bool 混充 int/float 及 NUL 字节。"""
    if spec.kind in {"bool", "int", "float"}:
        return _validate_scalar_param(spec.kind, value)
    return _validate_text_param(spec, value)


def _validate_scalar_param(kind: ParamKind, value: object) -> bool | int | float:
    """校验布尔与数值类参数。"""
    if kind == "bool":
        if type(value) is not bool:
            raise ValueError("须为布尔值")
        return value
    if kind == "int":
        if type(value) is not int:
            raise ValueError("须为整数")
        return value
    if type(value) is bool or not isinstance(value, (int, float)):
        raise ValueError("须为数值")
    return float(value)


def _validate_text_param(spec: ToolParamSpec, value: object) -> str:
    """校验文本、候选与 tokens 类参数。"""
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("须为不含 NUL 字符的文本")
    if spec.required and not value.strip():
        raise ValueError("不能为空白")
    if spec.kind == "select" and value not in spec.options:
        raise ValueError(f"须为以下候选之一：{', '.join(spec.options)}")
    if spec.kind == "tokens" and spec.required and not shlex.split(value):
        raise ValueError("至少需要填写一个条目")
    return value


def _validate_cli_flag(value: str | None, field_name: str) -> None:
    """确认 CLI 选项名不包含空白或 NUL 字符。"""
    if value is not None and (any(ch.isspace() for ch in value) or "\0" in value):
        raise ValueError(f"{field_name} 不得包含空白或 NUL 字符")


def _validate_default_target_dir(value: str) -> None:
    """校验清单声明的默认输出相对目录不含越界分量且不落入 `暂存/`。"""
    if "\0" in value or "\\" in value or value.startswith("/"):
        raise ValueError("default_target_dir 必须是使用 / 分隔的相对路径")
    parts = tuple(part for part in value.split("/") if part)
    if not parts or any(part in {".", ".."} or part.startswith(".") for part in parts):
        raise ValueError("default_target_dir 不能包含 .、.. 或隐藏目录分量")
    if parts[0] == "暂存":
        raise ValueError("default_target_dir 不能放在 暂存/ 内")


def _uses_output_dir(args: tuple[str, ...]) -> bool:
    """判断命令参数模板是否引用 `{output_dir}` 占位符。"""
    return any("{output_dir}" in token for token in args)


def _infer_modifies_input(
    *,
    explicit: bool,
    requires_input: bool,
    uses_output_dir: bool,
    mode_id: str | None,
    label: str | None,
    description: str,
    run_args: tuple[str, ...],
) -> bool:
    """判定工具模式是否原位修改输入数据（支持清单显式声明及针对既有原位修复子命令的启发式识别）。"""
    if explicit:
        return True
    if not requires_input or uses_output_dir:
        return False
    mode_key = (mode_id or "").lower()
    if mode_key.startswith(("fix_", "rw_")) or "inplace" in mode_key or "in_place" in mode_key:
        return True
    lowered_args = tuple(arg.lower() for arg in run_args)
    if any(arg in {"--in-place", "--inplace"} for arg in lowered_args):
        return True
    combined = f"{label or ''} {description}".lower()
    return any(token in combined for token in ("原位", "in-place", "inplace", "原地修复"))


def _find_mode_spec(manifest: ToolManifest, mode_id: str | None) -> ToolModeSpec:
    """从多模式清单中查找目标模式，未传时默认取第一项。"""
    if mode_id is None:
        return manifest.modes[0]
    matched = next((item for item in manifest.modes if item.id == mode_id), None)
    if matched is None:
        known = ", ".join(item.id for item in manifest.modes)
        raise _tool_input_error(
            "TOOL_MODE_UNKNOWN",
            f"工具 {manifest.id} 不存在模式 {mode_id!r}",
            expected=f"选择以下模式之一：{known}",
            tool_id=manifest.id,
            status_code=422,
        )
    return matched


def _select_command_spec(
    tool_id: str,
    resolved: ResolvedToolMode,
    mode: Literal["preflight", "run", "resume"],
) -> ToolCommandSpec:
    """根据运行阶段选取对应命令段，resume 缺省时直接复用 run。"""
    if mode == "preflight":
        if resolved.preflight is None:
            raise _tool_input_error(
                "TOOL_PREFLIGHT_UNSUPPORTED",
                "当前工具模式未声明只读预检命令",
                expected="在 rdp-tool.toml 中配置预检命令，或直接执行运行",
                tool_id=tool_id,
                status_code=400,
            )
        return resolved.preflight
    if mode == "resume" and resolved.resume is not None:
        return resolved.resume
    return resolved.run


def _template_variables(context: ToolContext, tool_dir: Path) -> dict[str, str]:
    """构造命令模板可用的固定变量映射。"""
    values: dict[str, str] = {
        "tool_dir": str(tool_dir),
        "output_dir": str(context.output_dir),
        "scratch_dir": str(context.scratch_dir),
    }
    if context.input_path is not None:
        values["input_path"] = str(context.input_path)
    for key, val in context.params.items():
        values[f"param.{key}"] = str(val)
    return values


def _expand_token(
    token: str,
    variables: Mapping[str, str],
    tool_id: str,
    param_specs: tuple[ToolParamSpec, ...],
    used_params: set[str],
) -> list[str]:
    """展开单个模板参数；若整项指向 tokens 类型参数则拆分为多个独立 argv 项。"""
    specs = {item.key: item for item in param_specs}
    exact = _PLACEHOLDER_RE.fullmatch(token)
    if exact and exact.group(1).startswith("param."):
        key = exact.group(1).removeprefix("param.")
        if key in specs and specs[key].kind == "tokens":
            raw = variables.get(f"param.{key}")
            if raw is None:
                raise _missing_placeholder(tool_id, exact.group(1))
            used_params.add(key)
            return shlex.split(raw)

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in variables:
            raise _missing_placeholder(tool_id, name)
        if name.startswith("param."):
            used_params.add(name.removeprefix("param."))
        return variables[name]

    rendered = _PLACEHOLDER_RE.sub(replace, token)
    if "\0" in rendered:
        raise _tool_input_error(
            "TOOL_ARGV_INVALID",
            "展开后的命令行包含非法 NUL 字节",
            expected="参数不含控制字符",
            tool_id=tool_id,
            status_code=422,
        )
    return [rendered]


def _append_flag_params(
    argv: list[str],
    param_specs: tuple[ToolParamSpec, ...],
    params: Mapping[str, ParamValue],
    used_params: set[str],
) -> None:
    """把带有 flag/false_flag 且未在模板位置显式引用的已填参数追加到 argv 尾部。"""
    for spec in param_specs:
        if spec.key in used_params or spec.key not in params:
            continue
        value = params[spec.key]
        if spec.kind == "bool":
            _append_bool_flag(argv, spec, value is True)
            continue
        if spec.flag is None:
            continue
        if spec.kind == "tokens":
            tokens = shlex.split(cast(str, value))
            if tokens:
                argv.append(spec.flag)
                argv.extend(tokens)
            continue
        # 非必填数值类参数若默认值即为 0/0.0（例如 limit_rate=0.0 表示不限速），取 0 时省略该 flag。
        if not spec.required and spec.kind in {"int", "float"} and spec.default == 0 and value == 0:
            continue
        text = str(value)
        if text:
            argv.extend((spec.flag, text))


def _append_bool_flag(argv: list[str], spec: ToolParamSpec, enabled: bool) -> None:
    """按布尔参数真假追加正向 flag 或反向 false_flag。"""
    if enabled and spec.flag is not None:
        argv.append(spec.flag)
    elif not enabled and spec.false_flag is not None:
        argv.append(spec.false_flag)


def _missing_placeholder(tool_id: str, placeholder: str) -> InputError:
    """构造占位符缺失诊断。"""
    return _tool_input_error(
        "TOOL_PLACEHOLDER_MISSING",
        f"命令模板引用了未提供的变量 {{{placeholder}}}",
        expected="填写对应必填参数或修正 rdp-tool.toml 命令模板",
        tool_id=tool_id,
        status_code=422,
    )


def _tool_input_error(
    rule: str,
    actual: str,
    *,
    expected: str,
    tool_id: str,
    status_code: int,
) -> InputError:
    """构造工具清单与参数相关的统一五段输入诊断。"""
    diagnostics = (
        Diagnostic(
            level=DiagnosticLevel.ERROR,
            category=DiagnosticCategory.INPUT,
            stage="工具清单",
            source="平台",
            objects=(DiagnosticObject(key="tool_id", value=tool_id),),
            rule=rule,
            actual=actual,
            expected=expected,
            consequence="本次工具请求被拒绝，未启动外部进程",
            next_step="检查工具清单 rdp-tool.toml 或表单参数后重试",
        ),
    )
    if status_code == 404:
        return JobNotFoundError(diagnostics)
    if status_code == 422:
        return JobInputError(diagnostics)
    return InputError(diagnostics)
