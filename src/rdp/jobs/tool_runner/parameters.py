"""极简工具作业的参数契约（领域层，ADR 0013）。

不依赖文件系统或导航写锁；所有参数模型均拒绝未知字段、隐藏校验回显且不含秘密字段。
"""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rdp.infra.ids import JOB_TYPE_KEY_PATTERN
from rdp.jobs.dataset_browser.schemas import DatasetId
from rdp.jobs.navwrite.create_models import EntryName
from rdp.jobs.tool_runner.manifest import (
    PARAM_KEY_PATTERN,
    TOOL_ID_PATTERN,
    IngestMode,
    ParamValue,
)

# 五个通用作业类型键，新增任何独立工具都不需要增删作业类型。
TOOL_PREFLIGHT_TYPE = "tool_preflight"
TOOL_PREFLIGHT_NAME = "工具预检"
TOOL_RUN_TYPE = "tool_run"
TOOL_RUN_NAME = "运行工具"
TOOL_RUN_GPU_TYPE = "tool_run_gpu"
TOOL_RUN_GPU_NAME = "运行工具（GPU）"
TOOL_INGEST_TYPE = "tool_ingest"
TOOL_INGEST_NAME = "工具产物入库"
TOOL_CLEANUP_TYPE = "tool_cleanup"
TOOL_CLEANUP_NAME = "清理工具暂存"
TOOL_STREAM_JOB_TYPES = frozenset({TOOL_PREFLIGHT_TYPE, TOOL_RUN_TYPE, TOOL_RUN_GPU_TYPE})

_FROZEN = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
_PATH_PATTERN = r"^/[^\x00]*$"


class _ToolParamModel(BaseModel):
    """工具参数公共基类，拒绝未知字段并隐藏异常回显。"""

    model_config = _FROZEN


class ToolPreflightParameters(_ToolParamModel):
    """只读预检作业参数，仅执行工具自带的只读检查命令并流式输出。

    Attributes:
        tool_id: 目标工具标识。
        mode: 可选多模式工具的子命令模式标识；None 时取工具默认模式。
        dataset_id: 可选输入数据集永久编号；与 input_path 二选一。
        link_name: 可选数据集内链接名；留空时默认取第一条链接。
        input_path: 可选绝对输入路径（须位于已登记存储根内）；与 dataset_id 二选一。
        params: 传给工具清单 params 的无秘密键值映射。
    """

    tool_id: str = Field(pattern=TOOL_ID_PATTERN)
    mode: str | None = Field(default=None, pattern=PARAM_KEY_PATTERN)
    dataset_id: DatasetId | None = None
    link_name: EntryName | None = None
    input_path: str | None = Field(
        default=None, min_length=1, max_length=2048, pattern=_PATH_PATTERN
    )
    params: dict[str, ParamValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_input_source(self) -> Self:
        """核对输入来源互斥且至少指定一项，参数键合法。

        Args:
            无。

        Returns:
            校验通过的预检参数。

        Raises:
            ValueError: 同时提供或同时省略 dataset_id 与 input_path，或参数键非法。

        Side Effects:
            无。

        Time Semantics:
            同步纯校验。
        """
        _validate_source_pair(self.dataset_id, self.input_path, self.link_name)
        _validate_param_keys(self.params)
        return self


class ToolRunParameters(_ToolParamModel):
    """运行独立工具并可选整包自动入库的参数。

    Attributes:
        tool_id: 目标工具标识。
        mode: 可选多模式工具的子命令模式标识；None 时取工具默认模式。
        dataset_id: 可选输入数据集永久编号；与 input_path 二选一。
        link_name: 可选数据集内链接名；留空默认取第一条链接。
        input_path: 可选绝对输入路径（须位于已登记存储根内）；与 dataset_id 二选一。
        params: 传给工具的参数键值映射。
        output_root: 已登记可写存储根名称，暂存与正式落盘均在该根内完成。
        target_dir: 正式入库相对目录（位于 output_root 下，禁止进入暂存/），默认 `转换`。
        dataset_name: 整包登记为 1 个新数据集时的可选名称；留空时自动派生。
        ingest_mode: 退出码为 0 后的登记方式：new_dataset（整包新建 1 个数据集）或 none（仅输出不改列表）；None 时兼容 auto_ingest。
        auto_ingest: 兼容历史作业记录的自动入库布尔开关，未显式指定 ingest_mode 时生效。
        resume_from_job_id: 可选原运行作业编号；指定时复用其暂存与临时目录原地续跑。
    """

    tool_id: str = Field(pattern=TOOL_ID_PATTERN)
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
    auto_ingest: bool = True
    modifies_input: bool = False
    gpu_count: int | None = Field(default=None, strict=True, ge=1, le=8)
    resume_from_job_id: int | None = Field(default=None, strict=True, ge=1)

    @model_validator(mode="after")
    def validate_run_inputs(self) -> Self:
        """核对输入来源、相对目标目录及参数键合法性。

        Args:
            无。

        Returns:
            校验通过的运行参数。

        Raises:
            ValueError: 输入来源不互斥、target_dir 越界/指向暂存，或参数键非法。

        Side Effects:
            无。

        Time Semantics:
            同步纯校验。
        """
        _validate_source_pair(self.dataset_id, self.input_path, self.link_name)
        _validate_param_keys(self.params)
        validate_relative_target_dir(self.target_dir)
        return self


class ToolIngestItem(_ToolParamModel):
    """手动/部分入库时选中并可选改名的一项暂存产物。

    Attributes:
        relative_name: 暂存输出目录中的条目名（单数据集固定 `.`，多子目录为子目录名）。
        dataset_name: 可选目标数据集名覆盖（用于解决重名冲突）；None 使用建议名。
    """

    relative_name: str = Field(min_length=1, max_length=256)
    dataset_name: EntryName | None = None


class ToolIngestParameters(_ToolParamModel):
    """将已完成或部分完成的工具暂存产物入库的参数。

    Attributes:
        run_job_id: 对应工具运行作业编号。
        items: 指定要入库的暂存项元组；为空表示入库全部尚未入库的暂存项。
        target_dir: 可选目标相对目录覆盖；None 沿用运行作业提交时的 target_dir。
    """

    run_job_id: int = Field(strict=True, ge=1)
    items: tuple[ToolIngestItem, ...] = ()
    target_dir: str | None = Field(default=None, min_length=1, max_length=512)

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        """核对可选覆盖目标目录与条目不重复。

        Args:
            无。

        Returns:
            校验通过的入库参数。

        Raises:
            ValueError: target_dir 不合法或 items 中 relative_name 重复。

        Side Effects:
            无。

        Time Semantics:
            同步纯校验。
        """
        if self.target_dir is not None:
            validate_relative_target_dir(self.target_dir)
        names = [item.relative_name for item in self.items]
        if len(names) != len(set(names)):
            raise ValueError("不能重复选择同一个暂存项")
        return self


class ToolCleanupParameters(_ToolParamModel):
    """清理一次工具运行留下的暂存与本机临时目录的参数。

    Attributes:
        run_job_id: 对应工具运行作业编号。
    """

    run_job_id: int = Field(strict=True, ge=1)


def validate_relative_target_dir(target_dir: str) -> tuple[str, ...]:
    """校验正式输出相对目录：不含绝对前缀、..、空段、NUL，且不得落入 `暂存/`。

    Args:
        target_dir: 相对目标目录文本，使用 `/` 分隔。

    Returns:
        校验通过的各级路径分量元组。

    Raises:
        ValueError: 路径为空、绝对路径、含 `..`、反斜杠、NUL 或首段为 `暂存`。

    Side Effects:
        无。

    Time Semantics:
        同步纯校验。
    """
    if "\0" in target_dir or "\\" in target_dir or target_dir.startswith("/"):
        raise ValueError("target_dir 必须是使用 / 分隔的相对路径")
    parts = tuple(part for part in target_dir.split("/") if part)
    if not parts or any(part in {".", ".."} or part.startswith(".") for part in parts):
        raise ValueError("target_dir 不能包含 .、.. 或隐藏目录分量")
    if parts[0] == "暂存":
        raise ValueError("正式输出目录不能放在 暂存/ 内")
    return parts


def _validate_source_pair(
    dataset_id: str | None, input_path: str | None, link_name: str | None
) -> None:
    """确认 dataset_id 与 input_path 互斥（无需本地输入的工具模式允许同时留空）。"""
    if dataset_id is not None and input_path is not None:
        raise ValueError("dataset_id 与 input_path 不能同时填写")
    if link_name is not None and dataset_id is None:
        raise ValueError("仅选择数据集时才能指定 link_name")
    if input_path is not None and ".." in input_path.split("/"):
        raise ValueError("input_path 不能包含 .. 分量")


def _validate_param_keys(params: dict[str, ParamValue]) -> None:
    """检查参数键形状并拒绝明显秘密键名进入持久化作业参数。"""
    import re

    for key in params:
        if re.fullmatch(PARAM_KEY_PATTERN, key) is None:
            raise ValueError(f"参数键 {key!r} 格式不合法")
