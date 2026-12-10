"""工具运行与暂存管理的 worker 辅助实现（领域层，ADR 0012 / ADR 0013）。

负责：运行时自动记录工具版本/Git提交/实际哈希（只记录不阻断）、输入路径解析、
可写存储根校验、暂存/本机临时目录分配、绿联 NAS NFSv3 安全的暂存产物扫描与清理。
"""

import hashlib
import os
import subprocess
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rdp.infra.config import StorageRootConfig
from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
    InputError,
)
from rdp.infra.state import StatePaths
from rdp.jobs._process_io import run_bounded_command
from rdp.jobs.datasets._readonly import refresh_directory_cache
from rdp.jobs.datasets.reading import discover_entries, read_entry
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.datasets.types import Link, View
from rdp.jobs.errors import JobNotFoundError
from rdp.jobs.navwrite.create_models import validate_entry_name
from rdp.jobs.registry import StorageUse
from rdp.jobs.storage import check_storage_before_job
from rdp.jobs.tool_runner.manifest import DiscoveredTool
from rdp.jobs.tool_runner.state import StagedItem, ToolTrace

# 只读探测 git HEAD 的有界超时（秒），失败静默忽略，绝不阻断运行（ADR 0012）。
_GIT_PROBE_TIMEOUT_S = 2.0
# 计算可执行文件实际 SHA-256 的流式块大小（64 KiB）。
_HASH_CHUNK_BYTES = 65_536
# 暂存子目录前缀，所有工具运行暂存均位于 `<可写存储根>/暂存/工具/<run_dir_id>/`。
TOOL_STAGING_SUBDIR = ("暂存", "工具")
# 作业详情页展示整包产物一级子目录概览的名称条数上限，防大目录膨胀元数据（规范 2.7）。
MAX_PREVIEW_SUBDIRS = 50
# 清理巨型暂存目录时每删除 32 个文件/目录触发一次取消检查点，保证慢速 NFS 下响应延迟 < 1s。
_CLEANUP_CHECKPOINT_STRIDE = 32


@dataclass(frozen=True)
class ResolvedInput:
    """解析后的只读输入路径及可选血缘来源身份。

    Attributes:
        input_path: 传给工具的绝对输入路径；无需本地输入的模式为 None。
        dataset_id: 来自已登记数据集时的永久编号；直接路径或无输入时为 None。
        source_id: 若能定位到对应数据块则为 source_id，否则为 None。
        default_name: 用于单数据集产出时自动推导默认数据集名的基名。
        data_origin: 继承自源数据集的数据来源，直接路径或无输入时默认 `未知`。
    """

    input_path: Path | None
    dataset_id: str | None
    source_id: str | None
    default_name: str
    data_origin: str


def utc_iso(moment: datetime) -> str:
    """把 aware datetime 格式化为来源文件兼容的 UTC 秒级 Z 文本。"""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def collect_tool_trace(tool: DiscoveredTool) -> ToolTrace:
    """运行前自动采集工具版本、Git 提交号与可执行文件实际 SHA-256（只记录不阻断，ADR 0012）。"""
    if tool.manifest is None or tool.executable_path is None:
        raise DefectError()
    git_commit = _probe_git_commit(tool.tool_dir) if tool.tool_dir is not None else None
    digest = _file_sha256(tool.executable_path)
    return ToolTrace(
        tool_id=tool.manifest.id,
        name=tool.manifest.name,
        version=tool.manifest.version,
        executable=str(tool.executable_path),
        git_commit=git_commit,
        executable_sha256=digest,
    )


def resolve_input_source(
    rescan: RescanDependencies,
    *,
    dataset_id: str | None,
    link_name: str | None,
    input_path: str | None,
    checkpoint: object,
    readable_roots: frozenset[str] | None = None,
    writable_roots: frozenset[str] | None = None,
    require_writable_input: bool = False,
) -> ResolvedInput:
    """解析数据集或显式路径输入，并校验对应存储根在线可读（原位修改模式额外核验存储根可写与写权限）。"""
    from collections.abc import Callable
    from typing import cast

    check_fn = cast(Callable[[], None], checkpoint)
    if dataset_id is not None:
        return _resolve_dataset_input(
            rescan,
            dataset_id,
            link_name,
            check_fn,
            readable_roots=readable_roots,
            writable_roots=writable_roots,
            require_writable_input=require_writable_input,
        )
    if input_path is None:
        raise _runner_input_error(
            "TOOL_INPUT_MISSING", "缺少输入数据集或路径", "提供 dataset_id 或 input_path"
        )
    return _resolve_direct_input(
        rescan,
        Path(input_path),
        check_fn,
        readable_roots=readable_roots,
        writable_roots=writable_roots,
        require_writable_input=require_writable_input,
    )


def require_writable_root(
    rescan: RescanDependencies,
    root_name: str,
    checkpoint: object,
    *,
    require_dataset_usage: bool = False,
) -> StorageRootConfig:
    """核验输出存储根已登记、允许写入、符合数据/权重用途边界且当前在线。"""
    from collections.abc import Callable
    from typing import cast

    from rdp.storage_access.models import StorageUsageKind
    from rdp.storage_access.provider import StorageRootProvider

    provider = StorageRootProvider(rescan.engine, fallback_roots=rescan.resolved_roots())
    active_roots = provider.to_config_roots()
    matched = next((item for item in active_roots if item.name == root_name), None)
    if matched is None:
        raise _runner_input_error(
            "TOOL_OUTPUT_ROOT",
            f"输出存储根 {root_name!r} 未登记",
            "选择平台配置中已登记的可写存储根",
        )
    if not matched.writable:
        raise _runner_input_error(
            "TOOL_OUTPUT_ROOT_READONLY",
            f"存储根 {root_name!r} 为只读，不能作为工具输出位置",
            "选择登记为可写的存储根（例如平台区）",
        )
    if require_dataset_usage:
        dyn_root = provider.get(root_name)
        if dyn_root is not None and dyn_root.usage_kind is StorageUsageKind.MODEL_WEIGHTS:
            raise _runner_input_error(
                "TOOL_OUTPUT_ROOT_USAGE",
                f"存储根 {root_name!r} 用途为模型权重（model_weights），不能用于数据集暂存或入库",
                "选择用途为数据集（dataset）或混合（mixed）的可写存储根",
            )
    if rescan.storage is not None:
        check_storage_before_job(
            (StorageUse(matched.name, write=True),),
            checker=rescan.storage,
            checkpoint=cast(Callable[[], None], checkpoint),
        )
    return matched


def prepare_run_dirs(
    root: StorageRootConfig, paths: StatePaths, run_dir_id: str
) -> tuple[Path, Path, Path]:
    """创建同存储根暂存目录（及其 out/ 子目录）与本机高速临时目录。"""
    staging_dir = root.path.joinpath(*TOOL_STAGING_SUBDIR, run_dir_id)
    output_dir = staging_dir / "out"
    scratch_dir = paths.tool_scratch / run_dir_id
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        scratch_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise _runner_external_error(
            "TOOL_WORKDIR_PREPARE",
            f"创建工具暂存或本机临时目录失败：{error}",
            str(staging_dir),
        ) from error
    return staging_dir, output_dir, scratch_dir


def prepare_scratch_only_run_dirs(paths: StatePaths, run_dir_id: str) -> tuple[Path, Path, Path]:
    """为不写输出目录且不入库的只读/原位工具准备本机 tool_scratch 运行目录，无需可写存储根。"""
    staging_dir = paths.tool_scratch / run_dir_id
    output_dir = staging_dir / "out"
    scratch_dir = staging_dir / "tmp"
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        scratch_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise _runner_external_error(
            "TOOL_WORKDIR_PREPARE",
            f"创建本机工具工作区目录失败：{error}",
            str(staging_dir),
        ) from error
    return staging_dir, output_dir, scratch_dir


def scan_staged_items(
    output_dir: Path,
    *,
    layout: str,
    default_single_name: str,
    previous_items: tuple[StagedItem, ...] = (),
) -> tuple[StagedItem, ...]:
    """扫描暂存输出目录并按整包登记为单个产物条目，同时保留先前已入库条目。"""
    # 无论工具输出单目录还是多任务子目录树，一律按整包登记为 1 个新数据集（方式 B），
    # 避免按第一层子目录拆出几十个平级数据集；layout 参数仅保留兼容历史调用签名。
    _ = layout
    prev_by_rel = {item.relative_name: item for item in previous_items}
    preserved = [item for item in previous_items if item.status == "ingested"]
    ingested_names = {item.relative_name for item in preserved}
    refresh_directory_cache(output_dir)
    if not output_dir.is_dir() or "." in ingested_names or not _has_visible_content(output_dir):
        return tuple(preserved)
    existing = prev_by_rel.get(".")
    name = existing.suggested_name if existing is not None else default_single_name
    subdir_count, preview_subdirs = _summarize_subdirs(output_dir)
    return (
        *preserved,
        StagedItem(
            relative_name=".",
            suggested_name=_safe_name(name),
            subdir_count=subdir_count,
            preview_subdirs=preview_subdirs,
        ),
    )


def _summarize_subdirs(output_dir: Path) -> tuple[int, tuple[str, ...]]:
    """只读统计输出目录内一级可见子目录数量与前 N 个名称，不递归扫描媒体文件。"""
    try:
        names = sorted(
            entry.name
            for entry in output_dir.iterdir()
            if not entry.name.startswith(".") and not entry.is_symlink() and entry.is_dir()
        )
    except OSError:
        return 0, ()
    return len(names), tuple(names[:MAX_PREVIEW_SUBDIRS])


def _rmtree_with_checkpoint(target: Path, checkpoint: Callable[[], None]) -> None:
    """不跟随软链接自底向上删除受控暂存目录树，按固定步长响应取消检查点。"""
    checkpoint()
    if not os.path.lexists(target):
        return
    if target.is_symlink() or target.is_file():
        target.unlink(missing_ok=True)
        return
    ops = 0
    for root_str, dirnames, filenames in os.walk(target, topdown=False, followlinks=False):
        checkpoint()
        current_dir = Path(root_str)
        for name in filenames:
            ops += 1
            if ops % _CLEANUP_CHECKPOINT_STRIDE == 0:
                checkpoint()
            with suppress(FileNotFoundError):
                (current_dir / name).unlink()
        for name in dirnames:
            ops += 1
            if ops % _CLEANUP_CHECKPOINT_STRIDE == 0:
                checkpoint()
            sub = current_dir / name
            with suppress(FileNotFoundError):
                if sub.is_symlink():
                    sub.unlink()
                else:
                    sub.rmdir()
    with suppress(FileNotFoundError):
        target.rmdir()


def cleanup_run_dirs(
    root: StorageRootConfig | None,
    paths: StatePaths,
    run_dir_id: str,
    *,
    checkpoint: Callable[[], None] = lambda: None,
) -> None:
    """仅删除受控范围内的暂存目录与本机临时目录，周期响应取消且绝不碰正式数据。"""
    scratch_root = paths.tool_scratch.resolve()
    scratch_dir = (scratch_root / run_dir_id).resolve()
    if scratch_dir.parent != scratch_root:
        raise _runner_input_error(
            "TOOL_CLEANUP_SCOPE", "清理路径越出受控暂存范围", "使用合法作业编号"
        )
    staging_dir: Path | None = None
    if root is not None:
        staging_root = root.path.joinpath(*TOOL_STAGING_SUBDIR).resolve()
        staging_dir = (staging_root / run_dir_id).resolve()
        if staging_dir.parent != staging_root:
            raise _runner_input_error(
                "TOOL_CLEANUP_SCOPE", "清理路径越出受控暂存范围", "使用合法作业编号"
            )
    try:
        if staging_dir is not None and os.path.lexists(staging_dir):
            _rmtree_with_checkpoint(staging_dir, checkpoint)
        if os.path.lexists(scratch_dir):
            _rmtree_with_checkpoint(scratch_dir, checkpoint)
    except OSError as error:
        raise _runner_external_error(
            "TOOL_CLEANUP_IO",
            f"删除工具暂存目录失败：{error}",
            str(staging_dir or scratch_dir),
        ) from error


def remove_if_empty(
    root: StorageRootConfig | None,
    paths: StatePaths,
    run_dir_id: str,
    *,
    checkpoint: Callable[[], None] = lambda: None,
) -> bool:
    """当暂存输出目录已无可见待入库产物时自动清理暂存与本机临时目录。"""
    staging_dir = (
        paths.tool_scratch / run_dir_id
        if root is None
        else root.path.joinpath(*TOOL_STAGING_SUBDIR, run_dir_id)
    )
    output_dir = staging_dir / "out"
    if not output_dir.is_symlink() and output_dir.is_dir() and _has_visible_content(output_dir):
        return False
    cleanup_run_dirs(root, paths, run_dir_id, checkpoint=checkpoint)
    return True


def _resolve_dataset_input(
    rescan: RescanDependencies,
    dataset_id: str,
    link_name: str | None,
    checkpoint: object,
    *,
    readable_roots: frozenset[str] | None = None,
    writable_roots: frozenset[str] | None = None,
    require_writable_input: bool = False,
) -> ResolvedInput:
    """从导航层按任务视图找到 dataset_id 对应的数据路径并校验所在存储根在线与 ACL 权限。"""
    from collections.abc import Callable
    from typing import cast

    check_fn = cast(Callable[[], None], checkpoint)
    active_roots = _active_storage_roots(rescan)
    catalog = discover_entries(rescan.nav_root)
    for location in catalog.entries:
        if location.view is not View.TASK:
            continue
        snapshot = read_entry(rescan.nav_root, location, checkpoint=check_fn)
        if snapshot.dataset_id != dataset_id:
            continue
        link = _pick_link(
            snapshot.links,
            link_name,
            dataset_id,
            active_roots=active_roots,
            readable_roots=readable_roots,
        )
        target = Path(link.source_path)
        _verify_input_path_readable(
            rescan,
            target,
            check_fn,
            active_roots=active_roots,
            readable_roots=readable_roots,
            writable_roots=writable_roots,
            require_writable_input=require_writable_input,
        )
        source = next(
            (item for item in snapshot.sources if item.direct_path == link.source_path),
            None,
        )
        origin = snapshot.data_origin if snapshot.data_origin else "未知"
        return ResolvedInput(
            input_path=target,
            dataset_id=dataset_id,
            source_id=None if source is None else source.source_id,
            default_name=location.dataset_name,
            data_origin=origin,
        )
    raise _runner_input_error(
        "TOOL_DATASET_NOT_FOUND",
        f"导航层中未找到数据集 {dataset_id}",
        "选择已登记且在按任务视图中存在的数据集",
        status_code=404,
    )


def _match_active_root(
    target: Path, active_roots: tuple[StorageRootConfig, ...]
) -> StorageRootConfig | None:
    """按路径层级由深到浅匹配输入路径所属的已登记存储根。"""
    ordered = sorted(active_roots, key=lambda item: len(item.path.parts), reverse=True)
    return next((root for root in ordered if target.is_relative_to(root.path)), None)


def _active_storage_roots(rescan: RescanDependencies) -> tuple[StorageRootConfig, ...]:
    """优先从动态存储根表读取最新配置快照，空表回退静态配置。"""
    from rdp.storage_access.provider import StorageRootProvider

    provider = StorageRootProvider(rescan.engine, fallback_roots=rescan.resolved_roots())
    return provider.to_config_roots()


def _pick_link(
    links: tuple[Link, ...],
    link_name: str | None,
    dataset_id: str,
    *,
    active_roots: tuple[StorageRootConfig, ...] = (),
    readable_roots: frozenset[str] | None = None,
) -> Link:
    """从数据集链接列表中选取指定链接或第一条可读链接；跨根裁剪场景拦截禁访链接。"""
    from rdp.storage_access.acl import storage_access_denied

    if not links:
        raise _runner_input_error(
            "TOOL_DATASET_NO_LINKS",
            f"数据集 {dataset_id} 没有任何数据链接",
            "先为该数据集建链，或改用显式输入路径",
        )
    if link_name is None:
        if readable_roots is None:
            return links[0]
        for candidate in links:
            matched_root = _match_active_root(Path(candidate.source_path), active_roots)
            if matched_root is not None and matched_root.name in readable_roots:
                return candidate
        raise storage_access_denied(
            "当前账号无权读取该数据集的任何可用数据链接",
            stage="工具运行准备",
            objects=(DiagnosticObject(key="dataset_id", value=dataset_id),),
        )
    matched = next((item for item in links if item.name == link_name), None)
    if matched is None:
        raise _runner_input_error(
            "TOOL_LINK_NOT_FOUND",
            f"数据集 {dataset_id} 中不存在链接 {link_name}",
            "选择该数据集现有的链接名",
        )
    if readable_roots is not None:
        matched_root = _match_active_root(Path(matched.source_path), active_roots)
        if matched_root is None or matched_root.name not in readable_roots:
            raise storage_access_denied(
                "当前账号无权访问所选数据链接指向的存储根",
                stage="工具运行准备",
                objects=(DiagnosticObject(key="dataset_id", value=dataset_id),),
            )
    return matched


def _resolve_direct_input(
    rescan: RescanDependencies,
    target: Path,
    checkpoint: object,
    *,
    readable_roots: frozenset[str] | None = None,
    writable_roots: frozenset[str] | None = None,
    require_writable_input: bool = False,
) -> ResolvedInput:
    """验证显式输入路径位于已登记存储根内且具备对应读写权限，拒绝指向导航层。"""
    from collections.abc import Callable
    from typing import cast

    check_fn = cast(Callable[[], None], checkpoint)
    _verify_input_path_readable(
        rescan,
        target,
        check_fn,
        active_roots=_active_storage_roots(rescan),
        readable_roots=readable_roots,
        writable_roots=writable_roots,
        require_writable_input=require_writable_input,
    )
    return ResolvedInput(
        input_path=target,
        dataset_id=None,
        source_id=None,
        default_name=target.stem if target.is_file() else target.name,
        data_origin="未知",
    )


def _verify_input_path_readable(
    rescan: RescanDependencies,
    target: Path,
    checkpoint: object,
    *,
    active_roots: tuple[StorageRootConfig, ...] | None = None,
    readable_roots: frozenset[str] | None = None,
    writable_roots: frozenset[str] | None = None,
    require_writable_input: bool = False,
) -> None:
    """确认输入路径位于已登记且在线的存储根下，并在原位修改模式下强制要求存储根可写及写权限。"""
    from collections.abc import Callable
    from typing import cast

    from rdp.storage_access.acl import storage_access_denied

    roots = _active_storage_roots(rescan) if active_roots is None else active_roots
    matched = _match_active_root(target, roots)
    if matched is None:
        raise _runner_input_error(
            "TOOL_INPUT_OUTSIDE_STORAGE",
            f"输入路径 {target} 不在任何已登记存储根下",
            "选择位于已登记存储根下的数据路径",
        )
    if readable_roots is not None and matched.name not in readable_roots:
        raise storage_access_denied(
            "当前账号无权读取输入数据所在的存储根",
            stage="工具运行准备",
        )
    if require_writable_input:
        if not matched.writable:
            raise _runner_input_error(
                "TOOL_INPUT_ROOT_READONLY",
                f"输入所在存储根 {matched.name!r} 为只读，禁止运行原位修改模式",
                "仅对可写存储根执行原位修复，或改用输出到新目录的转换模式",
            )
        if writable_roots is not None and matched.name not in writable_roots:
            raise storage_access_denied(
                f"原位修改模式需要输入数据所在存储根 {matched.name!r} 的写入权限",
                stage="工具运行准备",
            )
    if rescan.storage is not None:
        check_storage_before_job(
            (StorageUse(matched.name, write=require_writable_input),),
            checker=rescan.storage,
            checkpoint=cast(Callable[[], None], checkpoint),
        )
    # 不在巨型父目录上无条件执行 scandir+lstat 刷新，避免数万同级数据集目录放大 NFS RPC。
    if not os.path.lexists(target) and not target.exists():
        raise _runner_input_error(
            "TOOL_INPUT_MISSING",
            f"输入路径不存在：{target}",
            "确认源数据存在且存储根已正确挂载",
        )


def _has_visible_content(directory: Path) -> bool:
    """判断目录内是否存在至少一个非隐藏条目。"""
    try:
        return any(not entry.name.startswith(".") for entry in directory.iterdir())
    except OSError:
        return False


def _safe_name(raw: str) -> str:
    """将建议数据集名归一化为合法单层导航目录名。"""
    cleaned = raw.strip().replace("/", "_").replace("\0", "")
    while cleaned.startswith("."):
        cleaned = cleaned[1:]
    if not cleaned:
        cleaned = "tool_output"
    try:
        return validate_entry_name(cleaned)
    except ValueError:
        return f"output_{cleaned}"


def _probe_git_commit(tool_dir: Path) -> str | None:
    """尽最大努力读取工具目录的 Git HEAD 提交号，非 Git 仓库或失败返回 None。"""
    if not (tool_dir / ".git").exists():
        return None
    try:
        result = run_bounded_command(
            ("/usr/bin/git", "-C", str(tool_dir), "rev-parse", "HEAD"),
            timeout_s=_GIT_PROBE_TIMEOUT_S,
            max_stdout_bytes=4096,
            max_stderr_bytes=4096,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    commit = result.stdout.decode("utf-8", errors="replace").strip()
    return commit if result.returncode == 0 and commit else None


def _file_sha256(path: Path) -> str | None:
    """尽最大努力计算可执行文件实际 SHA-256（仅用于记录溯源，不阻断运行）。"""
    try:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(_HASH_CHUNK_BYTES):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _runner_input_error(
    rule: str, actual: str, expected: str, *, status_code: int = 400
) -> InputError:
    """构造工具输入校验失败诊断。"""
    diagnostics = (
        Diagnostic(
            level=DiagnosticLevel.ERROR,
            category=DiagnosticCategory.INPUT,
            stage="工具运行准备",
            source="平台",
            objects=(),
            rule=rule,
            actual=actual,
            expected=expected,
            consequence="本次工具作业未执行",
            next_step="检查输入数据集、路径或输出存储根配置后重试",
        ),
    )
    if status_code == 404:
        return JobNotFoundError(diagnostics)
    return InputError(diagnostics)


def _runner_external_error(rule: str, actual: str, target: str) -> ExternalError:
    """构造工具目录准备或清理相关的外部 I/O 诊断。"""
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="工具暂存目录",
                source="平台",
                objects=(DiagnosticObject(key="path", value=target),),
                rule=rule,
                actual=actual,
                expected="目标存储根与状态目录可正常读写",
                consequence="本次目录操作失败",
                next_step="检查存储挂载状态、目录权限和剩余空间后重试",
            ),
        )
    )
