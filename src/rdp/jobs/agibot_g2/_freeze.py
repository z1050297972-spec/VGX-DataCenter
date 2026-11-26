"""冻结与复验共用的身份序列化；原生报告的位置仅由平台的任务/子集联合键派生。"""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from rdp.jobs.agibot_g2._inputs import snapshot
from rdp.jobs.agibot_g2._plans import Native
from rdp.jobs.agibot_g2._runtime import raw, recipe, sources
from rdp.jobs.agibot_g2.evidence import (
    FrozenEvidence,
    PreparedSubset,
    RegisteredSource,
    ToolIdentity,
    Workspace,
)
from rdp.jobs.agibot_g2.report import SubsetPlan
from rdp.jobs.conversion.job import ConversionDependencies

CODEC = TypeAdapter(FrozenEvidence)
# 全量复验时并发读取各子集快照与 PNG 复核图，将 333 子集复验耗时压至十余秒。
_VERIFY_WORKERS = 8


def fingerprint(value: FrozenEvidence) -> str:
    """完整私有信封与公开投影共同签入摘要，唯一排除项为摘要自身。"""
    blank = replace(value, report=value.report.model_copy(update={"digest": "0" * 64}))
    # 旧全量预览未序列化选择器；仅指定任务时才把新增范围字段签入。
    exclude = (
        {"report": {"selected_task_keys"}} if value.report.selected_task_keys is None else None
    )
    return sha256(CODEC.dump_json(blank, exclude=exclude)).hexdigest()


def folder(work: Workspace, task: str, subset: str) -> Path:
    """不同子集即使有同号原集也不共享任何结果路径。"""
    key = sha256(json.dumps([task, subset], ensure_ascii=False).encode()).hexdigest()
    return work.private_root / "reports" / key


def verify_file(dest: Path, subset: PreparedSubset) -> Path:
    """新版 verify 文件按编辑作业隔离，数据库事务发布前旧版本仍可复验。"""
    if subset.revision is not None:
        dest = dest / "edits" / str(subset.revision)
    return dest / "verify.json"


def marker(work: Workspace, root: Path) -> str | None:
    """直接只读输入没有暂存标记，准备输入必须在唯一受管槽内。"""
    if not root.is_relative_to(work.private_root):
        return None
    slot = root.relative_to(work.private_root).parts[0]
    if not slot.startswith("input-"):
        raise ValueError("子集不属于受管准备槽")
    return sha256(raw(work.private_root / slot / "complete.json", 64 * 1024 * 1024)).hexdigest()


def _verify_inventory(
    value: FrozenEvidence, src: tuple[RegisteredSource, ...], task_key: str | None
) -> None:
    """核对登记源集合及快照；单任务执行阶段只扫描该任务关联的登记源，避免重复扫全盘。"""
    if len(value.inventory) != len(src):
        raise ValueError("登记源数量变化")
    scoped_ids: set[str] | None = None
    if task_key is not None:
        matched = [t for t in value.report.tasks if t.task_key == task_key]
        if len(matched) != 1:
            raise ValueError("任务不在冻结报告内")
        scoped_ids = {sid for sub in matched[0].subsets for sid in sub.source_ids}
    for (old, old_files), item in zip(value.inventory, src, strict=True):
        normalized = item if old.logical_path is not None else replace(item, logical_path=None)
        if old != normalized:
            raise ValueError("登记源、解析路径变化")
        if scoped_ids is not None and item.source_id not in scoped_ids:
            continue
        if snapshot(item.resolved_path) != old_files:
            raise ValueError("登记源、解析路径、文件集合、大小或纳秒时间戳变化")


def verify(
    value: FrozenEvidence,
    work: Workspace,
    deps: ConversionDependencies,
    *,
    task_key: str | None = None,
) -> None:
    """不能只验证自述摘要：从当前登记、已准备材料和原始 verify 再构造各集精确投影。"""
    src = sources(value.report.dataset_id, deps, value.report.selected_task_keys)
    if (value.schema, value.report.version, value.report.depth, value.report.preview_id) != (
        "agibot2026.verify/v1",
        "v2.1",
        work.depth,
        str(work.preview_id),
    ):
        raise ValueError("协议、版本、深度或预览号变化")
    _verify_inventory(value, work_src := src, task_key)
    del work_src
    model, tool = recipe(deps)
    if value.tools != tuple((t.task_key, tool) for t in value.report.tasks):
        raise ValueError("工具启动器、源码、规则或配置变化")
    images = _verify_subsets(value, work, tool, task_key)
    sheet_digests = tuple((k, sha256(b).hexdigest()) for k, b in images.items())
    if task_key is None:
        if sheet_digests != value.sheets:
            raise ValueError("复核图变化")
    else:
        saved = dict(value.sheets)
        if any(saved.get(k) != digest for k, digest in sheet_digests):
            raise ValueError("复核图变化")
    if any(
        t.robot_model != model or t.config_digest != tool.config_sha256 or t.depth != work.depth
        for t in value.report.tasks
    ):
        raise ValueError("任务策略或型号变化")


def _verify_one_subset(
    subset: PreparedSubset,
    expected_plan: SubsetPlan,
    work: Workspace,
    tool: ToolIdentity,
) -> dict[str, bytes]:
    """复核单个准备子集的快照、暂存标记、规则副本、原生报告与对应复核图。"""
    dest = folder(work, subset.task_key, subset.relative_dir)
    if (
        snapshot(subset.root) != subset.files
        or marker(work, subset.root) != subset.marker_sha256
        or raw(dest / "rules.toml", 1048576) != tool.rules
    ):
        raise ValueError("准备子集、暂存标记或作业规则副本变化")
    vfile = verify_file(dest, subset)
    if sha256(raw(vfile, 64 * 1024 * 1024)).hexdigest() != subset.verify_sha256:
        raise ValueError("原 verify 字节变化")
    local_images: dict[str, bytes] = {}
    if (
        Native(subset.root, dest, tool, local_images).read(
            vfile, manual=subset.revision is not None
        )
        != expected_plan.episodes
    ):
        raise ValueError("原始报告与冻结计划不一致")
    return local_images


def _verify_subsets(
    value: FrozenEvidence,
    work: Workspace,
    tool: ToolIdentity,
    task_key: str | None,
) -> dict[str, bytes]:
    """确保每份原生报告都与展示的准确任务、子集和计划一一对应。"""
    expected = {(t.task_key, p.relative_dir): p for t in value.report.tasks for p in t.subsets}
    if len(expected) != len(value.subsets) or len(
        {(s.task_key, s.relative_dir) for s in value.subsets}
    ) != len(expected):
        raise ValueError("子集映射不唯一")
    targets = [s for s in value.subsets if task_key is None or s.task_key == task_key]
    images: dict[str, bytes] = {}
    if len(targets) <= 2:
        for s in targets:
            images.update(_verify_one_subset(s, expected[s.task_key, s.relative_dir], work, tool))
        return images
    with ThreadPoolExecutor(max_workers=min(_VERIFY_WORKERS, len(targets))) as pool:
        futures = [
            pool.submit(_verify_one_subset, s, expected[s.task_key, s.relative_dir], work, tool)
            for s in targets
        ]
        for future in futures:
            images.update(future.result())
    return images
