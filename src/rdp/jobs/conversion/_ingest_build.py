"""转换身份适配到共用 M1 创建计划；血缘只使用实际转换回执和原作业时间。"""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import cast

from rdp.jobs.conversion._ingest_read import Conversion, staging_relative
from rdp.jobs.conversion._output_storage import default_dataset_name
from rdp.jobs.conversion.check_models import CheckReport
from rdp.jobs.conversion.ingest_models import ConversionIngestParameters
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.downloads._ingest_access import access
from rdp.jobs.downloads._ingest_information import metadata_fields
from rdp.jobs.downloads.plan import _target_parts  # pyright: ignore[reportPrivateUsage] # 理由：工单要求沿用M2同根目标路径规则。
from rdp.jobs.navwrite import _create_plan as plans
from rdp.jobs.navwrite import _ingest_creation as shared
from rdp.jobs.navwrite._create_read import Target
from rdp.jobs.navwrite.create_models import (
    DatasetInformation,
    DatasetPreviewParameters,
    FirstLink,
    FormatEntrySelection,
    validate_entry_name,
)
from rdp.jobs.navwrite.errors import nav_input_error
from rdp.jobs.navwrite.jobs import PreviewBuild
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.navwrite.provenance import ActorStamp, LineageRecord


@dataclass(frozen=True)
class BatchTarget:
    """多任务 AgiBot 批次共用单一派生数据集的上下文。

    Attributes:
        preview_id: 所属批次预览作业正编号，用于多轮转换撞名消歧与批次追溯。
        task_key: 本次任务在子任务清单中的唯一键。
        task_display_name: 本次任务的可读展示名称。
        existing_dataset_id: 同批次此前已建好的派生数据集永久编号；首个入库任务为 None。
    """

    preview_id: int
    task_key: str
    task_display_name: str
    existing_dataset_id: str | None = None


def lineage(value: Conversion, facts: JsonObject, stamp: ActorStamp) -> LineageRecord:
    """完整配置与工具指纹取实际回执；列表参数沿用M2的JSON文本编码。"""
    receipt = cast(JsonObject, facts["receipt"])
    tool = cast(JsonObject, receipt["tool"])
    config = cast(JsonObject, receipt["configuration"])
    report = CheckReport.model_validate(facts["report"])
    record = value.record
    return LineageRecord(
        record_id=1,
        kind="转换",
        status="完整",
        note=None,
        inputs=tuple(
            {"dataset_id": str(item["dataset_id"]), "source_id": str(item["source_id"])}
            for item in cast(list[JsonObject], receipt["inputs"])
        ),
        outputs=(),
        tool={
            key: cast(str | None, tool.get(source))
            for key, source in (
                ("name", "name"),
                ("version", "version"),
                ("commit", "source_commit"),
                ("binary_sha256", "binary_sha256"),
            )
        },
        config={
            "path": str(config["filename"]),
            "sha256": str(config["sha256"]),
            "text": str(config["content"]),
        },
        robot_profile=None,
        parameters={
            **{
                key: json.dumps(item, ensure_ascii=False)
                if isinstance(item, (list, dict))
                else cast(str | int | float | bool | None, item)
                for key, item in record.parameters.items()
            },
            **_cleaning_parameters(receipt),
            **(
                {"workflow": json.dumps(receipt["workflow"], ensure_ascii=False)}
                if "workflow" in receipt
                else {}
            ),
            **({"g2": json.dumps(receipt["g2"], ensure_ascii=False)} if "g2" in receipt else {}),
            **(
                {"pika": json.dumps(receipt["pika"], ensure_ascii=False)}
                if "pika" in receipt
                else {}
            ),
            # 保留完整来源路径与剔除原因，兼容旧字段；血缘参数使用既有 JSON 文本编码。
            "conversion_inputs": json.dumps(receipt["inputs"], ensure_ascii=False),
            "tool_launcher_sha256": cast(str | None, tool.get("launcher_sha256")),
            "tool_source_tree_sha256": cast(str | None, tool.get("source_tree_sha256")),
        },
        job_id=record.job_id,
        started_at=record.started_at.strftime("%Y-%m-%dT%H:%M:%SZ") if record.started_at else None,
        finished_at=record.ended_at.strftime("%Y-%m-%dT%H:%M:%SZ") if record.ended_at else None,
        ingest_check={"result": report.result, "warning_count": report.warning_count},
        recorded_by=stamp,
    )


def build(
    deps: NavWriteDependencies,
    parameters: ConversionIngestParameters,
    value: Conversion,
    facts: JsonObject,
    checkpoint: Callable[[], None],
) -> PreviewBuild:
    """组装已检查事实的创建计划；以追加转换编号后的最终默认值判断占用。"""
    metadata = cast(JsonObject, facts["metadata"])
    version = str(metadata["codebase_version"]).removeprefix("v")
    name = parameters.dataset_name or default_dataset_name(value.input_name)
    entry = deps.rescan.nav_root / "按任务" / name
    occupied = entry.exists() or entry.is_symlink()
    if occupied and parameters.dataset_name is None:
        name += f"_{value.record.job_id}"
        # M4-06：基础名冲突已由编号消解，只有最终名字仍冲突才阻止自动入库。
        entry = deps.rescan.nav_root / "按任务" / name
        occupied = entry.exists() or entry.is_symlink()
    target = parameters.target_subdir or f"转换/{name}"
    parts = _target_parts(target)
    if parts[0] == "暂存":
        raise nav_input_error("CONVERSION_INGEST", "正式位置必须在暂存之外")
    normalized = parameters.model_copy(
        update={
            "dataset_name": name,
            "target_subdir": "/".join(parts),
            "format_entries": parameters.format_entries
            if parameters.format_entries is not None
            else (FormatEntrySelection(format="lerobot", version=version),),
        }
    )
    probe = access(
        "probe",
        value.root,
        staging_relative(value),
        target,
        deps.paths.root,
    )
    if probe["target_exists"]:
        if parameters.target_subdir is not None:
            raise nav_input_error("CONVERSION_INGEST", "正式位置已被占用")
        target += f"_{value.record.job_id}"
        normalized = normalized.model_copy(update={"target_subdir": target})
        # 存放位置同样只按最终值判占用；仍通过有超时的隔离子进程读取存储根。
        probe = access(
            "probe",
            value.root,
            staging_relative(value),
            target,
            deps.paths.root,
        )
        occupied = occupied or bool(probe["target_exists"])
    result = _creation(deps, normalized, value, facts, checkpoint)
    return replace(result, parameters={**result.parameters, "default_occupied": occupied})


def _creation(
    deps: NavWriteDependencies,
    parameters: ConversionIngestParameters,
    value: Conversion,
    facts: JsonObject,
    checkpoint: Callable[[], None],
) -> PreviewBuild:
    """来源与分类沿用输入规范JSON，帧率取产物；collection不传，由M1保持缺键。"""
    stamp = ActorStamp(
        kind="worker", account_id=None, account_name=None, at=str(facts["checked_at"])
    )
    metadata = cast(JsonObject, facts["metadata"])
    name, target = parameters.dataset_name or "", parameters.target_subdir or ""
    # 导航为本机受控文件；存储根读取已在隔离进程完成。
    information = json.loads(
        (deps.rescan.nav_root / value.input_entry / "数据集信息.json").read_text()
    )
    creation = DatasetPreviewParameters(
        dataset_name=name,
        data_origin=information.get("data_origin", "未知"),
        # 转换不改变采集分类，但帧率可能重采样，必须取产物声明而非输入数据集。
        information=DatasetInformation(
            robot_model=information.get("robot_model", ""),
            scene=information.get("scene", ()),
            tasks=information.get("tasks", ()),
            fps=cast(int, metadata["fps"]),
        ),
        link=FirstLink(name="原始数据", target_path=str(value.root.path / target)),
        format_entries=parameters.format_entries or (),
    )
    fields = metadata_fields(metadata, int(str(facts["size_bytes"])))
    fields.update(
        {
            "数据集标识": name,
            "地址": str(value.root.path / target),
            "信息来源与核验日期": f"{cast(JsonObject, cast(JsonObject, facts['receipt'])['tool'])['name']} 转换自 {value.input_name}，转换作业 {value.record.job_id}，{stamp.at[:10]}",
        }
    )
    result = shared.build_creation(
        deps,
        creation,
        shared.CreationFacts(
            Target(
                str(value.root.path / target),
                "directory",
                "lerobot",
                str(metadata["codebase_version"]).removeprefix("v"),
                "meta_info",
            ),
            fields,
            lineage(value, facts, stamp),
            str(metadata["codebase_version"]),
            "LeRobot 四层入库检查完成",
        ),
        checkpoint,
    )
    return replace(
        result,
        parameters={
            "input": parameters.model_dump(mode="json"),
            "fields": cast(JsonObject, fields),
            "check": facts["report"],
            "move": {
                "storage_root": value.root.name,
                "stage": staging_relative(value),
                "target": target,
                "dev": facts["dev"],
                "ino": facts["ino"],
            },
        },
    )


def _is_entry_free(
    nav_root: Path, name: str, format_entries: tuple[FormatEntrySelection, ...]
) -> bool:
    """检查按任务及所选按格式视图下该数据集名称是否均未被占用。"""
    task_entry = nav_root / "按任务" / name
    if task_entry.exists() or task_entry.is_symlink():
        return False
    for location in plans.format_locations(name, format_entries):
        candidate = nav_root / location.path
        if candidate.exists() or candidate.is_symlink():
            return False
    return True


def resolve_batch_dataset_name(
    nav_root: Path,
    value: Conversion,
    parent_rel: str,
    preview_id: int,
    format_entries: tuple[FormatEntrySelection, ...],
) -> str:
    """为多任务批次挑选无冲突的单一派生数据集名称；撞名原输入时追加 _lerobot 或预览编号。"""
    input_name = value.input_name
    job_id = value.record.job_id
    if parent_rel != "转换":
        leaf = PurePosixPath(parent_rel).name
        try:
            base = validate_entry_name(leaf)
        except Exception:
            base = default_dataset_name(input_name)
    else:
        base = default_dataset_name(input_name)
    candidates: list[str] = [base]
    # 若自定义目录名与原输入数据集同名（例如默认 agibot_world_alpha），优先用 _lerobot 区分派生结果。
    if base == input_name and not base.endswith("_lerobot"):
        lerobot_name = f"{base}_lerobot"
        candidates.append(lerobot_name)
        candidates.append(f"{lerobot_name}_{preview_id}")
        candidates.append(f"{lerobot_name}_{preview_id}_{job_id}")
    else:
        candidates.append(f"{base}_{preview_id}")
        candidates.append(f"{base}_{preview_id}_{job_id}")
    for candidate in candidates:
        if _is_entry_free(nav_root, candidate, format_entries):
            return candidate
    raise nav_input_error("CONVERSION_INGEST", "批次派生数据集名称已被占用")


def _optional_int(value: object) -> int | None:
    """提取合法非负整数计数，忽略布尔值与非数字。"""
    if type(value) is int and value >= 0:
        return value
    return None


def build_batch(
    deps: NavWriteDependencies,
    parameters: ConversionIngestParameters,
    observed: tuple[Conversion, JsonObject],
    batch: BatchTarget,
    checkpoint: Callable[[], None],
) -> PreviewBuild:
    """为 AgiBot 多任务批次组装单一派生数据集的创建或追加计划，避免按任务拆出平级条目。"""
    value, facts = observed
    metadata = cast(JsonObject, facts["metadata"])
    version = str(metadata["codebase_version"]).removeprefix("v")
    target = parameters.target_subdir
    if not target:
        raise nav_input_error("CONVERSION_INGEST", "批次任务入库缺少目标子路径")
    parts = _target_parts(target)
    if len(parts) < 2 or parts[0] == "暂存":
        raise nav_input_error("CONVERSION_INGEST", "正式位置必须在暂存之外且包含批次父目录")
    parent_rel = "/".join(parts[:-1])
    target_rel = "/".join(parts)
    format_entries = (
        parameters.format_entries
        if parameters.format_entries is not None
        else (FormatEntrySelection(format="lerobot", version=version),)
    )
    normalized = parameters.model_copy(
        update={
            "target_subdir": target_rel,
            "format_entries": format_entries,
        }
    )
    probe = access(
        "probe",
        value.root,
        staging_relative(value),
        target_rel,
        deps.paths.root,
    )
    if probe["target_exists"]:
        raise nav_input_error("CONVERSION_INGEST", "正式位置已被占用")
    stamp = ActorStamp(
        kind="worker", account_id=None, account_name=None, at=str(facts["checked_at"])
    )
    information = json.loads(
        (deps.rescan.nav_root / value.input_entry / "数据集信息.json").read_text()
    )
    batch_root_path = str(value.root.path / parent_rel)
    task_abs_path = str(value.root.path / target_rel)
    batch_name = (
        resolve_batch_dataset_name(
            deps.rescan.nav_root,
            value,
            parent_rel,
            batch.preview_id,
            format_entries,
        )
        if batch.existing_dataset_id is None
        else default_dataset_name(value.input_name)
    )
    creation = DatasetPreviewParameters(
        dataset_name=batch_name,
        data_origin=information.get("data_origin", "未知"),
        information=DatasetInformation(
            robot_model=information.get("robot_model", ""),
            scene=information.get("scene", ()),
            tasks=information.get("tasks", ()),
            fps=cast(int, metadata["fps"]),
        ),
        link=FirstLink(name="原始数据", target_path=batch_root_path),
        format_entries=format_entries,
    )
    size_bytes = int(str(facts["size_bytes"]))
    fields = metadata_fields(metadata, size_bytes)
    tool_name = str(cast(JsonObject, cast(JsonObject, facts["receipt"])["tool"])["name"])
    fields.update(
        {
            "数据集标识": batch_name,
            "地址": batch_root_path,
            "信息来源与核验日期": f"{tool_name} 转换自 {value.input_name}，批次预览 {batch.preview_id}，{stamp.at[:10]}",
        }
    )
    batch_facts = shared.BatchCreationFacts(
        root_target=Target(batch_root_path, "directory", "lerobot", version, "meta_info"),
        task=shared.BatchTaskEntry(
            task_key=batch.task_key,
            display_name=batch.task_display_name,
            source_target=Target(task_abs_path, "directory", "lerobot", version, "meta_info"),
        ),
        fields=fields,
        lineage=lineage(value, facts, stamp),
        codebase_version=str(metadata["codebase_version"]),
        check_detail="LeRobot 四层入库检查完成",
        episodes=_optional_int(metadata.get("total_episodes")),
        frames=_optional_int(metadata.get("total_frames")),
        size_bytes=size_bytes,
    )
    if batch.existing_dataset_id is None:
        result = shared.build_batch_creation(deps, creation, batch_facts, checkpoint)
    else:
        result = shared.build_batch_append(
            deps, batch.existing_dataset_id, creation, batch_facts, checkpoint
        )
    return replace(
        result,
        parameters={
            "input": normalized.model_dump(mode="json"),
            "fields": result.parameters["fields"],
            "check": facts["report"],
            "move": {
                "storage_root": value.root.name,
                "stage": staging_relative(value),
                "target": target_rel,
                "dev": facts["dev"],
                "ino": facts["ino"],
            },
            "default_occupied": False,
            "batch_source_id": result.parameters["batch_source_id"],
            "batch_dataset_id": result.parameters["batch_dataset_id"],
            "batch_dataset_name": result.parameters["batch_dataset_name"],
        },
    )


def _cleaning_parameters(receipt: JsonObject) -> dict[str, str | int | float | bool | None]:
    """清洗明细留在回执，血缘只写工单规定的六个标量，历史回执无此段时不补造。"""
    cleaning = cast(JsonObject | None, receipt.get("cleaning"))
    if cleaning is None:
        return {}
    excluded = cast(list[JsonObject], cleaning["excluded_episodes"])
    files = cast(list[JsonObject], cleaning["excluded_files"])
    return {
        "cleaning_preview_job_id": cast(int, cleaning["cleaning_preview_job_id"]),
        "cleaning_rules_sha256": str(cleaning["rules_sha256"]),
        "cleaning_excluded_files": len(files),
        "cleaning_excluded_episodes": ",".join(str(item["episode_index"]) for item in excluded),
        "cleaning_details": json.dumps(cleaning, ensure_ascii=False),
        "lerobot_version": cast(str | None, cleaning["lerobot_version"]),
        "lerobot_fingerprint": cast(str | None, cleaning["lerobot_fingerprint"]),
    }
