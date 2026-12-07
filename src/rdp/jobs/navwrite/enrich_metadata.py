"""存量与新增数据集元信息自动提取补全作业（worker 写入侧，领域层）。

职责与边界：
- 阶段一（锁外只读）：枚举目标数据集在按任务入口登记的存储目录与数据块，调用 `_dataset_profile`
  有界只读提取客观元数据（`meta/info.json`、`meta/tasks.parquet`、`.download_receipt.json` 等）；
- 阶段二（`NavigationWriter` 跨进程写锁内）：纯内存增量补齐 `数据集信息.json` 中空白的顶层检索字段
  （`robot_model` / `fps` / `data_origin` / `scene` / `tasks` / `subtask_notes`）与 13 项说明
  （严禁触碰第 4 项 `数据大小`），并在存在下载回执且 `来源.json` 尚无下载血缘时补齐血缘，
  同时通过 `generate_format_entry` 同步全部按格式入口副本，经 `nav-journal` 原子落盘并刷新索引。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Self, cast

from pydantic import BaseModel, ConfigDict, model_validator

from rdp.accounts.types import Role
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DefectError, ExternalError
from rdp.jobs._dataset_profile import DatasetProfile, ProfileOptions, extract_dataset_profile
from rdp.jobs._download_receipt import build_download_lineage
from rdp.jobs.dataset_browser.schemas import DatasetId
from rdp.jobs.datasets.catalog import PROVENANCE_DOCUMENT, REQUIRED_DOCUMENTS
from rdp.jobs.datasets.reading import discover_entries, read_entry, scene_values
from rdp.jobs.datasets.types import (
    EntrySnapshot,
    JsonObject,
    JsonValue,
    ProvenanceState,
    View,
)
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite import _create_plan as plans
from rdp.jobs.navwrite.errors import nav_input_error
from rdp.jobs.navwrite.jsonio import dump_navigation_json
from rdp.jobs.navwrite.models import (
    CheckNote,
    CheckScope,
    NavOperation,
    NavPreview,
    NavWritePlan,
    PlanReport,
    PreviewState,
    WriteFileStep,
)
from rdp.jobs.navwrite.pipeline import NavWriteDependencies, run_write_plan
from rdp.jobs.navwrite.preview_state import capture_preview_state
from rdp.jobs.navwrite.provenance import (
    dump_provenance,
    new_provenance,
    read_provenance,
    with_lineage_record,
)
from rdp.jobs.navwrite.replica import generate_format_entry
from rdp.jobs.records import find_job
from rdp.jobs.registry import JobDefinition
from rdp.jobs.types import RecoveryMode
from rdp.storage_access.acl import filter_visible_dataset_ids, require_dataset_visible
from rdp.storage_access.provider import StorageRootProvider

DATASET_ENRICH_METADATA_TYPE = "dataset_enrich_metadata"
DATASET_ENRICH_METADATA_NAME = "自动补全数据集信息"
_RULE = "DATASET_ENRICH_METADATA"


class EnrichMetadataParameters(BaseModel):
    """自动补全数据集元信息作业参数。

    Attributes:
        dataset_id: 单个目标数据集永久编号；与 dataset_ids 互斥，均省略时扫描补全全部可见数据集。
        dataset_ids: 批量目标数据集永久编号元组（最多 500 项，自动去重保序）。
        overwrite: 默认 False（仅无损补齐空白/未知字段，100% 保留已有人工编辑）；
            显式设为 True 时用最新磁盘提取结果刷新可推导字段（第 4 项数据大小与采集信息始终保留）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    dataset_id: DatasetId | None = None
    dataset_ids: tuple[DatasetId, ...] | None = None
    overwrite: bool = False

    @model_validator(mode="after")
    def _validate_scope(self) -> Self:
        if self.dataset_id is not None and self.dataset_ids is not None:
            raise ValueError("dataset_id 与 dataset_ids 不能同时提供")
        if self.dataset_ids is not None:
            if not self.dataset_ids or len(self.dataset_ids) > 500:
                raise ValueError("dataset_ids 非空时需包含 1 至 500 个数据集编号")
            if len(set(self.dataset_ids)) != len(self.dataset_ids):
                raise ValueError("dataset_ids 中不允许包含重复编号")
        return self


def build_enrich_metadata_definition(
    dependencies: NavWriteDependencies | None,
) -> JobDefinition:
    """登记数据集元信息自动补全作业定义。"""
    return JobDefinition(
        DATASET_ENRICH_METADATA_TYPE,
        DATASET_ENRICH_METADATA_NAME,
        EnrichMetadataParameters,
        RecoveryMode.INTERRUPT,
        partial(_execute, dependencies),
        writes_navigation=True,
        submission_role=Role.MEMBER,
    )


def _execute(dependencies: NavWriteDependencies | None, context: ExecutionContext) -> None:
    """锁外提取各数据集磁盘画像，随后经统一导航写入流水线持锁原子补齐并同步副本与索引。"""
    if dependencies is None or not isinstance(context.parameters, EnrichMetadataParameters):
        raise DefectError()
    params = context.parameters
    now = context.clock.now()
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    nav_root = dependencies.rescan.nav_root

    actor_account_id = _resolve_actor_account_id(dependencies, context.job_id)
    target_entries = _collect_target_canonicals(
        dependencies,
        params,
        actor_account_id=actor_account_id,
        checkpoint=context.reporter.check_cancelled,
    )
    stop_roots = _known_storage_root_paths(dependencies)

    profiles: dict[str, DatasetProfile] = {}
    for snap in target_entries:
        context.reporter.check_cancelled()
        ds_id = snap.dataset_id
        if ds_id is None:
            continue
        link_paths = [Path(link.source_path) for link in snap.links if link.source_path]
        if not link_paths:
            link_paths = [Path(root) for root in snap.dataset_roots if root]
        src_tuples = tuple((s.direct_path, s.format, s.version) for s in snap.sources)
        info_payload = snap.documents[1].payload or {}
        sub_payload = snap.documents[2].payload or {}
        profiles[ds_id] = extract_dataset_profile(
            link_paths,
            dataset_name=snap.location.dataset_name,
            now_iso=now_iso,
            options=ProfileOptions(
                display_paths=tuple(str(p) for p in link_paths),
                source_paths=src_tuples,
                existing_info=None if params.overwrite else info_payload,
                existing_subtasks=sub_payload,
                allow_heuristic_origin=True,
                stop_roots=stop_roots,
                checkpoint=context.reporter.check_cancelled,
            ),
        )

    placeholder = _empty_enrich_preview(nav_root, context.job_id, now, params)
    run_write_plan(
        context,
        dependencies,
        placeholder,
        prepare_locked=partial(
            _prepare_locked_enrichment,
            nav_root,
            profiles,
            params.overwrite,
            now_iso,
            context.job_id,
        ),
    )


def _resolve_actor_account_id(deps: NavWriteDependencies, job_id: int) -> int | None:
    with session_scope(deps.rescan.engine, read_only=True) as session:
        record = find_job(session, job_id)
        return record.submitted_by.account_id


def _known_storage_root_paths(deps: NavWriteDependencies) -> tuple[Path, ...]:
    provider = StorageRootProvider(deps.rescan.engine, fallback_roots=deps.rescan.resolved_roots())
    return tuple(item.path for item in provider.to_config_roots())


def _collect_target_canonicals(
    deps: NavWriteDependencies,
    params: EnrichMetadataParameters,
    *,
    actor_account_id: int | None,
    checkpoint: partial[None] | object,
) -> list[EntrySnapshot]:
    """只读扫描按任务入口并按参数范围与账号存储根可见性过滤目标数据集。"""
    from collections.abc import Callable as _Callable

    chk = cast(_Callable[[], None], checkpoint)
    nav_root = deps.rescan.nav_root
    catalog = discover_entries(nav_root)
    by_id: dict[str, EntrySnapshot] = {}
    for loc in catalog.entries:
        if loc.view is not View.TASK:
            continue
        chk()
        snap = read_entry(nav_root, loc, checkpoint=chk)
        if snap.dataset_id and all(doc.payload is not None for doc in snap.documents):
            by_id[snap.dataset_id] = snap

    if params.dataset_id is not None:
        requested = [params.dataset_id]
    elif params.dataset_ids is not None:
        requested = list(params.dataset_ids)
    else:
        requested = sorted(by_id)

    if params.dataset_id is not None and params.dataset_id not in by_id:
        raise nav_input_error(
            _RULE,
            f"导航层不存在数据集：{params.dataset_id}",
            objects=(("dataset_id", params.dataset_id),),
        )

    if actor_account_id is not None:
        with session_scope(deps.rescan.engine, read_only=True) as session:
            if params.dataset_id is not None:
                require_dataset_visible(session, params.dataset_id, account_id=actor_account_id)
                visible_ids = {params.dataset_id}
            else:
                visible_ids = set(
                    filter_visible_dataset_ids(session, requested, account_id=actor_account_id)
                )
    else:
        visible_ids = set(requested)

    return [by_id[ds_id] for ds_id in requested if ds_id in by_id and ds_id in visible_ids]


def _empty_enrich_preview(
    nav_root: Path,
    job_id: int,
    now: datetime,
    params: EnrichMetadataParameters,
) -> NavPreview:
    return NavPreview(
        preview_job_id=job_id,
        created_at=now,
        parameters=params.model_dump(mode="json"),
        plan=NavWritePlan(
            operation=NavOperation.EDIT_DATASET_FIELDS,
            dataset_ids=(),
            steps=(),
            state=PreviewState(nav_root=str(nav_root), datasets=(), new_dataset=None),
        ),
        report=PlanReport(
            file_count=0,
            link_count=0,
            directory_count=0,
            field_counts=(),
            listed_changes=(),
            listed_total=0,
            checks=(),
            notices=(),
        ),
    )


def _prepare_locked_enrichment(
    nav_root: Path,
    profiles: Mapping[str, DatasetProfile],
    overwrite: bool,
    now_iso: str,
    job_id: int,
    preview: NavPreview,
) -> NavPreview:
    """在导航写锁内重读最新本地 JSON、构造无损补全步骤并同步全部按格式副本（零存储根 I/O）。"""
    if not profiles:
        return preview

    all_locations = discover_entries(nav_root).entries
    by_dataset: dict[str, list[tuple[EntrySnapshot, dict[str, bytes]]]] = {}

    for loc in all_locations:
        raw: dict[str, bytes] = {}
        snap = read_entry(nav_root, loc, checkpoint=_noop, raw_documents=raw)
        if snap.dataset_id and snap.dataset_id in profiles:
            by_dataset.setdefault(snap.dataset_id, []).append((snap, raw))

    steps: list[WriteFileStep] = []
    touched_ids: list[str] = []

    for ds_id in sorted(profiles):
        entries = by_dataset.get(ds_id, [])
        canonicals = [(s, r) for s, r in entries if s.location.view is View.TASK]
        if len(canonicals) != 1:
            continue
        canonical, raw_canonical = canonicals[0]
        if any(doc.payload is None for doc in canonical.documents):
            continue
        ds_steps = _build_dataset_enrichment_steps(
            nav_root=nav_root,
            canonical=canonical,
            raw_canonical=raw_canonical,
            format_replicas=[(s, r) for s, r in entries if s.location.view is View.FORMAT],
            profile=profiles[ds_id],
            overwrite=overwrite,
            now_iso=now_iso,
            job_id=job_id,
        )
        if ds_steps:
            touched_ids.append(ds_id)
            steps.extend(ds_steps)

    state = capture_preview_state(
        nav_root,
        tuple(touched_ids),
        None,
        checkpoint=_noop,
    )
    plan = NavWritePlan(
        operation=NavOperation.EDIT_DATASET_FIELDS,
        dataset_ids=tuple(touched_ids),
        steps=tuple(steps),
        state=state,
    )
    report = PlanReport(
        file_count=len(steps),
        link_count=0,
        directory_count=0,
        field_counts=(),
        listed_changes=(),
        listed_total=0,
        checks=(
            CheckNote(
                name="导航层元信息无损补全与副本同步",
                scope=CheckScope.FULL,
                detail="锁内核对最新规范副本，保留第 4 项统计大小与既有标注，并同步更新全部按格式副本",
            ),
        ),
        notices=(),
    )
    return preview.model_copy(update={"plan": plan, "report": report})


def _build_dataset_enrichment_steps(
    *,
    nav_root: Path,
    canonical: EntrySnapshot,
    raw_canonical: Mapping[str, bytes],
    format_replicas: Sequence[tuple[EntrySnapshot, Mapping[str, bytes]]],
    profile: DatasetProfile,
    overwrite: bool,
    now_iso: str,
    job_id: int,
) -> list[WriteFileStep]:
    """构造单个数据集的 `数据集信息.json`、`来源.json` 及全部按格式副本写入步骤。"""
    info_payload = plans.payload(canonical, 1)
    changed = _apply_profile_to_information(info_payload, profile, overwrite=overwrite)

    steps: list[WriteFileStep] = []
    if changed:
        after_info = dump_navigation_json(info_payload)
        before_info = raw_canonical.get("数据集信息.json")
        if before_info != after_info:
            steps.append(
                WriteFileStep(
                    path=str(canonical.location.path / "数据集信息.json"),
                    before=plans.image(before_info),
                    after=plans.image(after_info),
                    after_content=after_info.decode("utf-8"),
                )
            )
            updated_canonical = plans.with_documents(
                canonical,
                (
                    raw_canonical[REQUIRED_DOCUMENTS[0]],
                    after_info,
                    raw_canonical[REQUIRED_DOCUMENTS[2]],
                ),
            )
            for replica_snap, replica_raw in format_replicas:
                if any(doc.payload is None for doc in replica_snap.documents):
                    continue
                generated = generate_format_entry(updated_canonical, replica_snap)
                for gfile in generated.files:
                    before_rep = replica_raw.get(gfile.name)
                    if before_rep != gfile.content:
                        steps.append(
                            WriteFileStep(
                                path=str(replica_snap.location.path / gfile.name),
                                before=plans.image(before_rep),
                                after=plans.image(gfile.content),
                                after_content=gfile.content.decode("utf-8"),
                            )
                        )

    prov_step = _maybe_build_provenance_step(
        nav_root=nav_root,
        canonical=canonical,
        profile=profile,
        now_iso=now_iso,
        job_id=job_id,
    )
    if prov_step is not None:
        steps.append(prov_step)
    return steps


def _apply_profile_to_information(
    info_payload: JsonObject,
    profile: DatasetProfile,
    *,
    overwrite: bool,
) -> bool:
    """将提取到的画像按无损或覆盖策略合并进 `数据集信息.json` 内存对象，返回是否发生实质变更。"""
    top_changed = _apply_top_level_profile(info_payload, profile, overwrite=overwrite)
    fields_changed = _apply_markdown_fields_profile(info_payload, profile, overwrite=overwrite)
    return top_changed or fields_changed


def _apply_top_level_profile(
    info_payload: JsonObject,
    profile: DatasetProfile,
    *,
    overwrite: bool,
) -> bool:
    """合并顶层结构化检索字段与子任务记事本。"""
    changed = False
    cur_robot = info_payload.get("robot_model")
    if (
        profile.robot_model
        and (overwrite or not isinstance(cur_robot, str) or not cur_robot.strip())
        and cur_robot != profile.robot_model
    ):
        info_payload["robot_model"] = profile.robot_model
        changed = True

    cur_fps = info_payload.get("fps")
    if (
        profile.fps is not None
        and (overwrite or type(cur_fps) is not int or cur_fps <= 0)
        and cur_fps != profile.fps
    ):
        info_payload["fps"] = profile.fps
        changed = True

    cur_origin = info_payload.get("data_origin")
    if (
        profile.data_origin != "未知"
        and (overwrite or not isinstance(cur_origin, str) or cur_origin in {"", "未知"})
        and cur_origin != profile.data_origin
    ):
        info_payload["data_origin"] = profile.data_origin
        changed = True

    cur_scenes = list(scene_values(info_payload.get("scene")))
    if profile.scene and (overwrite or not cur_scenes):
        next_scenes: list[JsonValue] = list(profile.scene)
        if info_payload.get("scene") != next_scenes:
            info_payload["scene"] = next_scenes
            changed = True

    raw_tasks = info_payload.get("tasks")
    cur_tasks = (
        [str(x).strip() for x in cast(list[object], raw_tasks) if isinstance(x, str) and x.strip()]
        if isinstance(raw_tasks, list)
        else []
    )
    if profile.tasks and (overwrite or not cur_tasks):
        next_tasks: list[JsonValue] = list(profile.tasks)
        if info_payload.get("tasks") != next_tasks:
            info_payload["tasks"] = next_tasks
            changed = True

    cur_notes = info_payload.get("subtask_notes")
    if (
        profile.subtask_notes
        and (overwrite or not isinstance(cur_notes, str) or not cur_notes.strip())
        and cur_notes != profile.subtask_notes
    ):
        info_payload["subtask_notes"] = profile.subtask_notes
        changed = True
    return changed


def _apply_markdown_fields_profile(
    info_payload: JsonObject,
    profile: DatasetProfile,
    *,
    overwrite: bool,
) -> bool:
    """合并 14 项列表中的 13 项非大小 Markdown 说明（永久跳过第 4 项数据大小）。"""
    changed = False
    raw_fields = info_payload.get("fields")
    if not isinstance(raw_fields, list):
        return False
    for item in cast(list[object], raw_fields):
        if not isinstance(item, dict):
            continue
        fmap = cast(JsonObject, item)
        num = fmap.get("number")
        fname = fmap.get("name")
        if num == 4 or fname == "数据大小" or not isinstance(fname, str):
            continue
        inferred_md = profile.fields.get(fname, "")
        if not inferred_md:
            continue
        cur_md = fmap.get("value_markdown")
        if (
            overwrite or not isinstance(cur_md, str) or not cur_md.strip()
        ) and cur_md != inferred_md:
            fmap["value_markdown"] = inferred_md
            changed = True
    return changed


def _maybe_build_provenance_step(
    *,
    nav_root: Path,
    canonical: EntrySnapshot,
    profile: DatasetProfile,
    now_iso: str,
    job_id: int,
) -> WriteFileStep | None:
    """若磁盘存在 `.download_receipt.json` 且 `来源.json` 尚未记录下载血缘，则无损追加一条下载记录。"""
    if profile.receipt is None or canonical.dataset_id is None:
        return None
    prov_rel = str(canonical.location.path / PROVENANCE_DOCUMENT)
    entry_dir = nav_root / canonical.location.path
    try:
        prov_read = read_provenance(entry_dir)
    except ExternalError:
        return None
    if prov_read.state is ProvenanceState.INVALID:
        return None

    before_bytes = prov_read.raw
    base = (
        prov_read.document
        if prov_read.document is not None
        else new_provenance(canonical.dataset_id, canonical.location.dataset_name)
    )
    if any(rec.kind == "下载" for rec in base.lineage):
        return None

    next_id = max((rec.record_id for rec in base.lineage), default=0) + 1
    dl_record = build_download_lineage(
        profile.receipt,
        codebase_version=profile.codebase_version,
        now_iso=now_iso,
        job_id=job_id,
    ).model_copy(
        update={
            "record_id": next_id,
            "outputs": (
                {
                    "dataset_id": canonical.dataset_id,
                    "codebase_version": profile.codebase_version,
                },
            ),
        }
    )
    updated_prov = with_lineage_record(base, dl_record)
    after_bytes = dump_navigation_json(dump_provenance(updated_prov))
    if before_bytes == after_bytes:
        return None
    return WriteFileStep(
        path=prov_rel,
        before=plans.image(before_bytes),
        after=plans.image(after_bytes),
        after_content=after_bytes.decode("utf-8"),
    )


def _noop() -> None:
    """持写锁保护段内的空检查点。"""
