"""worker 每次从索引、挂载与登记包解析运行身份；绝不采用工具配置内的默认数据盘。"""

import hashlib
import re
import tomllib
from collections.abc import Callable
from pathlib import Path

from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import InputError
from rdp.jobs.agibot_g2 import _scope
from rdp.jobs.agibot_g2._io import diagnostic, reader
from rdp.jobs.agibot_g2.evidence import RegisteredSource, ToolIdentity, Workspace
from rdp.jobs.agibot_g2.report import Depth
from rdp.jobs.conversion._output_storage import select_root
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.models import JobRow
from rdp.jobs.registry import StorageUse
from rdp.jobs.storage import check_storage_before_job
from rdp.tools.registry import load_tool_registry

TOOL_NAME = "agibot2lerobot-2026"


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
        rows = _scope.rows(session, dataset_id)
        selected = set(task_keys or ())
        if selected - {_scope.key(relative) for _, relative in rows}:
            raise ValueError("所选任务未登记")
        for row, relative in rows:
            if selected and _scope.key(relative) not in selected:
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
        return _scope.dataset_names(session)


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
