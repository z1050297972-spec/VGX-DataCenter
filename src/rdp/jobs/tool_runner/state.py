"""工具运行轻量元数据持久化（领域层，ADR 0013）。

每个工具运行作业在 `<state_dir>/tool-runs/<job_id>.json` 保存一份几 KB 的轻量 JSON，
记录实际命令、工具版本/提交号/可执行文件哈希（只记录不阻断）以及暂存发现的产物列表。
Web 进程只读此小文件，不碰存储根，绝不把大报告塞进数据库。
"""

import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
)
from rdp.infra.fs_readonly import read_bytes_limited
from rdp.infra.state import StatePaths

_FROZEN = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
# 单个运行元数据上限 2 MiB，远高于常见几十项任务清单，杜绝异常膨胀。
MAX_RUN_STATE_BYTES = 2 * 1024 * 1024


class ToolTrace(BaseModel):
    """作业启动时自动采集的工具溯源记录（只记录、不阻断，ADR 0012）。

    Attributes:
        tool_id: 清单工具标识。
        name: 工具展示名。
        version: 清单声明的版本文字。
        executable: 实际执行的可执行文件绝对路径。
        git_commit: 若工具目录是 Git 仓库则记录 HEAD 提交号，否则为 None。
        executable_sha256: 可执行文件的实际 SHA-256（小写十六进制），读取失败为 None。
    """

    model_config = _FROZEN
    tool_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    executable: str = Field(min_length=1)
    git_commit: str | None = None
    executable_sha256: str | None = None


class StagedItem(BaseModel):
    """暂存输出目录中发现的一个待入库或已入库产物。

    Attributes:
        relative_name: 相对暂存输出目录的名字（整包登记统一为 `.`，兼容历史多子目录条目）。
        suggested_name: 默认入库数据集名。
        status: pending（待入库）、ingested（已入库）、conflict（重名冲突）、failed（入库失败）。
        dataset_id: 已入库后的永久数据集编号，未入库为 None。
        entry_path: 已入库后的按任务入口相对路径（如 `按任务/xxx`），未入库为 None。
        target_path: 移入正式区后的绝对路径，未入库为 None。
        error: conflict 或 failed 时的中文原因说明。
        subdir_count: 输出根目录内一级可见子目录数量（便于多任务产物概览，不递归扫描）。
        preview_subdirs: 最多前 50 个一级可见子目录名称元组，用于作业详情页展示结构概览。
    """

    model_config = _FROZEN
    relative_name: str = Field(min_length=1)
    suggested_name: str = Field(min_length=1)
    status: Literal["pending", "ingested", "conflict", "failed"] = "pending"
    dataset_id: str | None = None
    entry_path: str | None = None
    target_path: str | None = None
    error: str | None = None
    subdir_count: int = Field(default=0, ge=0)
    preview_subdirs: tuple[str, ...] = ()


class ToolRunState(BaseModel):
    """一次工具运行作业的轻量持久化状态，供 /jobs/{id} 展示命令、入库与续跑入口。

    Attributes:
        job_id: 本次工具运行作业编号。
        run_dir_id: 暂存与本机临时目录的稳定目录编号（续跑时沿用首次运行的编号）。
        tool: 运行时自动记录的工具溯源信息。
        mode_id: 多模式工具本次选择的模式标识；单模式工具为 None。
        mode_label: 多模式工具本次选择的模式展示名；单模式工具为 None。
        argv: 实际传给子进程的完整参数数组。
        command_line: 可直接复制到终端复现的 shell 安全命令字符串。
        input_dataset_id: 输入数据集编号（来自路径输入时为 None）。
        input_source_id: 输入数据块编号（可定位时记录，否则 None）。
        input_path: 实际传给工具的输入绝对路径。
        output_root: 可写存储根名称。
        target_dir: 正式入库相对目录。
        output_format: 登记的产物格式键。
        output_version: 可选解析后的产物格式版本号（如 `2.1`），供无顶层 info.json 时建按格式入口。
        output_layout: 兼容历史状态文件的布局字段。
        ingest_mode: 本次运行选定的完成后登记方式（new_dataset 或 none）。
        staging_dir: 暂存根目录绝对路径（其下 `out/` 传给工具）。
        scratch_dir: 本机高速临时目录绝对路径。
        staging_cleaned: 暂存与临时目录是否已被清理。
        items: 发现的暂存/已入库产物列表。
        updated_at: 最近一次写入状态的 UTC ISO 时刻文本。
    """

    model_config = _FROZEN
    job_id: int = Field(strict=True, ge=1)
    run_dir_id: str = Field(min_length=1)
    tool: ToolTrace
    mode_id: str | None = None
    mode_label: str | None = None
    argv: tuple[str, ...]
    command_line: str
    input_dataset_id: str | None = None
    input_source_id: str | None = None
    input_path: str | None = None
    output_root: str | None = None
    target_dir: str
    output_format: str
    output_version: str | None = None
    output_layout: Literal["single", "multi_subdir"] = "single"
    ingest_mode: Literal["new_dataset", "none"] = "new_dataset"
    staging_dir: str
    scratch_dir: str
    staging_cleaned: bool = False
    items: tuple[StagedItem, ...] = ()
    updated_at: str


def run_state_path(paths: StatePaths, job_id: int) -> Path:
    """计算指定工具作业的轻量状态文件路径。

    Args:
        paths: 平台状态路径布局。
        job_id: 正整数作业编号。

    Returns:
        `<state_dir>/tool-runs/<job_id>.json` 绝对路径。

    Raises:
        无。

    Side Effects:
        无。

    Time Semantics:
        无。
    """
    return paths.tool_runs / f"{job_id}.json"


def read_run_state(paths: StatePaths, job_id: int) -> ToolRunState | None:
    """只读加载工具作业的轻量元数据；尚未生成或非工具作业返回 None。

    Args:
        paths: 平台状态路径布局。
        job_id: 正整数作业编号。

    Returns:
        已解析的 ToolRunState，文件不存在时为 None。

    Raises:
        ExternalError: 文件损坏、超限或读取失败。

    Side Effects:
        无（只读状态目录下单个小 JSON 文件，不碰存储根）。

    Time Semantics:
        同步本地读取，无重试或等待。
    """
    target = run_state_path(paths, job_id)
    try:
        raw = read_bytes_limited(target, max_bytes=MAX_RUN_STATE_BYTES, retry_delays=())
    except FileNotFoundError:
        return None
    except ValueError as error:
        failure = _state_io_error(target, "文件体积超过上限")
        raise failure from error
    except OSError as error:
        failure = _state_io_error(target, "读取")
        raise failure from error
    try:
        return ToolRunState.model_validate_json(raw)
    except ValueError as error:
        failure = _state_io_error(target, "解析 JSON")
        raise failure from error


def write_run_state(paths: StatePaths, state: ToolRunState) -> None:
    """使用同目录临时文件与 Path.replace 原子写入工具运行元数据。

    Args:
        paths: 平台状态路径布局。
        state: 完整的 ToolRunState 快照。

    Returns:
        无。

    Raises:
        ExternalError: 创建目录或写入/替换文件失败。

    Side Effects:
        创建 `<state_dir>/tool-runs/`（如不存在）并原子更新 `<job_id>.json`。

    Time Semantics:
        同步本地原子替换，失败不留下半截 JSON 文件。
    """
    target = run_state_path(paths, state.job_id)
    payload = state.model_dump_json(indent=2) + "\n"
    temp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.tmp-",
            delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(target)
    except OSError as error:
        failure = _state_io_error(target, "写入")
        raise failure from error
    finally:
        if temp_path is not None:
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)


def _state_io_error(path: Path, action: str) -> ExternalError:
    """构造状态文件读写失败诊断。"""
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="工具状态",
                source="平台",
                objects=(DiagnosticObject(key="path", value=str(path)),),
                rule="TOOL_RUN_STATE_IO",
                actual=f"工具运行元数据{action}失败",
                expected="状态目录可读可写且 JSON 合法",
                consequence="无法读取或更新本次工具运行的产物状态",
                next_step="检查状态目录磁盘空间与权限后重试",
            ),
        )
    )
