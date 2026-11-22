"""宿主侧只读清点、登记范围及配置快照；不从工具预览结果反推出授权路径。"""

import hashlib
import json
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.infra.db.validation import invalid_field
from rdp.jobs.agibot_workflow.report import RegisteredSource, SourceScope
from rdp.jobs.conversion._output_storage import select_root
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.datasets.models import DatasetRow, SourceRow
from rdp.jobs.errors import JobInputError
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


def base(deps: ConversionDependencies, identifier: int) -> Path:
    """从预览编号定位所选登记根内的工作区。"""
    if identifier <= 0:
        raise ValueError("预览编号须为正")
    return _checked(select_root(deps.roots, None).path / "暂存/工作流" / str(identifier))


def scope(session: Session, dataset_id: str, deps: ConversionDependencies) -> SourceScope:
    """从唯一规范入口解析有存储根归属的 Alpha 输入。"""
    dataset = session.get(DatasetRow, dataset_id)
    if dataset is None or dataset.name != "agibot_world_alpha" or not dataset.canonical_entry_path:
        raise JobInputError(invalid_field("dataset_id", "具有规范入口的 Alpha 数据集").diagnostics)
    rows = session.scalars(
        select(SourceRow)
        .where(SourceRow.entry_path == dataset.canonical_entry_path)
        .order_by(SourceRow.source_id)
    )
    sources: list[RegisteredSource] = []
    for row in rows:
        if row.format not in {"agibot_native", "archives"}:
            continue
        path = Path(row.direct_path)
        root = next(
            (
                r
                for r in deps.roots
                if path.is_relative_to(r.path) and r.name == row.storage_root_name
            ),
            None,
        )
        if root is None or ".." in path.parts:
            raise JobInputError(
                invalid_field("source_id", "唯一已登记的源存储根内路径").diagnostics
            )
        sources.append(RegisteredSource(row.source_id, root.name, str(path.relative_to(root.path))))
    if not sources or len({s.source_id for s in sources}) != len(sources):
        raise JobInputError(invalid_field("source_id", "非空且唯一的 Alpha 来源").diagnostics)
    return SourceScope(dataset_id, tuple(sources))


def paths(deps: ConversionDependencies, scope: SourceScope) -> dict[str, Path]:
    """还原并检查冻结来源在当前登记根中的路径。"""
    roots = {r.name: r.path for r in deps.roots}
    return {
        s.source_id: _checked(roots[s.storage_root_id] / s.relative_path) for s in scope.sources
    }


def bindings(paths: dict[str, Path]) -> dict[Path, Path]:
    """节点在隔离视图中保持工具约定布局。不能为寻找 task_info 向上扫描兄弟。"""
    bindings: dict[Path, Path] = {}
    for path in paths.values():
        parts = path.parts
        indices = [
            i
            for i, part in enumerate(parts)
            if part in {"observations", "proprio_stats", "task_info"}
        ]
        if len(indices) == 1:
            target = Path(*parts[indices[0] :])
        elif not indices and (path / "task_info").is_dir():
            target = Path()
        else:
            raise ValueError(f"登记数据块不能表示为 Alpha 布局：{path}")
        if any(target.is_relative_to(p) or p.is_relative_to(target) for p in bindings):
            raise ValueError("登记数据块投影重叠")
        bindings[target] = path
    return bindings


def file_digest(path: Path) -> str:
    """打开普通文件计算摘要，禁止跟随链接或更新访问时间。"""
    fd = os.open(path, os.O_RDONLY | os.O_NOATIME | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"不是普通文件：{path}")
        return hashlib.file_digest(stream, "sha256").hexdigest()


def entries(path: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """按确定次序只读枚举普通文件，拒绝特殊节点。"""
    attrs = path.lstat()
    if stat.S_ISREG(attrs.st_mode):
        yield path, attrs
        return
    if not stat.S_ISDIR(attrs.st_mode):
        raise ValueError(f"登记源含链接或特殊文件：{path}")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOATIME | os.O_NOFOLLOW)
    try:
        with os.scandir(fd) as directory:
            names = sorted(entry.name for entry in directory)
    finally:
        os.close(fd)
    for name in names:
        yield from entries(path / name)


def manifest(roots: dict[str, Path], dest: Path | None = None) -> tuple[str, int]:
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
                            str(root),
                            str(path.relative_to(root)),
                            st.st_size,
                            st.st_mtime_ns,
                            file_digest(path),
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
