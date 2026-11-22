"""冻结与复验共用的身份序列化；原生报告的位置仅由平台的任务/子集联合键派生。"""

import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from rdp.jobs.agibot_g2._inputs import snapshot
from rdp.jobs.agibot_g2._plans import Native
from rdp.jobs.agibot_g2._runtime import raw, recipe, sources
from rdp.jobs.agibot_g2.evidence import FrozenEvidence, PreparedSubset, ToolIdentity, Workspace
from rdp.jobs.conversion.job import ConversionDependencies

CODEC = TypeAdapter(FrozenEvidence)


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


def verify(value: FrozenEvidence, work: Workspace, deps: ConversionDependencies) -> None:
    """不能只验证自述摘要：从当前登记、已准备材料和原始 verify 再构造各集精确投影。"""
    src = sources(value.report.dataset_id, deps, value.report.selected_task_keys)
    if (value.schema, value.report.version, value.report.depth, value.report.preview_id) != (
        "agibot2026.verify/v1",
        "v2.1",
        work.depth,
        str(work.preview_id),
    ):
        raise ValueError("协议、版本、深度或预览号变化")
    # 历史源只有实际路径与登记身份；仅原先已记录的逻辑坐标参与比较。
    current = tuple(
        (
            s if old.logical_path is not None else replace(s, logical_path=None),
            snapshot(s.resolved_path),
        )
        for (old, _), s in zip(value.inventory, src, strict=True)
    )
    if value.inventory != current:
        raise ValueError("登记源、解析路径、文件集合、大小或纳秒时间戳变化")
    model, tool = recipe(deps)
    images: dict[str, bytes] = {}
    if value.tools != tuple((t.task_key, tool) for t in value.report.tasks):
        raise ValueError("工具启动器、源码、规则或配置变化")
    _verify_subsets(value, work, tool, images)
    if tuple((k, sha256(b).hexdigest()) for k, b in images.items()) != value.sheets:
        raise ValueError("复核图变化")
    if any(
        t.robot_model != model or t.config_digest != tool.config_sha256 or t.depth != work.depth
        for t in value.report.tasks
    ):
        raise ValueError("任务策略或型号变化")


def _verify_subsets(
    value: FrozenEvidence, work: Workspace, tool: ToolIdentity, images: dict[str, bytes]
) -> None:
    """确保每份原生报告都与展示的准确任务、子集和计划一一对应。"""
    expected = {(t.task_key, p.relative_dir): p for t in value.report.tasks for p in t.subsets}
    if len(expected) != len(value.subsets) or len(
        {(s.task_key, s.relative_dir) for s in value.subsets}
    ) != len(expected):
        raise ValueError("子集映射不唯一")
    for s in value.subsets:
        dest = folder(work, s.task_key, s.relative_dir)
        if (
            snapshot(s.root) != s.files
            or marker(work, s.root) != s.marker_sha256
            or raw(dest / "rules.toml", 1048576) != tool.rules
        ):
            raise ValueError("准备子集、暂存标记或作业规则副本变化")
        if sha256(raw(verify_file(dest, s), 64 * 1024 * 1024)).hexdigest() != s.verify_sha256:
            raise ValueError("原 verify 字节变化")
        if (
            Native(s.root, dest, tool, images).read(
                verify_file(dest, s), manual=s.revision is not None
            )
            != expected[s.task_key, s.relative_dir].episodes
        ):
            raise ValueError("原始报告与冻结计划不一致")
