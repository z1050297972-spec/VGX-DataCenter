"""宿主侧只读清点、登记范围及配置快照；不从工具预览结果反推出授权路径。"""

import hashlib
import json
import os
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.infra.db.connection import session_scope
from rdp.infra.db.validation import invalid_field
from rdp.jobs.agibot_workflow.report import DepthPolicy, RegisteredSource, SourceScope
from rdp.jobs.conversion._output_storage import select_root
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.datasets._readonly import open_fd
from rdp.jobs.datasets.models import DatasetRow, LinkRow, SourceRow
from rdp.jobs.errors import JobInputError
from rdp.jobs.models import JobRow
from rdp.jobs.navwrite.errors import nav_conflict_error
from rdp.tools.registry import RegisteredTool, load_tool_registry


def canonical(value: Any) -> bytes:
    """生成跨数据库与暂存比较使用的稳定 JSON 字节。"""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _checked(path: Path) -> Path:
    """核对绝对位置和实际位置一致，拒绝链接投影。"""
    if not path.is_absolute() or path.resolve() != path:
        raise nav_conflict_error("ALPHA_PATH", "登记或暂存路径含链接或越界，请重新预览")
    return path


def base(deps: ConversionDependencies, identifier: int, output_root: str | None = None) -> Path:
    """从预览编号定位所选登记根内的工作区；未指定时回查预览作业参数。"""
    if identifier <= 0:
        raise ValueError("预览编号须为正")
    root_name = output_root
    if root_name is None:
        with session_scope(deps.engine, read_only=True) as session:
            row = session.get(JobRow, identifier)
            raw_root = row.parameters.get("output_root") if row is not None else None
            if isinstance(raw_root, str) and raw_root:
                root_name = raw_root
    return _checked(select_root(deps.roots, root_name).path / "暂存/工作流" / str(identifier))


def scope(
    session: Session,
    dataset_id: str,
    deps: ConversionDependencies,
    task_ids: tuple[str, ...] | None = None,
) -> SourceScope:
    """从唯一规范入口解析有存储根归属的 Alpha 输入。"""
    dataset = session.get(DatasetRow, dataset_id)
    if dataset is None or dataset.name != "agibot_world_alpha" or not dataset.canonical_entry_path:
        raise JobInputError(invalid_field("dataset_id", "具有规范入口的 Alpha 数据集").diagnostics)
    wanted = _wanted(task_ids)
    rows = session.scalars(
        select(SourceRow)
        .where(
            SourceRow.entry_path == dataset.canonical_entry_path,
            SourceRow.format.in_(("agibot_native", "archives", "hdf5")),
        )
        .order_by(SourceRow.source_id)
    )
    roots = {r.name: r.path for r in deps.roots}
    sources: list[RegisteredSource] = []
    covered: list[Path] = []
    observed: set[str] = set()
    for row in rows:
        path = Path(row.direct_path)
        if "parameters" in path.parts:
            continue
        root = roots.get(row.storage_root_name or "")
        if root is None or not path.is_relative_to(root) or ".." in path.parts:
            raise JobInputError(invalid_field("source_id", "已登记存储根内的路径").diagnostics)
        target = _projection(path)
        if target is None:
            continue
        covered.append(path)
        for selected in _selected_paths(path, target, wanted):
            display = _projection(_checked(selected))
            if display and len(display.parts) >= 2 and display.parts[0] == "observations":
                observed.add(display.parts[1])
            sources.append(
                RegisteredSource(
                    row.source_id
                    if selected == path
                    else f"{row.source_id}:{selected.relative_to(path)}",
                    row.storage_root_name or "",
                    str(selected.relative_to(root)),
                )
            )
    if wanted - observed:
        raise JobInputError(
            invalid_field("task_ids", f"登记观测中缺少任务 {sorted(wanted - observed)}").diagnostics
        )
    sources.extend(_links(session, dataset.canonical_entry_path, roots, covered))
    if not sources or len({s.source_id for s in sources}) != len(sources):
        raise JobInputError(invalid_field("source_id", "非空且唯一的 Alpha 来源").diagnostics)
    return SourceScope(dataset_id, tuple(sorted(sources, key=lambda source: source.source_id)))


def _wanted(task_ids: tuple[str, ...] | None) -> set[str]:
    """复核调用方的选区，空集合仅代表未指定的全量预览。"""
    wanted = set(task_ids or ())
    if task_ids is not None and (
        not wanted
        or len(wanted) != len(task_ids)
        or any(not i.isascii() or not i.isdecimal() for i in wanted)
    ):
        raise JobInputError(invalid_field("task_ids", "非空且无重复的十进制任务号").diagnostics)
    return wanted


def _links(
    session: Session, entry: str, roots: dict[str, Path], covered: list[Path]
) -> Iterator[RegisteredSource]:
    """仅补入规范入口中已登记、未被数据块覆盖的标注链接。"""
    links = session.scalars(
        select(LinkRow)
        .where(LinkRow.entry_path == entry, LinkRow.name == "task_info")
        .order_by(LinkRow.ordinal)
    )
    for link in links:
        path = Path(link.source_path)
        root = roots.get(link.storage_root_name or "")
        if (
            root is not None
            and path.is_relative_to(root)
            and ".." not in path.parts
            and not any(path.is_relative_to(parent) for parent in covered)
        ):
            yield RegisteredSource(
                "link:task_info",
                link.storage_root_name or "",
                str(_checked(path).relative_to(root)),
            )


def paths(deps: ConversionDependencies, scope: SourceScope) -> dict[str, Path]:
    """还原并检查冻结来源在当前登记根中的路径。"""
    roots = {r.name: r.path for r in deps.roots}
    return {
        s.source_id: _checked(roots[s.storage_root_id] / s.relative_path) for s in scope.sources
    }


def _projection(path: Path) -> Path | None:
    """只在登记路径或其直接子目录内识别工具布局。"""
    parts = path.parts
    indices = [
        i for i, part in enumerate(parts) if part in {"observations", "proprio_stats", "task_info"}
    ]
    if len(indices) == 1:
        return Path(*parts[indices[0] :])
    if len(indices) > 1:
        raise ValueError(f"登记数据块组件不唯一：{path}")
    return Path() if (_checked(path) / "task_info").is_dir() else None


def _selected_paths(path: Path, target: Path, wanted: set[str]) -> Iterator[Path]:
    """宽范围登记仅展开到所选任务；保留全库标注以便同名消歧。"""
    if not wanted or target.parts[:1] == ("task_info",):
        yield path
    elif not target.parts:
        for section in ("task_info", "observations", "proprio_stats"):
            child = path / section
            if child.is_dir():
                yield from _selected_paths(child, Path(section), wanted)
    elif len(target.parts) == 1:
        _checked(path)
        for tid in sorted(wanted):
            if (path / tid).is_dir():
                yield path / tid
        if target.name == "proprio_stats":
            yield from (path / name for name in _names(path) if name.endswith(".tar"))
    elif target.parts[1] in wanted or (
        target.parent == Path("proprio_stats") and path.suffix == ".tar"
    ):
        yield path


def bindings(paths: dict[str, Path]) -> dict[Path, Path]:
    """父子登记只有在两棵树上的相对位置完全一致时才共用父挂载。"""
    mounts: dict[Path, Path] = {}
    candidates: list[tuple[Path, Path]] = []
    for path in paths.values():
        target = _projection(path)
        if target is None:
            raise ValueError(f"登记数据块不能表示为 Alpha 布局：{path}")
        candidates.append((target, path))
    for target, path in sorted(candidates, key=lambda pair: len(pair[0].parts)):
        parent = next((p for p in (target, *target.parents) if p in mounts), None)
        if parent is None:
            mounts[target] = path
        elif mounts[parent] / target.relative_to(parent) != path:
            raise ValueError("登记数据块投影重叠")
    return mounts


def source_roots(deps: ConversionDependencies, source: SourceScope) -> dict[str, Path]:
    """清单只遍历实际挂载树一次，父子登记关系仍由报告中的完整 SourceScope 绑定。"""
    registered = paths(deps, source)
    physical = set(bindings(registered).values())
    result: dict[str, Path] = {}
    for identifier, path in registered.items():
        if path in physical:
            result["source:" + identifier] = path
            physical.remove(path)
    return result


def file_digest(path: Path) -> str:
    """打开普通文件计算摘要，禁止跟随链接；复用 O_NOATIME 并在 NFS 属主映射 EPERM 时回退只读。"""
    fd = open_fd(path, nonblocking=True)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"不是普通文件：{path}")
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_bytes_retry(path: Path) -> bytes:
    """只读普通文件字节，复用底层 O_NOATIME 回退与 NFS 瞬时 EACCES/ESTALE 短退避重试。"""
    fd = open_fd(path, nonblocking=True)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"不是普通文件：{path}")
        return stream.read()


def entries(
    path: Path,
    *,
    prune: Callable[[Path], bool] | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> Iterator[tuple[Path, os.stat_result]]:
    """按确定次序只读枚举普通文件，拒绝特殊节点。"""
    if prune is not None and prune(path):
        return
    attrs = path.lstat()
    if stat.S_ISREG(attrs.st_mode):
        yield path, attrs
        return
    if not stat.S_ISDIR(attrs.st_mode):
        raise ValueError(f"登记源含链接或特殊文件：{path}")
    if checkpoint is not None:
        checkpoint()
    for name in _names(path):
        yield from entries(path / name, prune=prune, checkpoint=checkpoint)


def _names(path: Path) -> list[str]:
    """通过只读目录描述符枚举本层名称；优先 O_NOATIME，仅 EPERM 回退。"""
    fd = open_fd(path, directory=True)
    try:
        with os.scandir(fd) as directory:
            return sorted(entry.name for entry in directory)
    finally:
        os.close(fd)


# 工单 03 规定的完整字节校验范围，单位为字节；配置和计划没有大小上限。
_SMALL_FILE_BYTES = 1024**2
_METADATA_BYTES = 16 * 1024**2


def _content_identity(
    label: str, path: Path, st: os.stat_result, legacy: bool
) -> str | tuple[str, int, int]:
    """新版大文件只绑定大小与纳秒修改时间；旧版冻结仍验证原有完整摘要。"""
    metadata = path.suffix.lower() in {".json", ".jsonl", ".toml"}
    limit = _METADATA_BYTES if metadata else _SMALL_FILE_BYTES
    if legacy or label in {"recipes", "plans"} or st.st_size <= limit:
        return file_digest(path)
    return ("meta", st.st_size, st.st_mtime_ns)


def manifest(
    roots: dict[str, Path],
    dest: Path | None = None,
    *,
    plans_root: Path | None = None,
    legacy: bool = False,
) -> tuple[str, int]:
    """流式计算树的路径、时间及内容身份，可同时独占创建清单。"""
    digest = hashlib.sha256()
    count = 0
    output = None if dest is None else dest.open("xb")
    try:
        for label, root in sorted(roots.items()):
            for path, st in entries(root):
                line = (
                    canonical(
                        [
                            label,
                            str(plans_root if label == "plans" and plans_root else root),
                            str(path.relative_to(root)),
                            st.st_size,
                            st.st_mtime_ns,
                            _content_identity(label, path, st, legacy),
                        ]
                    )
                    + b"\n"
                )
                digest.update(line)
                if output is not None:
                    output.write(line)
                count += 1
    finally:
        if output is not None:
            output.close()
    return digest.hexdigest(), count


@dataclass(frozen=True)
class InputManifest:
    """新版 Alpha 清单分别绑定源元数据及完整的冻结输入。

    Attributes:
        source_sha256: 仅源文件元数据行的摘要，64 位小写十六进制。
        sha256: 全部清单行的摘要，64 位小写十六进制；不代表读过原始文件内容。
        file_count: 清单中的普通文件数，非负整数。
    """

    source_sha256: str
    sha256: str
    file_count: int


@dataclass(frozen=True)
class ManifestScan:
    """把遍历的取消及显示交还给 worker，不让清单依赖作业上下文。

    Attributes:
        checkpoint: 检查取消；取消异常原样传播。
        on_progress: 可选回调，接受已完成的普通文件数（含首次 0）。
    """

    checkpoint: Callable[[], None]
    on_progress: Callable[[int], None] | None = None


# 扫描按 1024 个文件回传计数；目录另查取消，Web 刷新节奏仍由现有 reporter 决定。
_SCAN_BATCH_FILES = 1024


def _skip_observation_depth(root: Path, layout: Path, path: Path) -> bool:
    """仅剪枝工具的原生观测深度目录，不能误跳过任务、同名标注或 RGB 文件。"""
    if path.name != "depth":
        return False
    parts = (layout / path.relative_to(root)).parts
    return (
        len(parts) == 4
        and parts[0] == "observations"
        and all(part.isascii() and part.isdecimal() for part in parts[1:3])
    )


def _input_identity(
    label: str, root: Path, path: Path, attrs: os.stat_result
) -> str | list[str | int]:
    """只给控制转换的冻结件签字节，不能因数据文件恰好小就读取载荷。"""
    if label in {"recipes", "plans"} or (
        label == "prepared" and path.parent == root and path.match("complete-*.json")
    ):
        return file_digest(path)
    return ["meta", attrs.st_size, attrs.st_mtime_ns]


def _source_prune(root: Path, is_source: bool, depth: DepthPolicy) -> Callable[[Path], bool] | None:
    """在登记根上只解析一次工具布局；常规目录和文件不再重复解析。"""
    if not is_source or depth != "remove":
        return None
    layout = _projection(root)
    if layout is None:
        raise ValueError(f"源不属于 Alpha 布局：{root}")
    return partial(_skip_observation_depth, root, layout)


def _input_rows(
    roots: Mapping[str, Path],
    depth: DepthPolicy,
    plans_root: Path | None,
    checkpoint: Callable[[], None] | None,
) -> Iterator[tuple[bool, bytes]]:
    """为两份摘要生成同一批确定顺序的清单行。"""
    for label, root in sorted(roots.items()):
        is_source = label.startswith("source:")
        if not root.is_absolute() or not (is_source or label in {"prepared", "recipes", "plans"}):
            raise ValueError(f"未知或非绝对的清单根：{label}")
        logical = plans_root if label == "plans" and plans_root is not None else root
        prune = _source_prune(root, is_source, depth)
        for path, attrs in entries(root, prune=prune, checkpoint=checkpoint):
            yield (
                is_source,
                canonical(
                    [
                        label,
                        str(logical),
                        str(path.relative_to(root)),
                        attrs.st_size,
                        attrs.st_mtime_ns,
                        _input_identity(label, root, path, attrs),
                    ]
                )
                + b"\n",
            )


def _scan_point(scan: ManifestScan | None, count: int) -> None:
    """在边界传递取消与计数，落库频率由作业上报器控制。"""
    if scan is not None:
        scan.checkpoint()
        if scan.on_progress is not None:
            scan.on_progress(count)


def input_manifest(
    roots: Mapping[str, Path],
    depth: DepthPolicy,
    *,
    dest: Path | None = None,
    plans_root: Path | None = None,
    scan: ManifestScan | None = None,
) -> InputManifest:
    """流式生成新版 Alpha 清单，不读取原始数据文件内容。

    Args:
        roots: 服务端授权的绝对路径；source: 前缀为原始输入，其余仅接受
            prepared、recipes、plans，不使用客户端路径。
        depth: 保留或去除深度；去除时只跳过原生观测布局中数字任务/数字集的 depth 子树，
            不进入该目录扫描，不跳过观测归档、标注、RGB 或本体数据。
        dest: 可选的本作业清单绝对路径，必须尚不存在。
        plans_root: 编辑时计划目录的最终绝对路径，只替换清单行中的逻辑根名。
        scan: 可选取消及进度回调；不预数全树，调用方用现有作业进度上报，无总数时不显示百分比。

    Returns:
        原始输入元数据的独立摘要、全清单摘要与实际文件数。源清单在只给源根和
        同时给冻结件时一致，可用一次封存遍历同时比对规划前的源身份。

    Raises:
        ValueError: 不支持的根名、路径不在受控布局、可参与处理的路径含链接或特殊节点。
        OSError: 文件枚举、元数据读取或写清单失败，包括目标已存在。

    Side Effects:
        原始及解压数据文件只核对路径、大小与纳秒 mtime；不打开数据文件计算内容摘要。
        配置、规则、原生计划和准备完成凭据仍按字节绑定。仅 dest 非空时写当前作业的清单。

    Time Semantics:
        确定次序单遍枚举，不展开成全树列表。先报告扫描开始，再按有界批次报告真实条目数
        并检查取消，目录枚举也有取消检查点。元数据相同的静默换字节不在检测契约中。
        旧报告不得按此规则重算后冒充原有清单版本。
    """
    source_digest = hashlib.sha256()
    digest = hashlib.sha256()
    count = 0
    checkpoint = None if scan is None else scan.checkpoint
    _scan_point(scan, 0)
    with nullcontext() if dest is None else dest.open("xb") as output:
        for count, (is_source, line) in enumerate(
            _input_rows(roots, depth, plans_root, checkpoint), 1
        ):
            digest.update(line)
            if is_source:
                source_digest.update(line)
            if output is not None:
                output.write(line)
            if count % _SCAN_BATCH_FILES == 0:
                _scan_point(scan, count)
    if count % _SCAN_BATCH_FILES:
        _scan_point(scan, count)
    return InputManifest(source_digest.hexdigest(), digest.hexdigest(), count)


def tool(deps: ConversionDependencies) -> RegisteredTool:
    """读登记清单并核对启动器、源码树和输出版本。"""
    tools = load_tool_registry(deps.tools.registry_dir, deps.tools.library_root)
    tool = next((t for t in tools.items if t.name == "agibot2lerobot"), None)
    if (
        tool is None
        or tool.manifest is None
        or tool.status != "可用"
        or not tool.manifest.program.tree_sha256
        or "v2.1" not in tool.manifest.io.output_versions
    ):
        raise nav_conflict_error("ALPHA_TOOL", "当前登记未核准双指纹或 v2.1；请核对工具后重新预览")
    return tool


def recipes(deps: ConversionDependencies, tool: RegisteredTool) -> dict[str, bytes]:
    """读取登记包内的两套型号配置与清洗规则。"""
    if tool.manifest is None:
        raise ValueError("缺工具清单")
    package = deps.tools.registry_dir / tool.name
    result: dict[str, bytes] = {}
    for model, stem in (("AgiBot G1", "agibot_g1"), ("AgiBot G1 灵巧手", "agibot_g1_dexhand")):
        for mapping, suffix in (
            (tool.manifest.models, ".toml"),
            (tool.manifest.cleaning, ".cleaning.toml"),
        ):
            path = _checked(package / mapping[model])
            if not path.is_relative_to(package):
                raise ValueError("配置离开登记包")
            result[stem + suffix] = path.read_bytes()
    return result
