"""建链和新增数据集的预览构造（worker 领域层，M1-08、ADR 0009）。

只读导航与已登记存储根，返回第 07 张 PreviewBuild；不写导航、不实现 apply。
复用 reading、capture_preview_state、allocation、jsonio、new_provenance；
目标检查使用已批准的 StorageAccessChecker 超时访问能力，不递归扫描真实数据。
"""

from collections.abc import Callable
from pathlib import PurePosixPath

from rdp.infra.db.connection import session_scope
from rdp.jobs.datasets.catalog import DATASET_DIRNAME, REQUIRED_DOCUMENTS
from rdp.jobs.datasets.reading import discover_entries
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.datasets.types import EntryLocation, View
from rdp.jobs.navwrite import _create_plan as plans
from rdp.jobs.navwrite import _create_read as reads
from rdp.jobs.navwrite._field_rules import prepare_collection_value
from rdp.jobs.navwrite.allocation import allocate_dataset_id
from rdp.jobs.navwrite.create_models import DatasetPreviewParameters, LinkPreviewParameters
from rdp.jobs.navwrite.errors import nav_input_error
from rdp.jobs.navwrite.jobs import PreviewBuild
from rdp.jobs.navwrite.jsonio import dump_navigation_json, regenerate_derived_fields
from rdp.jobs.navwrite.models import NavOperation, NavWritePlan, PreviewNotice
from rdp.jobs.navwrite.preview_state import capture_preview_state, verify_preview_state
from rdp.jobs.navwrite.previews import preview_differences
from rdp.jobs.navwrite.provenance import ActorStamp, dump_provenance, new_provenance
from rdp.storage_access.acl import require_dataset_visible, require_path_readable


def build_link_preview(
    dependencies: RescanDependencies,
    parameters: LinkPreviewParameters,
    *,
    checkpoint: Callable[[], None],
    actor_account_id: int | None = None,
) -> PreviewBuild:
    """只读核对目录、存储权限和目标，生成新增软链接及清单更新计划。已登记的同目标链接不重复写入。"""
    if actor_account_id is not None:
        with session_scope(dependencies.engine, read_only=True) as session:
            require_dataset_visible(session, parameters.dataset_id, account_id=actor_account_id)
            require_path_readable(session, parameters.link.target_path, account_id=actor_account_id)
    state = capture_preview_state(
        dependencies.nav_root, (parameters.dataset_id,), None, checkpoint=checkpoint
    )
    paths = {item.path for dataset in state.datasets for item in dataset.entries}
    locations = [
        item for item in discover_entries(dependencies.nav_root).entries if str(item.path) in paths
    ]
    snapshots = [
        reads.snapshot(dependencies.nav_root, item, state, checkpoint) for item in locations
    ]
    if len(snapshots) != 1:
        problem = nav_input_error("NAV_CREATE", "数据集必须有唯一的目录")
        raise problem
    current, raw = snapshots[0]
    destination = dependencies.nav_root / current.location.path / parameters.link.name
    registered = any(
        item.name == parameters.link.name and item.source_path == parameters.link.target_path
        for item in current.links
    )
    noop = (
        reads.present(destination)
        and destination.is_symlink()
        and str(destination.readlink()) == parameters.link.target_path
        and registered
    )
    if reads.present(destination) and not noop:
        problem = nav_input_error(
            "NAV_CREATE", "该位置已有文件或链接。要更新现有链接，请选择“修改存放路径”"
        )
        raise problem
    target = reads.target(
        dependencies,
        parameters.link,
        checkpoint,
        metadata=not noop,
        actor_account_id=actor_account_id,
    )
    planning = plans.Planning(dependencies.nav_root, current)
    if not noop:
        manifest = plans.payload(current, 0)
        planning.link(current.location, parameters.link, target, manifest)
        planning.extend_manifest(manifest, target)
        content = dump_navigation_json(regenerate_derived_fields(manifest, current.location))
        planning.write(
            str(current.location.path / REQUIRED_DOCUMENTS[0]), raw[REQUIRED_DOCUMENTS[0]], content
        )
        if parameters.complete_planned_collection:
            info_payload = plans.payload(current, 1)
            coll = info_payload.get("collection")
            if isinstance(coll, dict) and coll.get("status") == "planned":
                info_payload["collection"] = {**coll, "status": "done"}
                info_bytes = dump_navigation_json(info_payload)
                planning.write(
                    str(current.location.path / REQUIRED_DOCUMENTS[1]),
                    raw[REQUIRED_DOCUMENTS[1]],
                    info_bytes,
                )
                planning.counts.append(
                    plans.FieldChangeCount(
                        file=str(current.location.path / REQUIRED_DOCUMENTS[1]),
                        field="collection.status",
                        count=1,
                    )
                )
                planning.notices.append(
                    PreviewNotice(
                        code="will_complete_planned_collection",
                        message="检测到该数据集处于「计划中」，本次建链将同步把采集状态更新为「已完成」",
                        objects=(("dataset_id", parameters.dataset_id),),
                    )
                )
    verify_preview_state(dependencies.nav_root, state, checkpoint=checkpoint)
    plan = NavWritePlan(
        operation=NavOperation.CREATE_LINK,
        dataset_ids=(parameters.dataset_id,),
        steps=tuple(planning.steps),
        state=state,
    )
    return PreviewBuild(
        plan,
        planning.report(plan, target, noop=noop),
        parameters.model_dump(mode="json"),
    )


def build_dataset_preview(
    dependencies: RescanDependencies,
    parameters: DatasetPreviewParameters,
    set_by: ActorStamp,
    *,
    checkpoint: Callable[[], None],
    actor_account_id: int | None = None,
) -> PreviewBuild:
    """为单个数据集目录预览编号、链接、说明和来源文件。计划中的采集任务可以暂不提供链接。"""
    if actor_account_id is not None and parameters.link is not None:
        with session_scope(dependencies.engine, read_only=True) as session:
            require_path_readable(session, parameters.link.target_path, account_id=actor_account_id)
    location = EntryLocation(
        PurePosixPath(DATASET_DIRNAME, parameters.dataset_name),
        View.DATASET,
        None,
        None,
        parameters.dataset_name,
    )
    destination = dependencies.nav_root / location.path
    if reads.present(destination):
        problem = nav_input_error("NAV_CREATE", "数据集目录下数据集名称已被占用")
        raise problem
    state = capture_preview_state(
        dependencies.nav_root, (), str(location.path), checkpoint=checkpoint
    )
    identifier = allocate_dataset_id(dependencies.nav_root, checkpoint=checkpoint)
    canonical = plans.new_snapshot(location, identifier, parameters.information)
    information = plans.payload(canonical, 1)
    information["data_origin"] = parameters.data_origin
    if parameters.collection is not None:
        # 新建没有历史引用；必须先校验，再写入 collection，避免误放行停用编号。
        prepare_collection_value(
            dependencies.engine,
            information,
            parameters.collection,
            explicit_origin=False,
            rule="NAV_CREATE",
        )
        information["collection"] = parameters.collection.model_dump(mode="json")
    target = (
        reads.target(dependencies, parameters.link, checkpoint, actor_account_id=actor_account_id)
        if parameters.link is not None
        else None
    )
    planning = plans.Planning(dependencies.nav_root, canonical)
    planning.ensure_directory(location.path)
    manifest = plans.payload(canonical, 0)
    if parameters.link is not None and target is not None:
        planning.link(location, parameters.link, target, manifest)
        planning.extend_manifest(manifest, target)
    first = dump_navigation_json(regenerate_derived_fields(manifest, location))
    canonical = plans.with_documents(
        canonical,
        (
            first,
            dump_navigation_json(information),
            dump_navigation_json(plans.payload(canonical, 2)),
        ),
    )
    for document in canonical.documents:
        planning.write(
            str(location.path / document.name),
            None,
            dump_navigation_json(plans.payload(canonical, REQUIRED_DOCUMENTS.index(document.name))),
        )
    provenance = new_provenance(identifier, parameters.dataset_name)
    planning.write(
        str(location.path / "来源.json"), None, dump_navigation_json(dump_provenance(provenance))
    )
    verify_preview_state(dependencies.nav_root, state, checkpoint=checkpoint)
    plan = NavWritePlan(
        operation=NavOperation.CREATE_DATASET,
        dataset_ids=(identifier,),
        steps=tuple(planning.steps),
        state=state,
    )
    report = planning.report(plan, target)
    if parameters.information is not None or parameters.collection is not None:
        # 新入口尚无前像；以原有空骨架展示用户填写的差异，后像直接复用执行计划。
        blank = plans.new_snapshot(location, identifier)
        baseline = dump_navigation_json(plans.payload(blank, 1))
        steps = [
            step
            for step in plan.steps
            if step.op == "write_file" and step.path.endswith("/数据集信息.json")
        ]
        listed, total = preview_differences(
            steps, {step.path: baseline for step in steps}, checkpoint
        )
        report = report.model_copy(update={"listed_changes": listed, "listed_total": total})
    return PreviewBuild(plan, report, parameters.model_dump(mode="json"))
