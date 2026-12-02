"""暂存入库共用的 M1 创建计划适配；只接收 worker 已验证的目标事实。

复用 Planning、编号分配、导航快照与副本规则；尚未改名的目标不能走只接受现存目标的公开读取入口。
下载和转换各自提供身份、14项与血缘，本模块不读取存储、不移动目录。
"""

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import cast

from rdp.jobs.datasets.catalog import REQUIRED_DOCUMENTS
from rdp.jobs.datasets.reading import discover_entries
from rdp.jobs.datasets.types import EntryLocation, JsonObject, ProvenanceState, View
from rdp.jobs.navwrite import _create_plan as plans
from rdp.jobs.navwrite import _create_read as reads
from rdp.jobs.navwrite._create_read import Target
from rdp.jobs.navwrite.allocation import allocate_dataset_id
from rdp.jobs.navwrite.create_details import SourceAddition
from rdp.jobs.navwrite.create_models import INFORMATION_FIELD_NAMES, DatasetPreviewParameters
from rdp.jobs.navwrite.errors import nav_input_error
from rdp.jobs.navwrite.jobs import PreviewBuild
from rdp.jobs.navwrite.jsonio import dump_navigation_json, regenerate_derived_fields
from rdp.jobs.navwrite.models import (
    CheckNote,
    CheckScope,
    NavOperation,
    NavPreview,
    NavWritePlan,
    Step,
    WriteFileStep,
)
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.navwrite.preview_state import capture_preview_state, verify_preview_state
from rdp.jobs.navwrite.provenance import (
    LineageRecord,
    dump_provenance,
    new_provenance,
    read_provenance,
    with_lineage_record,
)


@dataclass(frozen=True)
class CreationFacts:
    """两类入库共同需要的已验证目标、信息与追加血缘。

    Attributes:
        target: 尚未改名的正式位置及已验证格式。
        fields: 按M1名称表填好的14项正文。
        lineage: 来自实际生产作业的追加血缘。
        codebase_version: 产物声明的完整版本字符串。
        check_detail: 本次入库检查的摘要。
        source_output: 转换写数据块编号；False保留既有下载的输出数据集编号契约。
    """

    target: Target
    fields: dict[str, str]
    lineage: LineageRecord
    codebase_version: str
    check_detail: str
    source_output: bool = True


def build_creation(
    dependencies: NavWriteDependencies,
    parameters: DatasetPreviewParameters,
    observation: CreationFacts,
    checkpoint: Callable[[], None],
) -> PreviewBuild:
    """以 M1 唯一规则创建按任务入口、格式副本和血缘，不预先移动数据。"""
    target = observation.target
    name = parameters.dataset_name or ""
    location = EntryLocation(PurePosixPath("按任务", name), View.TASK, None, None, name)
    nav = dependencies.rescan.nav_root
    if (nav / location.path).exists() or (nav / location.path).is_symlink():
        raise nav_input_error("DOWNLOAD_INGEST", "按任务下数据集名称已被占用")
    state = capture_preview_state(nav, (), str(location.path), checkpoint=checkpoint)
    canonical = plans.new_snapshot(location, allocate_dataset_id(nav), parameters.information)
    selected = plans.format_locations(name, parameters.format_entries or ())
    fields = observation.fields
    information = plans.payload(canonical, 1)
    information["data_origin"] = parameters.data_origin
    for field in cast(list[JsonObject], information["fields"]):
        field["value_markdown"] = fields[str(field["name"])]
    link = parameters.link
    if link is None:
        raise nav_input_error("INGEST", "入库必须提供首条链接")
    planning = plans.Planning(nav, canonical)
    planning.ensure_directory(location.path)
    manifest = plans.payload(canonical, 0)
    planning.link(location, link, target, manifest)
    planning.extend_manifest(manifest, target)
    canonical = plans.with_documents(
        canonical,
        (
            dump_navigation_json(regenerate_derived_fields(manifest, location)),
            dump_navigation_json(information),
            dump_navigation_json(plans.payload(canonical, 2)),
        ),
    )
    for index, document in enumerate(canonical.documents):
        planning.write(
            str(location.path / document.name),
            None,
            dump_navigation_json(plans.payload(canonical, index)),
        )
    provenance = with_lineage_record(
        new_provenance(canonical.dataset_id or "", name),
        observation.lineage.model_copy(
            update={
                "outputs": (
                    {
                        "source_id": str(
                            cast(list[JsonObject], manifest["sources"])[0]["source_id"]
                        ),
                        "format": target.format,
                        "codebase_version": observation.codebase_version,
                    }
                    if observation.source_output
                    else {
                        "dataset_id": canonical.dataset_id,
                        "codebase_version": observation.codebase_version,
                    },
                )
            }
        ),
    )
    planning.write(
        str(location.path / "来源.json"), None, dump_navigation_json(dump_provenance(provenance))
    )
    formats = planning.replicas(canonical, (), selected, link, target)
    verify_preview_state(nav, state, checkpoint=checkpoint)
    plan = NavWritePlan(
        operation=NavOperation.CREATE_DATASET,
        dataset_ids=(canonical.dataset_id or "",),
        steps=tuple(planning.steps),
        state=state,
    )
    report = planning.report(plan, target, selected, formats)
    report = report.model_copy(
        update={
            "checks": (
                *report.checks,
                CheckNote(
                    name="入库检查",
                    scope=CheckScope.FULL,
                    detail=observation.check_detail,
                ),
            )
        }
    )
    return PreviewBuild(
        plan,
        report,
        {"input": parameters.model_dump(mode="json"), "fields": cast(JsonObject, fields)},
    )


@dataclass(frozen=True)
class BatchTaskEntry:
    """整批派生数据集中单个已完成任务的子任务身份与数据块目标。

    Attributes:
        task_key: 批次内唯一子任务键（如 G2 任务坐标或 Alpha task_<ID>）。
        display_name: 子任务可读展示名称（通常对应输出子目录名）。
        source_target: 本任务产物目录在存储根上的绝对目标路径与格式版本。
    """

    task_key: str
    display_name: str
    source_target: Target


@dataclass(frozen=True)
class BatchCreationFacts:
    """多任务整批入库到单一派生数据集所需的全部已验证事实。

    Attributes:
        root_target: 整批任务共用输出父目录（单条原始数据软链接所指目录）。
        task: 本次待登记的单任务条目与数据块目标，须位于 root_target 之下。
        fields: 按 M1 名称表填好的 14 项字段正文。
        lineage: 本次任务转换的完整血缘记录；outputs 由本模块填入新数据块编号。
        codebase_version: 产物声明的完整版本字符串（如 v2.1）。
        check_detail: 本次入库检查摘要。
        episodes: 本次任务的 episode 数量，用于多任务追加时累加展示，未知为 None。
        frames: 本次任务的帧数，用于多任务追加时累加展示，未知为 None。
        size_bytes: 本次任务产物的字节数，用于多任务追加时累加展示，未知为 None。
    """

    root_target: Target
    task: BatchTaskEntry
    fields: dict[str, str]
    lineage: LineageRecord
    codebase_version: str
    check_detail: str
    episodes: int | None = None
    frames: int | None = None
    size_bytes: int | None = None


_SIZE_BYTES_RE = re.compile(r"^(\d+)\s+bytes$")
_EPISODES_FRAMES_RE = re.compile(r"^(\d+)\s+episodes\s*/\s*(\d+)\s+frames$")


def _append_batch_source(
    planning: plans.Planning,
    manifest: JsonObject,
    root_target: Target,
    source_target: Target,
) -> str:
    """把单任务产物数据块登记到整批清单中，同时把共用父目录加入 dataset_roots。"""
    if not plans.under(source_target.path, root_target.path):
        raise nav_input_error("INGEST", "任务产物路径必须位于批次共用输出父目录之下")
    roots = cast(list[str], manifest["dataset_roots"])
    if not any(plans.under(root_target.path, value) for value in roots):
        roots.append(root_target.path)
        planning.roots.append(root_target.path)
    sources = cast(list[JsonObject], manifest["sources"])
    existing = next(
        (item for item in sources if item.get("direct_path") == source_target.path), None
    )
    if existing is not None:
        return str(existing["source_id"])
    identifier = "src_" + hashlib.sha256(source_target.path.encode()).hexdigest()[:12]
    if any(item.get("source_id") == identifier for item in sources):
        raise nav_input_error("INGEST", "新数据块 source_id 与已有编号冲突")
    added = SourceAddition(
        source_id=identifier,
        original_path=source_target.path,
        direct_path=source_target.path,
        format=source_target.format or "",
        version=source_target.version,
    )
    sources.append(cast(JsonObject, added.model_dump(mode="json")) | {"source_role": "data"})
    planning.sources.append(added)
    return identifier


def _upsert_subtask(subtasks: JsonObject, task: BatchTaskEntry, source_id: str) -> None:
    """在子任务.json 中新增或更新对应 task_key 的来源引用，并同步 task_count。"""
    tasks = subtasks.get("tasks")
    if not isinstance(tasks, list) or any(not isinstance(item, dict) for item in tasks):
        raise nav_input_error("INGEST", "子任务.json 的 tasks 必须是对象数组")
    items = cast(list[JsonObject], tasks)
    matched = next((item for item in items if item.get("task_key") == task.task_key), None)
    if matched is None:
        items.append(
            {
                "task_key": task.task_key,
                "display_name": task.display_name,
                "sources": [{"source_id": source_id}],
            }
        )
    else:
        refs = matched.get("sources")
        if not isinstance(refs, list):
            raise nav_input_error("INGEST", "已有子任务的 sources 必须是对象数组")
        typed_refs = cast(list[JsonObject], refs)
        if not any(ref.get("source_id") == source_id for ref in typed_refs):
            typed_refs.append({"source_id": source_id})
    subtasks["task_count"] = len(items)


def _accumulate_batch_fields(
    information: JsonObject, observation: BatchCreationFacts
) -> dict[str, str]:
    """多任务追加到同一批次数据集时累加字节数与集/帧计数，并刷新核验日期与缺省元信息。"""
    raw_fields = information.get("fields")
    if not isinstance(raw_fields, list):
        raise nav_input_error("INGEST", "数据集信息.json 缺少有效的 fields 列表")
    by_name: dict[str, JsonObject] = {
        str(item["name"]): item for item in cast(list[JsonObject], raw_fields)
    }
    if observation.size_bytes is not None and "数据大小" in by_name:
        prev_size = str(by_name["数据大小"].get("value_markdown", "")).strip()
        match = _SIZE_BYTES_RE.match(prev_size)
        if match:
            total_size = int(match.group(1)) + observation.size_bytes
            by_name["数据大小"]["value_markdown"] = f"{total_size} bytes"
    scale_name = INFORMATION_FIELD_NAMES[12]
    if (
        observation.episodes is not None
        and observation.frames is not None
        and scale_name in by_name
    ):
        prev_scale = str(by_name[scale_name].get("value_markdown", "")).strip()
        match = _EPISODES_FRAMES_RE.match(prev_scale)
        if match:
            total_ep = int(match.group(1)) + observation.episodes
            total_fr = int(match.group(2)) + observation.frames
            by_name[scale_name]["value_markdown"] = f"{total_ep} episodes / {total_fr} frames"
        elif not prev_scale:
            by_name[scale_name]["value_markdown"] = (
                f"{observation.episodes} episodes / {observation.frames} frames"
            )
    if "信息来源与核验日期" in by_name and observation.fields.get("信息来源与核验日期"):
        by_name["信息来源与核验日期"]["value_markdown"] = observation.fields["信息来源与核验日期"]
    return {name: str(item.get("value_markdown", "")) for name, item in by_name.items()}


def build_batch_creation(
    dependencies: NavWriteDependencies,
    parameters: DatasetPreviewParameters,
    observation: BatchCreationFacts,
    checkpoint: Callable[[], None],
) -> PreviewBuild:
    """为多任务批次的首个入库任务创建唯一派生数据集、共用父目录软链接与首条子任务/血缘。"""
    root_target = observation.root_target
    name = parameters.dataset_name or ""
    location = EntryLocation(PurePosixPath("按任务", name), View.TASK, None, None, name)
    nav = dependencies.rescan.nav_root
    if (nav / location.path).exists() or (nav / location.path).is_symlink():
        raise nav_input_error("DOWNLOAD_INGEST", "按任务下数据集名称已被占用")
    state = capture_preview_state(nav, (), str(location.path), checkpoint=checkpoint)
    dataset_id = allocate_dataset_id(nav)
    canonical = plans.new_snapshot(location, dataset_id, parameters.information)
    selected = plans.format_locations(name, parameters.format_entries or ())
    fields = observation.fields
    information = plans.payload(canonical, 1)
    information["data_origin"] = parameters.data_origin
    for field in cast(list[JsonObject], information["fields"]):
        field["value_markdown"] = fields[str(field["name"])]
    link = parameters.link
    if link is None:
        raise nav_input_error("INGEST", "入库必须提供首条链接")
    planning = plans.Planning(nav, canonical)
    planning.ensure_directory(location.path)
    manifest = plans.payload(canonical, 0)
    planning.link(location, link, root_target, manifest)
    source_id = _append_batch_source(
        planning, manifest, root_target, observation.task.source_target
    )
    subtasks = plans.payload(canonical, 2)
    _upsert_subtask(subtasks, observation.task, source_id)
    canonical = plans.with_documents(
        canonical,
        (
            dump_navigation_json(regenerate_derived_fields(manifest, location)),
            dump_navigation_json(information),
            dump_navigation_json(regenerate_derived_fields(subtasks, location)),
        ),
    )
    for index, document in enumerate(canonical.documents):
        planning.write(
            str(location.path / document.name),
            None,
            dump_navigation_json(plans.payload(canonical, index)),
        )
    provenance = with_lineage_record(
        new_provenance(dataset_id, name),
        observation.lineage.model_copy(
            update={
                "record_id": 1,
                "outputs": (
                    {
                        "source_id": source_id,
                        "format": observation.task.source_target.format,
                        "codebase_version": observation.codebase_version,
                    },
                ),
            }
        ),
    )
    planning.write(
        str(location.path / "来源.json"), None, dump_navigation_json(dump_provenance(provenance))
    )
    formats = planning.replicas(canonical, (), selected, link, root_target)
    verify_preview_state(nav, state, checkpoint=checkpoint)
    plan = NavWritePlan(
        operation=NavOperation.CREATE_DATASET,
        dataset_ids=(dataset_id,),
        steps=tuple(planning.steps),
        state=state,
    )
    report = planning.report(plan, observation.task.source_target, selected, formats)
    report = report.model_copy(
        update={
            "checks": (
                *report.checks,
                CheckNote(
                    name="入库检查",
                    scope=CheckScope.FULL,
                    detail=observation.check_detail,
                ),
            )
        }
    )
    return PreviewBuild(
        plan,
        report,
        {
            "input": parameters.model_dump(mode="json"),
            "fields": cast(JsonObject, fields),
            "batch_source_id": source_id,
            "batch_dataset_id": dataset_id,
            "batch_dataset_name": name,
        },
    )


def _append_batch_provenance(
    planning: plans.Planning,
    entry_path: PurePosixPath,
    batch_dataset_id: str,
    observation: BatchCreationFacts,
    source_id: str,
) -> None:
    """读取现有来源.json 并在末尾追加一条单任务转换血缘记录，不修改既有记录。"""
    prov_read = read_provenance(planning.root / entry_path)
    if prov_read.state is ProvenanceState.INVALID:
        raise nav_input_error("INGEST", f"批次派生数据集来源.json 损坏：{prov_read.reason}")
    base_prov = (
        prov_read.document
        if prov_read.state is ProvenanceState.VALID and prov_read.document is not None
        else new_provenance(batch_dataset_id, entry_path.name)
    )
    next_record_id = max((item.record_id for item in base_prov.lineage), default=0) + 1
    new_prov = with_lineage_record(
        base_prov,
        observation.lineage.model_copy(
            update={
                "record_id": next_record_id,
                "outputs": (
                    {
                        "source_id": source_id,
                        "format": observation.task.source_target.format,
                        "codebase_version": observation.codebase_version,
                    },
                ),
            }
        ),
    )
    planning.write(
        str(entry_path / "来源.json"),
        prov_read.raw,
        dump_navigation_json(dump_provenance(new_prov)),
    )


def build_batch_append(
    dependencies: NavWriteDependencies,
    batch_dataset_id: str,
    parameters: DatasetPreviewParameters,
    observation: BatchCreationFacts,
    checkpoint: Callable[[], None],
) -> PreviewBuild:
    """将同批次后续任务追加到已创建的单一派生数据集，同步更新清单、子任务、血缘与格式副本。"""
    nav = dependencies.rescan.nav_root
    state = capture_preview_state(nav, (batch_dataset_id,), None, checkpoint=checkpoint)
    paths = {item.path for dataset in state.datasets for item in dataset.entries}
    locations = [item for item in discover_entries(nav).entries if str(item.path) in paths]
    snapshots = [reads.snapshot(nav, item, state, checkpoint) for item in locations]
    canonical_entries = [item for item in snapshots if item[0].location.view is View.TASK]
    if len(canonical_entries) != 1:
        raise nav_input_error("INGEST", "批次派生数据集缺少唯一规范入口")
    current, raw = canonical_entries[0]
    root_target = observation.root_target
    link = parameters.link
    if link is None:
        raise nav_input_error("INGEST", "入库必须提供共用父目录链接")
    matched_link = next((item for item in current.links if item.name == link.name), None)
    if matched_link is None or matched_link.source_path != root_target.path:
        raise nav_input_error("INGEST", "批次派生数据集链接目标与本次输出目录不一致")
    planning = plans.Planning(nav, current)
    manifest = plans.payload(current, 0)
    source_id = _append_batch_source(
        planning, manifest, root_target, observation.task.source_target
    )
    information = plans.payload(current, 1)
    updated_fields = _accumulate_batch_fields(information, observation)
    subtasks = plans.payload(current, 2)
    _upsert_subtask(subtasks, observation.task, source_id)
    new_files = (
        dump_navigation_json(regenerate_derived_fields(manifest, current.location)),
        dump_navigation_json(information),
        dump_navigation_json(regenerate_derived_fields(subtasks, current.location)),
    )
    updated = plans.with_documents(current, new_files)
    for name_doc, content in zip(REQUIRED_DOCUMENTS, new_files, strict=True):
        if raw.get(name_doc) != content:
            planning.write(str(current.location.path / name_doc), raw.get(name_doc), content)
    _append_batch_provenance(
        planning, current.location.path, batch_dataset_id, observation, source_id
    )
    existing_replicas = tuple(item for item in snapshots if item[0].location.view is View.FORMAT)
    selected = plans.format_locations(
        current.location.dataset_name, parameters.format_entries or ()
    )
    formats = planning.replicas(updated, existing_replicas, selected, link, root_target)
    verify_preview_state(nav, state, checkpoint=checkpoint)
    plan = NavWritePlan(
        operation=NavOperation.CONSOLIDATE_TASK_DATASETS,
        dataset_ids=(batch_dataset_id,),
        steps=tuple(planning.steps),
        state=state,
    )
    report = planning.report(plan, observation.task.source_target, selected, formats)
    report = report.model_copy(
        update={
            "checks": (
                *report.checks,
                CheckNote(
                    name="入库检查",
                    scope=CheckScope.FULL,
                    detail=observation.check_detail,
                ),
            )
        }
    )
    return PreviewBuild(
        plan,
        report,
        {
            "input": parameters.model_dump(mode="json"),
            "fields": cast(JsonObject, updated_fields),
            "batch_source_id": source_id,
            "batch_dataset_id": batch_dataset_id,
            "batch_dataset_name": current.location.dataset_name,
        },
    )


def with_ingest_date(preview: NavPreview, now: datetime) -> NavPreview:
    """仅刷新14项的实际入库日期，已确认的名称、路径、原作业时间保持不变。"""
    steps: list[Step] = []
    for step in preview.plan.steps:
        if step.op == "write_file" and step.path.endswith("/数据集信息.json"):
            payload = cast(JsonObject, json.loads(step.after_content))
            for field in cast(list[JsonObject], payload["fields"]):
                if field["name"] == "信息来源与核验日期":
                    prefix = str(field["value_markdown"]).rsplit("，", 1)[0]
                    field["value_markdown"] = f"{prefix}，{now.date().isoformat()}"
            content = dump_navigation_json(payload)
            step = WriteFileStep(
                path=step.path,
                before=step.before,
                after=plans.image(content),
                after_content=content.decode(),
            )
        steps.append(step)
    return preview.model_copy(
        update={"plan": preview.plan.model_copy(update={"steps": tuple(steps)})}
    )
