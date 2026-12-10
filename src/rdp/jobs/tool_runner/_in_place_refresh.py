"""原位工具完工后的单数据集轻量版本与签名刷新（worker 领域层，ADR 0013）。

当工具/模式声明 modifies_input=True、ingest_mode="none" 且退出码为 0 时：
1. 若已显式绑定 dataset_id 直接使用；若仅传 input_path（例如容器内精确子集路径），
   按规范化路径在已覆盖索引中反查唯一归属 dataset_id，无归属或存在多数据集歧义时安全跳过；
2. 锁外尽最大努力读取输入目录最新的可选 meta/info.json（不阻断非 LeRobot 目录）；
3. 持导航写锁经 nav-journal 原子推进该数据集 `数据集信息.json` 的客观 `data_revision` 版本号
   与可选格式版本文本，并同步全部按格式入口副本；
4. 释放写锁后执行单条 dataset_id 的轻量 reindex，刷新 `datasets.data_signature`，
   使 `/models` 准入矩阵自然联动翻为 `stale_data` 提醒复检。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import cast

from rdp.infra.db.connection import session_scope
from rdp.infra.fs_readonly import read_bytes_limited
from rdp.jobs.datasets._readonly import refresh_directory_cache
from rdp.jobs.datasets.catalog import REQUIRED_DOCUMENTS
from rdp.jobs.datasets.reading import discover_entries, read_entry
from rdp.jobs.datasets.types import EntrySnapshot, JsonObject, View
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite import _create_plan as plans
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
from rdp.jobs.navwrite.pipeline import (
    NavWriteDependencies,
    reindex_after_write,
    write_plan_locked,
)
from rdp.jobs.navwrite.preview_state import capture_preview_state
from rdp.jobs.navwrite.replica import generate_format_entry
from rdp.jobs.records import find_job
from rdp.jobs.tool_runner._runtime import utc_iso
from rdp.jobs.tool_runner.state import ToolRunState
from rdp.storage_access.covered import CoveredPathIndex, normalize_storage_path

# 读取可选 meta/info.json 的字节上限（4 MiB），失败时静默降级不阻断刷新。
_MAX_INFO_BYTES = 4 * 1024 * 1024


def refresh_in_place_dataset_signature(
    context: ExecutionContext,
    nav_write: NavWriteDependencies,
    state: ToolRunState,
) -> int | None:
    """推进原位修改目标数据集的 `数据集信息.json` 版本号并刷新单条数据集索引与 data_signature。

    Returns:
        成功推进并触发单数据集重扫后的最新 `data_revision` 正整数；若导航层已无该数据集则返回 None。
    """
    dataset_id = state.input_dataset_id
    if dataset_id is None and state.input_path is None:
        return None
    now = context.clock.now()
    now_iso = utc_iso(now)
    nav_root = nav_write.rescan.nav_root
    with session_scope(nav_write.rescan.engine, read_only=True) as session:
        actor = find_job(session, context.job_id).submitted_by
        if dataset_id is None:
            resolved_owners = _resolve_input_path_owners(session, state.input_path or "")
            if not resolved_owners:
                context.log.write_line(
                    "原位修改完工：输入路径未归属已登记数据集，跳过数据签名刷新",
                    now=context.clock.now(),
                )
                return None
            if len(resolved_owners) > 1:
                owner_list = ", ".join(sorted(resolved_owners))
                context.log.write_line(
                    f"原位修改完工：输入路径同时归属多个数据集（{owner_list}），存在歧义，跳过数据签名刷新",
                    now=context.clock.now(),
                )
                return None
            dataset_id = next(iter(resolved_owners))
    detected_version = _probe_codebase_version(
        Path(state.input_path) if state.input_path is not None else None
    )

    revision_holder: list[int] = []
    placeholder = _empty_preview(nav_root, context.job_id, now, dataset_id)
    locked = write_plan_locked(
        context,
        nav_write,
        placeholder,
        actor,
        prepare_locked=partial(
            _prepare_locked_refresh,
            nav_root,
            dataset_id,
            state,
            detected_version,
            now_iso,
            revision_holder,
        ),
    )
    if locked.noop or not revision_holder:
        return None
    reindex_after_write(context, nav_write.rescan, (dataset_id,))
    next_rev = revision_holder[0]
    version_note = f"，检测到版本={detected_version}" if detected_version else ""
    context.log.write_line(
        f"原位修改完工：已刷新数据集 {dataset_id} 信息版本（data_revision={next_rev}{version_note}）并同步数据签名",
        now=context.clock.now(),
    )
    return next_rev


def _resolve_input_path_owners(session: object, raw_input_path: str) -> frozenset[str]:
    """按词法规范化后的输入绝对路径，在当前已覆盖路径索引中反查所有归属 dataset_id。"""
    from sqlalchemy.orm import Session

    norm_path = normalize_storage_path(raw_input_path)
    if not norm_path or norm_path == "/":
        return frozenset()
    return CoveredPathIndex.from_session(cast(Session, session)).covering_dataset_ids(norm_path)


def _probe_codebase_version(input_dir: Path | None) -> str | None:
    """只读尝试从原位修改后的输入目录读取 meta/info.json 中的 codebase_version。"""
    if input_dir is None:
        return None
    meta_dir = input_dir / "meta"
    info_path = meta_dir / "info.json"
    if meta_dir.is_symlink() or info_path.is_symlink():
        return None
    refresh_directory_cache(meta_dir)
    try:
        if info_path.is_symlink() or not info_path.is_file():
            return None
        raw = read_bytes_limited(info_path, max_bytes=_MAX_INFO_BYTES)
        loaded = cast(object, json.loads(raw.decode("utf-8-sig")))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    raw_version = cast(dict[str, object], loaded).get("codebase_version")
    if isinstance(raw_version, str) and raw_version.strip():
        return raw_version.strip()
    return None


def _empty_preview(nav_root: Path, job_id: int, now: datetime, dataset_id: str) -> NavPreview:
    """构造锁前占位计划，实际步骤在导航写锁内基于最新本地 JSON 现算。"""
    return NavPreview(
        preview_job_id=job_id,
        created_at=now,
        parameters={"dataset_id": dataset_id, "reason": "in_place_tool_refresh"},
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


def _prepare_locked_refresh(
    nav_root: Path,
    dataset_id: str,
    state: ToolRunState,
    detected_version: str | None,
    now_iso: str,
    revision_holder: list[int],
    preview: NavPreview,
) -> NavPreview:
    """持写锁读取目标数据集全部视图，推进 `数据集信息.json` 客观版本并同步按格式副本。"""
    entries: list[tuple[EntrySnapshot, dict[str, bytes]]] = []
    for loc in discover_entries(nav_root).entries:
        raw: dict[str, bytes] = {}
        snap = read_entry(nav_root, loc, checkpoint=_noop, raw_documents=raw)
        if snap.dataset_id == dataset_id:
            entries.append((snap, raw))

    canonicals = [(s, r) for s, r in entries if s.location.view is View.TASK]
    if len(canonicals) != 1:
        return preview
    canonical, raw_canonical = canonicals[0]
    if any(doc.payload is None for doc in canonical.documents):
        return preview

    info_payload = plans.payload(canonical, 1)
    prev_rev = info_payload.get("data_revision")
    next_rev = prev_rev + 1 if type(prev_rev) is int and prev_rev >= 0 else 1
    info_payload["data_revision"] = next_rev
    info_payload["in_place_updated_at"] = now_iso
    info_payload["in_place_last_tool"] = {
        "job_id": state.job_id,
        "tool_id": state.tool.tool_id,
        "version": state.tool.version,
        "mode_id": state.mode_id,
        "codebase_version": detected_version,
    }
    if detected_version is not None:
        _maybe_update_format_field(info_payload, detected_version)

    steps = _build_refresh_steps(
        canonical=canonical,
        raw_canonical=raw_canonical,
        format_replicas=[(s, r) for s, r in entries if s.location.view is View.FORMAT],
        info_payload=info_payload,
    )
    if not steps:
        return preview

    revision_holder.clear()
    revision_holder.append(next_rev)
    preview_state = capture_preview_state(nav_root, (dataset_id,), None, checkpoint=_noop)
    plan = NavWritePlan(
        operation=NavOperation.EDIT_DATASET_FIELDS,
        dataset_ids=(dataset_id,),
        steps=tuple(steps),
        state=preview_state,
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
                name="原位工具完工刷新数据集信息版本",
                scope=CheckScope.FULL,
                detail=f"推进 {dataset_id} 的 data_revision 至 {next_rev} 并同步全部按格式副本",
            ),
        ),
        notices=(),
    )
    return preview.model_copy(update={"plan": plan, "report": report})


# 匹配“数据格式”字段中的 LeRobot 版本前缀（如 LeRobot v2.1 / LeRobot 3.0），保留后续人工或画像说明。
_LEROBOT_VERSION_RE = re.compile(r"(?i)\bLeRobot\s+v?\d+(?:\.\d+)*")


def _maybe_update_format_field(info_payload: JsonObject, detected_version: str) -> None:
    """将第 7 项数据格式中的 LeRobot 版本标记同步为最新检测版本，保留其余说明文本。"""
    raw_fields = info_payload.get("fields")
    if not isinstance(raw_fields, list):
        return
    formatted = f"LeRobot {detected_version}"
    for item in cast(list[object], raw_fields):
        if not isinstance(item, dict):
            continue
        fmap = cast(JsonObject, item)
        if fmap.get("name") != "数据格式":
            continue
        current = fmap.get("value_markdown")
        if not isinstance(current, str):
            continue
        stripped = current.strip()
        if not stripped:
            fmap["value_markdown"] = formatted
        elif _LEROBOT_VERSION_RE.search(current):
            fmap["value_markdown"] = _LEROBOT_VERSION_RE.sub(formatted, current, count=1)
        return


def _build_refresh_steps(
    *,
    canonical: EntrySnapshot,
    raw_canonical: Mapping[str, bytes],
    format_replicas: Sequence[tuple[EntrySnapshot, Mapping[str, bytes]]],
    info_payload: JsonObject,
) -> list[WriteFileStep]:
    """生成规范副本与所有按格式副本的 `数据集信息.json` 原子写入步骤。"""
    after_info = dump_navigation_json(info_payload)
    before_info = raw_canonical.get("数据集信息.json")
    if before_info == after_info:
        return []
    steps: list[WriteFileStep] = [
        WriteFileStep(
            path=str(canonical.location.path / "数据集信息.json"),
            before=plans.image(before_info),
            after=plans.image(after_info),
            after_content=after_info.decode("utf-8"),
        )
    ]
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
    return steps


def _noop() -> None:
    """持写锁保护段内的空检查点。"""
