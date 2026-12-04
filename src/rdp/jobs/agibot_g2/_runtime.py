"""G2 运行身份解析、任务坐标映射与受限证据读取（领域层）。

worker 每次从索引、挂载与登记包解析运行身份，遍历时用描述符拒绝目录软链接，
绝不采用工具配置内的默认数据盘。
"""

import hashlib
import json
import os
import re
import stat
import tomllib
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from pathlib import Path, PurePath, PurePosixPath
from typing import BinaryIO

from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    InputError,
)
from rdp.jobs.agibot_g2.evidence import RegisteredSource, ToolIdentity, Workspace
from rdp.jobs.agibot_g2.report import Depth
from rdp.jobs.conversion._check_data import MAX_INFO_BYTES
from rdp.jobs.conversion._output_storage import select_root
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.datasets._readonly import evict_directory_cache, open_fd
from rdp.jobs.datasets.models import DatasetRow, EntryRow, SourceRow
from rdp.jobs.datasets.types import JsonObject, JsonValue
from rdp.jobs.models import JobRow
from rdp.jobs.registry import StorageUse
from rdp.jobs.storage import check_storage_before_job
from rdp.tools.registry import load_tool_registry

TOOL_NAME = "agibot2lerobot-2026"
STORAGE_READ_RULE = "g2.storage_read"


def warm_directory_tree(root: Path) -> None:
    """先驱逐各目录内核页缓存再递归 scandir+lstat，强制全页 NFSv3 READDIRPLUS 预热绿联 NAS 权限缓存。"""
    stack = [root]
    while stack:
        current = stack.pop()
        evict_directory_cache(current)
        with suppress(OSError), os.scandir(current) as entries:
            for entry in entries:
                with suppress(OSError):
                    # 交替 scandir 与 lstat（同 ls -l），防止大目录（>~340 项）在 Linux NFSv3 下退化为普通 READDIR；
                    # lstat 不跟随符号链接，保证只递归真实子目录。
                    if stat.S_ISDIR(entry.stat(follow_symlinks=False).st_mode):
                        stack.append(Path(entry.path))


def diagnostic(actual: str, category: DiagnosticCategory = DiagnosticCategory.INPUT) -> Diagnostic:
    """用统一诊断指出拒绝原因，保留暂存证据且不发布。"""
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=category,
        stage="G2 工作流",
        source="平台",
        objects=(),
        rule="g2.evidence",
        actual=actual,
        expected="登记身份、冻结证据和实物一致",
        consequence="拒绝本次操作",
        next_step="核对登记与原始材料后重新预览",
    )


def storage_diagnostic(actual: str) -> Diagnostic:
    """把存储读失败和源材料不符区分开，不要求用户重跑清洗。"""
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=DiagnosticCategory.EXTERNAL,
        stage="G2 产物检查",
        source="平台",
        objects=(),
        rule=STORAGE_READ_RULE,
        actual=f"NAS 读取失败：{actual}",
        expected="已清洗产物可读",
        consequence="停止本次入库，保留已有暂存",
        next_step="核对 NAS 挂载和访问权限后复验暂存",
    )


@contextmanager
def directory(path: Path) -> Generator[int]:
    """打开已核对归属的目录；扫描的下层仍相对描述符打开。"""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("必须使用规范绝对路径")
    fd = open_fd(path, directory=True)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def reader(path: Path) -> Generator[BinaryIO]:
    """仅从真实普通文件读取；优先 O_NOATIME，仅在 NFS 属主映射触发 EPERM 时回退只读。"""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("必须使用规范绝对路径")
    fd = open_fd(path, nonblocking=True)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("必须使用普通文件")
        yield stream


def obj(value: JsonValue) -> JsonObject:
    """要求 JSON 对象，不将空列表或标量当成缺省字典。"""
    if not isinstance(value, dict):
        raise ValueError("元数据必须是 JSON 对象")
    return value


def metadata(path: Path) -> JsonObject:
    """与平台四层检查使用相同的单文件字节预算。"""
    with reader(path) as stream:
        content = stream.read(MAX_INFO_BYTES + 1)
    if len(content) > MAX_INFO_BYTES:
        raise ValueError("元数据超过预算")
    return obj(json.loads(content))


def task(path: PurePath) -> tuple[str, str]:
    """优先识别唯一的真机任务号，其次识别 simulation 下的任务名。"""
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("任务路径超出登记范围")
    parts = path.parts
    matches = [i for i, p in enumerate(parts) if re.fullmatch(r"task_[0-9]+", p)]
    if not matches and "simulation" in parts:
        i = parts.index("simulation") + 1
        if i < len(parts):
            matches.append(i)
    if len(matches) != 1:
        raise ValueError(f"不能唯一定位源任务：{path}")
    i = matches[0] + 1
    return PurePosixPath(*parts[:i]).as_posix(), PurePosixPath(*parts[i:]).as_posix()


def rows(session: Session, dataset_id: str) -> list[tuple[SourceRow, PurePosixPath | None]]:
    """从唯一规范入口取登记行；旧索引使用登记根文本还原相对坐标。"""
    dataset = session.get(DatasetRow, dataset_id)
    if dataset is None or not dataset.canonical_entry_path:
        raise ValueError("数据集未登记或无唯一规范入口")
    entry = session.get(EntryRow, dataset.canonical_entry_path)
    if entry is None:
        raise ValueError("缺少规范入口")
    roots = sorted(
        map(PurePosixPath, entry.dataset_roots), key=lambda p: len(p.parts), reverse=True
    )
    query = select(SourceRow).where(SourceRow.entry_path == entry.path).order_by(SourceRow.ordinal)
    result: list[tuple[SourceRow, PurePosixPath | None]] = []
    for row in session.scalars(query):
        derived = PurePosixPath(row.derived_entry_path)
        direct = PurePosixPath(row.direct_path)
        if derived.is_relative_to(entry.path):
            relative = derived.relative_to(entry.path)
        else:
            relative = next(
                (direct.relative_to(r) for r in roots if direct.is_relative_to(r)), None
            )
        result.append((row, relative))
    return result


def key(relative: PurePosixPath | None) -> str | None:
    """登记到整棵目录的旧源可能尚无可从 SQLite 确定的任务键，仍允许全量预览。"""
    if relative is not None:
        try:
            return task(relative)[0]
        except ValueError:
            pass
    return None


def dataset_names(session: Session) -> frozenset[str]:
    """读取已登记数据集名称及默认输出目录「转换」下已有任务目录名，用于 G2 拟名防撞名消歧。"""
    names = set(session.scalars(select(DatasetRow.name)))
    for direct in session.scalars(select(SourceRow.direct_path)):
        path = PurePosixPath(direct)
        if len(path.parts) >= 2 and path.parent.name == "转换":
            names.add(path.name)
    return frozenset(names)


def output_subset_dir(relative_dir: str) -> str:
    """去掉归档解压多出的尾部 /data 目录层，让子集直接存放 data/meta/videos。"""
    path = PurePosixPath(relative_dir)
    if len(path.parts) >= 2 and path.name == "data":
        return path.parent.as_posix()
    return path.as_posix()


def output_subset_dirs(relative_dirs: tuple[str, ...]) -> dict[str, str]:
    """为同一任务下全部子集计算无冲突的输出相对目录；若去尾后重名则回退原层级。"""
    flattened = {item: output_subset_dir(item) for item in relative_dirs}
    if len(set(flattened.values())) != len(relative_dirs):
        return {item: item for item in relative_dirs}
    return flattened


def raw(path: Path, limit: int) -> bytes:
    """预算包括最后一个判界字节，原字节用于摘要而不是重新编码的文本。"""
    with reader(path) as fd:
        value = fd.read(limit + 1)
    if len(value) > limit:
        raise ValueError("证据文件超过字节预算")
    return value


def sources(
    dataset_id: str, deps: ConversionDependencies, task_keys: tuple[str, ...] | None = None
) -> tuple[RegisteredSource, ...]:
    """读取唯一规范入口全部源，必须各自可唯一归属登记根。"""
    result: list[RegisteredSource] = []
    with session_scope(deps.engine, read_only=True) as session:
        indexed_rows = rows(session, dataset_id)
        selected = set(task_keys or ())
        if selected - {key(relative) for _, relative in indexed_rows}:
            raise ValueError("所选任务未登记")
        for row, relative in indexed_rows:
            if selected and key(relative) not in selected:
                continue
            path = Path(row.direct_path)
            resolved = path.resolve(strict=True)
            roots = [r for r in deps.roots if resolved.is_relative_to(r.path.resolve())]
            if (
                len(roots) != 1
                or not path.is_absolute()
                or row.storage_root_name not in (None, roots[0].name)
            ):
                raise ValueError("登记源与存储根不匹配")
            result.append(
                RegisteredSource(
                    row.source_id,
                    roots[0].name,
                    path,
                    resolved,
                    Path(relative) if relative is not None else resolved.relative_to(roots[0].path),
                )
            )
    if not result or len({s.source_id for s in result}) != len(result):
        raise ValueError("源集合为空或重复")
    return tuple(result)


def occupied_names(deps: ConversionDependencies) -> frozenset[str]:
    """从只读索引读取已被占用的数据集名称，避免新任务拟名在入库时撞名。"""
    with session_scope(deps.engine, read_only=True) as session:
        return dataset_names(session)


def recipe(deps: ConversionDependencies) -> tuple[str, ToolIdentity]:
    """读取新版登记本体，决不退回旧归档工具或未登记清洗参数。"""
    cfg = deps.tools
    registry = load_tool_registry(cfg.registry_dir, cfg.library_root)
    matches = [item for item in registry.items if item.name == TOOL_NAME and item.status == "可用"]
    if (
        len(matches) != 1
        or not (manifest := matches[0].manifest)
        or not (launcher := matches[0].program_path)
    ):
        raise ValueError("缺少唯一可用的 World 2026 登记")
    tree = matches[0].actual_tree_sha256 or manifest.program.tree_sha256
    if (
        not tree
        or manifest.program.tree != "agibot2026"
        or "v2.1" not in manifest.io.output_versions
    ):
        raise ValueError("登记无 v2.1 或真实源码指纹")
    package = cfg.registry_dir / TOOL_NAME
    configs = [(k, raw(package / v, 1048576)) for k, v in manifest.models.items()]
    valid = [
        (k, c)
        for k, c in configs
        if tomllib.loads(c.decode()).get("robot_type") == "g2a" and k in manifest.cleaning
    ]
    if len(valid) != 1:
        raise ValueError("不能唯一匹配 g2a 配置及登记规则")
    model, config = valid[0]
    rules = raw(package / manifest.cleaning[model], 1048576)
    launch = raw(launcher, 65536)
    match = re.search(rb'^exec (/[^\s]+) -B -m agibot2026 "\$@"$', launch, re.M)
    if not match:
        raise ValueError("登记启动器解释器不可识别")
    return model, ToolIdentity(
        manifest.tool.version,
        launcher,
        hashlib.sha256(launch).hexdigest(),
        Path(match[1].decode()),
        launcher.parent.parent,
        tree,
        config,
        hashlib.sha256(config).hexdigest(),
        rules,
        hashlib.sha256(rules).hexdigest(),
    )


def preview_output_root(deps: ConversionDependencies, preview_id: int) -> str | None:
    """从原预览作业参数读取其暂存所在存储根名；旧记录未填时返回 None。"""
    with session_scope(deps.engine, read_only=True) as session:
        row = session.get(JobRow, preview_id)
        raw_root = row.parameters.get("output_root") if row is not None else None
        return raw_root if isinstance(raw_root, str) and raw_root else None


def workspace(
    deps: ConversionDependencies,
    src: tuple[RegisteredSource, ...],
    key: int,
    depth: Depth,
    checkpoint: Callable[[], None],
) -> Workspace:
    """验证真实挂载许可后才定位暂存；不在源根中建立可写子树。"""
    if deps.storage is None:
        raise InputError((diagnostic("无法唯一确定经挂载检查的可写根"),))
    root = select_root(deps.roots, preview_output_root(deps, key))
    used = {s.storage_root for s in src} | {root.name}
    check_storage_before_job(
        tuple(StorageUse(r.name, r.writable) for r in deps.roots if r.name in used),
        checker=deps.storage,
        checkpoint=checkpoint,
    )
    stage = root.path / "暂存/G2" / str(key)
    readonly = tuple(
        dict.fromkeys(
            (*[r.path for r in deps.roots if not r.writable], *[s.resolved_path for s in src])
        )
    )
    if stage.resolve() != stage or any(
        stage.is_relative_to(r) or r.is_relative_to(stage) for r in readonly
    ):
        raise ValueError("作业暂存不独立")
    return Workspace(key, stage, readonly, depth)
