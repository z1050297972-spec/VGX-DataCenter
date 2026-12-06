"""存储同步后一致性联动清理回归测试（子数据块缺失、子任务失效引用剔除、同名异根精确版本更新与改名前缀传播）。

所有测试只使用 tmp_path 与临时 SQLite，绝不触碰真实挂载或导航路径。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import cast

from sqlalchemy import select

from rdp.infra.config import StorageConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.storage import MountInspector, StorageAccessChecker
from rdp.jobs.datasets.catalog import REQUIRED_DOCUMENTS, RESCAN_TYPE
from rdp.jobs.datasets.models import FindingRow
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.datasets.types import JsonObject, JsonValue
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.registry import production_registry
from rdp.jobs.storage_sync.models import StorageSyncPreviewReport
from rdp.jobs.storage_sync.store import read_scan_report
from rdp.storage_access import StorageRootProvider, StorageUsageKind
from tests.storage_sync.test_apply_and_api import SyncApiEnv, sync_api_env
from tests.storage_sync.test_scanner import create_nav_dataset, make_lerobot_dir


def _read_json(path: Path) -> JsonObject:
    """读取 UTF-8 导航 JSON 并返回字典。"""
    return cast(JsonObject, json.loads(path.read_text(encoding="utf-8")))


def _write_json(path: Path, payload: JsonObject) -> None:
    """写回导航 JSON 供模拟历史遗留状态。"""
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _run_scan(env: SyncApiEnv) -> tuple[int, StorageSyncPreviewReport]:
    """提交存储根同步扫描作业并返回持久化预览报告。"""
    resp = env.api.client.post("/api/storage-sync/scan", json={})
    assert resp.status_code == 201, resp.text
    job_id = int(resp.json()["job_id"])
    res = env.run_queued_job(job_id)
    assert res.summary is not None
    assert res.summary.outcome in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
    return job_id, read_scan_report(env.paths, job_id)


def _apply_items(env: SyncApiEnv, scan_job_id: int, items: list[dict[str, object]]) -> None:
    """提交并执行存储根同步应用作业。"""
    resp = env.api.client.post(
        "/api/storage-sync/apply",
        json={"scan_job_id": str(scan_job_id), "items": items},
    )
    assert resp.status_code == 201, resp.text
    apply_job_id = int(resp.json()["job_id"])
    res = env.run_queued_job(apply_job_id)
    assert res.summary is not None
    assert res.summary.outcome in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)


def _active_finding_rules(env: SyncApiEnv) -> set[str]:
    """装配完整两段存储访问检查器运行全量 dataset_rescan，返回库中 total > 0 的一致性规则码集合。"""
    provider = StorageRootProvider(env.api.engine)
    inspector = MountInspector(
        (),
        lambda: "".join(
            f"{20 + idx} 1 8:{idx} / {r.path} ro shared:1 - ext4 /dev/sda{idx} ro\n"
            for idx, r in enumerate(provider.to_config_roots(), start=1)
        ),
        lambda _u: None,
        env.api.clock,
        roots_provider=provider.to_config_roots,
    )
    checker = StorageAccessChecker(inspector, StorageConfig(), lambda _p: None)
    full_rescan = RescanDependencies(
        engine=env.api.engine,
        nav_root=env.nav_root,
        roots=(),
        storage=checker,
    )
    full_registry = production_registry(full_rescan, env.nav_write)
    submit_resp = env.api.client.post(
        "/api/jobs",
        json={"type_name": RESCAN_TYPE, "parameters": {"dataset_id": None}},
    )
    assert submit_resp.status_code == 201, submit_resp.text
    rescan_job_id = int(submit_resp.json()["job_id"])
    original_registry = env.worker_registry
    env.worker_registry = full_registry
    try:
        res = env.run_queued_job(rescan_job_id)
    finally:
        env.worker_registry = original_registry
    assert res.summary is not None
    assert res.summary.outcome in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
    with session_scope(env.api.engine, read_only=True) as session:
        rows = session.scalars(select(FindingRow).where(FindingRow.total > 0)).all()
        return {row.rule for row in rows}


def test_partial_missing_sources_and_orphan_subtasks_pruned_without_view_mismatch(
    tmp_path: Path,
) -> None:
    """验证契约：顶层链接存活但子数据块已删、或历史残留孤立失效子任务引用时，扫描与应用同步剔除失效项且不产生视图不一致。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root_a = env.make_root("root_a", usage_kind=StorageUsageKind.DATASET)
        ds_dir = root_a / "alpha_ds"
        keep_sub = ds_dir / "keep_pack"
        keep_sub.mkdir(parents=True)
        (keep_sub / "part1.tar").write_bytes(b"tarstub")
        gone_sub = ds_dir / "observations" / "475"
        orphan_old = ds_dir / "legacy_v21_old"

        sources: list[JsonValue] = [
            {
                "source_id": "src_keep00000001",
                "original_path": str(keep_sub),
                "direct_path": str(keep_sub),
                "format": "archives",
                "version": None,
                "validation_status": "path_exists_only",
                "source_role": "data",
            },
            {
                "source_id": "src_gone00000002",
                "original_path": str(gone_sub),
                "direct_path": str(gone_sub),
                "format": "archives",
                "version": None,
                "validation_status": "path_exists_only",
                "source_role": "data",
            },
        ]
        canonical_dir = create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-01",
            name="alpha_ds",
            links={"原始数据": ds_dir},
            sources=sources,
            format_entry_rel="按格式/tar、tar.gz（含分卷）/alpha_ds",
        )
        fmt_dir = env.nav_root / "按格式" / "tar、tar.gz（含分卷）" / "alpha_ds"

        # 构造子任务：同时包含存活块引用、即将被剔除的已删块引用，以及原清单已删但子任务残留的孤立引用。
        subtasks = _read_json(canonical_dir / REQUIRED_DOCUMENTS[2])
        subtasks["tasks"] = [
            {
                "task_key": "task_mixed",
                "instruction": "pick item",
                "sources": [
                    {
                        "source_id": "src_keep00000001",
                        "root": str(keep_sub),
                        "entry_path": str(keep_sub),
                        "evidence": [],
                    },
                    {
                        "source_id": "src_gone00000002",
                        "root": str(gone_sub),
                        "entry_path": str(gone_sub),
                        "evidence": [],
                    },
                    {
                        "source_id": "src_orphan000003",
                        "root": str(orphan_old),
                        "entry_path": str(orphan_old),
                        "evidence": [{"path": str(orphan_old / "meta" / "info.json")}],
                    },
                ],
            },
            {
                "task_key": "task_only_dead",
                "instruction": "obsolete task",
                "sources": [
                    {
                        "source_id": "src_gone00000002",
                        "root": str(gone_sub),
                        "entry_path": str(gone_sub),
                        "evidence": [],
                    }
                ],
            },
        ]
        subtasks["task_count"] = 2
        _write_json(canonical_dir / REQUIRED_DOCUMENTS[2], subtasks)

        scan_id, report = _run_scan(env)
        upd = next(item for item in report.existing_updates if item.dataset_id == "dataset-01")
        assert "partial_missing" in upd.update_kinds
        assert upd.missing_sources is not None and str(gone_sub) in upd.missing_sources
        assert (
            upd.dead_subtask_source_ids is not None
            and "src_orphan000003" in upd.dead_subtask_source_ids
        )

        _apply_items(env, scan_id, [{"item_id": upd.item_id, "kind": "existing_update"}])

        after_manifest = _read_json(canonical_dir / REQUIRED_DOCUMENTS[0])
        assert [s["source_id"] for s in cast(list[JsonObject], after_manifest["sources"])] == [
            "src_keep00000001"
        ]
        after_subtasks = _read_json(canonical_dir / REQUIRED_DOCUMENTS[2])
        tasks = cast(list[JsonObject], after_subtasks["tasks"])
        assert [t["task_key"] for t in tasks] == ["task_mixed"]
        assert [s["source_id"] for s in cast(list[JsonObject], tasks[0]["sources"])] == [
            "src_keep00000001"
        ]
        fmt_subtasks = _read_json(fmt_dir / REQUIRED_DOCUMENTS[2])
        assert fmt_subtasks["task_count"] == 1

        # 重扫后确认 SOURCE_MISSING、TASK_CONTENT_MISMATCH 与 TASK_REFERENCE_MISSING 均为 0。
        rules = _active_finding_rules(env)
        assert "SOURCE_MISSING" not in rules
        assert "TASK_CONTENT_MISMATCH" not in rules
        assert "TASK_REFERENCE_MISSING" not in rules


def test_meta_changed_updates_exact_direct_path_without_clobbering_same_basename(
    tmp_path: Path,
) -> None:
    """验证契约：同名子目录（如 lite_old）位于不同父路径且版本不同（v2.1 vs v3.0）时，精确按 direct_path 更新版本，绝不串改。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root_a = env.make_root("root_a", usage_kind=StorageUsageKind.DATASET)
        ds_dir = root_a / "multi_ver_ds"
        sub_v21 = make_lerobot_dir(ds_dir / "branch_a" / "lite_old", codebase_version="v2.1")
        sub_v30 = make_lerobot_dir(ds_dir / "branch_b" / "lite_old", codebase_version="v3.0")

        # 初始将 sub_v21 错记为 3.0、sub_v30 记为 2.1，检验精确路径双向纠偏。
        sources: list[JsonValue] = [
            {
                "source_id": "src_a00000000001",
                "original_path": str(sub_v21),
                "direct_path": str(sub_v21),
                "format": "lerobot",
                "version": "3.0",
                "validation_status": "path_exists_only",
                "source_role": "data",
            },
            {
                "source_id": "src_b00000000002",
                "original_path": str(sub_v30),
                "direct_path": str(sub_v30),
                "format": "lerobot",
                "version": "2.1",
                "validation_status": "path_exists_only",
                "source_role": "data",
            },
        ]
        canonical_dir = create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-02",
            name="multi_ver_ds",
            links={"原始数据": ds_dir},
            sources=sources,
            format_entry_rel="按格式/lerobot/3.0/multi_ver_ds",
        )

        scan_id, report = _run_scan(env)
        upd = next(item for item in report.existing_updates if item.dataset_id == "dataset-02")
        assert upd.source_version_updates == {
            str(sub_v21): "2.1",
            str(sub_v30): "3.0",
        }
        _apply_items(env, scan_id, [{"item_id": upd.item_id, "kind": "existing_update"}])

        after_manifest = _read_json(canonical_dir / REQUIRED_DOCUMENTS[0])
        by_path = {
            str(s["direct_path"]): s["version"]
            for s in cast(list[JsonObject], after_manifest["sources"])
        }
        assert by_path == {str(sub_v21): "2.1", str(sub_v30): "3.0"}

        rules = _active_finding_rules(env)
        assert "SOURCE_VERSION_MISMATCH" not in rules


def test_rename_and_legacy_repoint_propagate_to_info_markdown_and_subtasks(
    tmp_path: Path,
) -> None:
    """验证契约：原地改名及历史已改名但正文未同步的数据集，均自动替换数据集信息与子任务中的旧路径前缀并保留 original_path。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root_a = env.make_root("root_a", usage_kind=StorageUsageKind.DATASET)
        old_dir = make_lerobot_dir(root_a / "droid_100", codebase_version="v3.0")
        canonical_dir = create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-11",
            name="droid_100",
            links={"原始数据": old_dir},
            sources=[
                {
                    "source_id": "src_droid0000001",
                    "original_path": str(old_dir),
                    "direct_path": str(old_dir),
                    "format": "lerobot",
                    "version": "3.0",
                    "validation_status": "path_exists_only",
                    "source_role": "data",
                }
            ],
            format_entry_rel="按格式/lerobot/3.0/droid_100",
        )
        info_doc = _read_json(canonical_dir / REQUIRED_DOCUMENTS[1])
        fields = cast(list[JsonObject], info_doc["fields"])
        fields[0]["value_markdown"] = (
            f"核验文件：[{old_dir}/meta/info.json](<{old_dir}/meta/info.json>)"
        )
        _write_json(canonical_dir / REQUIRED_DOCUMENTS[1], info_doc)

        subtasks_doc = _read_json(canonical_dir / REQUIRED_DOCUMENTS[2])
        subtasks_doc["tasks"] = [
            {
                "task_key": "droid_pick",
                "instruction": "pick cup",
                "sources": [
                    {
                        "source_id": "src_droid0000001",
                        "root": str(old_dir),
                        "entry_path": str(old_dir),
                        "evidence": [{"path": str(old_dir / "meta" / "episodes")}],
                    }
                ],
            }
        ]
        subtasks_doc["task_count"] = 1
        _write_json(canonical_dir / REQUIRED_DOCUMENTS[2], subtasks_doc)

        # 磁盘目录改名为 droid_100_clean，执行同步改名应用。
        new_dir = root_a / "droid_100_clean"
        shutil.move(str(old_dir), str(new_dir))

        scan_id, report = _run_scan(env)
        assert len(report.renames_or_replacements) == 1
        ren = report.renames_or_replacements[0]
        _apply_items(
            env,
            scan_id,
            [{"item_id": ren.item_id, "kind": "rename_or_replacement", "rename_mode": "rename"}],
        )

        after_manifest = _read_json(canonical_dir / REQUIRED_DOCUMENTS[0])
        src0 = cast(list[JsonObject], after_manifest["sources"])[0]
        assert src0["original_path"] == str(old_dir)
        assert src0["direct_path"] == str(new_dir)

        after_info = _read_json(canonical_dir / REQUIRED_DOCUMENTS[1])
        rendered_md = str(cast(list[JsonObject], after_info["fields"])[0]["value_markdown"])
        assert f"{new_dir}/meta/info.json" in rendered_md
        assert f"{old_dir}/" not in rendered_md

        after_subtasks = _read_json(canonical_dir / REQUIRED_DOCUMENTS[2])
        ref0 = cast(
            list[JsonObject], cast(list[JsonObject], after_subtasks["tasks"])[0]["sources"]
        )[0]
        assert ref0["root"] == str(new_dir)

        # 再模拟旧版本遗留场景：回退数据集信息与子任务到旧路径，验证二次扫描通过 repointed_prefixes 自动补齐。
        _write_json(canonical_dir / REQUIRED_DOCUMENTS[1], info_doc)
        _write_json(canonical_dir / REQUIRED_DOCUMENTS[2], subtasks_doc)

        scan_id_2, report_2 = _run_scan(env)
        upd_2 = next(item for item in report_2.existing_updates if item.dataset_id == "dataset-11")
        assert upd_2.repointed_prefixes == {str(old_dir): str(new_dir)}
        _apply_items(env, scan_id_2, [{"item_id": upd_2.item_id, "kind": "existing_update"}])

        healed_subtasks = _read_json(canonical_dir / REQUIRED_DOCUMENTS[2])
        healed_ref0 = cast(
            list[JsonObject], cast(list[JsonObject], healed_subtasks["tasks"])[0]["sources"]
        )[0]
        assert healed_ref0["root"] == str(new_dir)

        rules = _active_finding_rules(env)
        assert "MARKDOWN_REFERENCE_MISSING" not in rules
        assert "TASK_REFERENCE_MISSING" not in rules


def test_unregistered_top_nav_archive_excluded_paths_and_multimodel_info(tmp_path: Path) -> None:
    """契约：顶层未登记目录可经存储同步归档至已移除；排除路径、元数据来源说明及多机型斜杠组合受控编辑后清零对应一致性提示。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root_a = env.make_root("disk_a", usage_kind=StorageUsageKind.DATASET)

        # 1. 在导航层顶层放入未登记杂项目录（模拟 .claude 与 .inspection-output）。
        stray_empty = env.nav_root / ".claude"
        stray_empty.mkdir()
        stray_files = env.nav_root / ".inspection-output"
        stray_files.mkdir()
        (stray_files / "note.html").write_text("<p>ok</p>", encoding="utf-8")

        # 2. 构造含 2 个不同 robot_type 子块、未建链辅助文件以及失效包内元数据路径的数据集。
        ds_dir = root_a / "multi_robot_ds"
        sub_lite = make_lerobot_dir(
            ds_dir / "sub_lite", codebase_version="v2.1", robot_type="r1lite"
        )
        sub_pro = make_lerobot_dir(ds_dir / "sub_pro", codebase_version="v2.1", robot_type="r1pro")
        extra_readme = ds_dir / "README.md"
        extra_readme.write_text("# readme\n", encoding="utf-8")
        extra_scripts = ds_dir / "scripts"
        extra_scripts.mkdir()

        sources: list[JsonValue] = [
            {
                "source_id": "src_lite00000001",
                "original_path": str(sub_lite),
                "direct_path": str(sub_lite),
                "format": "lerobot",
                "version": "2.1",
                "validation_status": "path_exists_only",
                "source_role": "data",
            },
            {
                "source_id": "src_pro000000002",
                "original_path": str(sub_pro),
                "direct_path": str(sub_pro),
                "format": "lerobot",
                "version": "2.1",
                "validation_status": "path_exists_only",
                "source_role": "data",
            },
        ]
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-34",
            name="multi_robot_ds",
            links={"sub_lite": sub_lite, "sub_pro": sub_pro},
            sources=sources,
            format_entry_rel="按格式/lerobot/2.1/multi_robot_ds",
        )
        canonical_dir = env.nav_root / "按任务" / "multi_robot_ds"
        manifest = _read_json(canonical_dir / REQUIRED_DOCUMENTS[0])
        manifest["dataset_roots"] = [str(ds_dir)]
        manifest["excluded_from_navigation"] = []
        _write_json(canonical_dir / REQUIRED_DOCUMENTS[0], manifest)

        info_doc = _read_json(canonical_dir / REQUIRED_DOCUMENTS[1])
        info_doc["robot_model"] = "Galaxea R1 Lite / R1 Pro"
        _write_json(canonical_dir / REQUIRED_DOCUMENTS[1], info_doc)
        _write_json(
            env.nav_root / "按格式" / "lerobot" / "2.1" / "multi_robot_ds" / REQUIRED_DOCUMENTS[1],
            info_doc,
        )

        missing_meta_ref = str(env.nav_root / "索引" / "missing_meta.json")
        subtasks_doc = _read_json(canonical_dir / REQUIRED_DOCUMENTS[2])
        subtasks_doc["archive_instruction_details"] = {"metadata_source": missing_meta_ref}
        _write_json(canonical_dir / REQUIRED_DOCUMENTS[2], subtasks_doc)
        fmt_subtasks = dict(subtasks_doc)
        fmt_subtasks["view"] = "format"
        fmt_subtasks["format"] = "lerobot"
        fmt_subtasks["version"] = "2.1"
        _write_json(
            env.nav_root / "按格式" / "lerobot" / "2.1" / "multi_robot_ds" / REQUIRED_DOCUMENTS[2],
            fmt_subtasks,
        )

        before_rules = _active_finding_rules(env)
        assert {
            "TOP_LEVEL_UNREGISTERED",
            "ROOT_CONTENT_UNLINKED",
            "TASK_REFERENCE_MISSING",
            "INFO_ROBOT_MODEL_DIFFERS",
        } <= before_rules

        # 3. 存储根同步扫描识别顶层未登记条目并勾选安全移入 已移除/。
        scan_id, report = _run_scan(env)
        unreg = report.unregistered_nav_entries or ()
        assert [item.entry_name for item in unreg] == [".claude", ".inspection-output"]
        assert all(item.default_selected is False for item in unreg)
        _apply_items(
            env,
            scan_id,
            [{"item_id": item.item_id, "kind": "unregistered_nav_entry"} for item in unreg],
        )
        assert not stray_empty.exists()
        assert not stray_files.exists()
        assert (env.nav_root / "已移除" / "unregistered_.inspection-output" / "note.html").exists()

        # 4. 通过受控字段编辑登记排除路径、修正元数据来源说明并设置多机型斜杠组合。
        preview_resp = env.api.client.post(
            "/api/navigation/fields/preview",
            json={
                "dataset_id": "dataset-34",
                "auto_apply": True,
                "changes": [
                    {
                        "document": "原始路径.json",
                        "path": ["excluded_from_navigation"],
                        "value": [str(extra_readme), str(extra_scripts)],
                    },
                    {
                        "document": "子任务.json",
                        "path": ["archive_instruction_details", "metadata_source"],
                        "value": "历史提取快照（任务原文已内嵌于本文件）",
                    },
                    {
                        "document": "数据集信息.json",
                        "path": ["robot_model"],
                        "value": "r1lite / r1pro",
                    },
                ],
            },
        )
        assert preview_resp.status_code == 201, preview_resp.text
        prev_res = env.run_queued_job(int(preview_resp.json()["job_id"]))
        assert prev_res.summary is not None and not prev_res.summary.aborted
        # 执行 auto_apply 自动入队的 nav_write_apply 作业。
        with session_scope(env.api.engine, read_only=True) as session:
            from rdp.jobs.models import JobRow

            apply_ids = list(
                session.scalars(
                    select(JobRow.job_id).where(JobRow.state == "queued").order_by(JobRow.job_id)
                )
            )
        for jid in apply_ids:
            env.run_queued_job(jid)

        after_rules = _active_finding_rules(env)
        assert "TOP_LEVEL_UNREGISTERED" not in after_rules
        assert "ROOT_CONTENT_UNLINKED" not in after_rules
        assert "TASK_REFERENCE_MISSING" not in after_rules
        assert "INFO_ROBOT_MODEL_DIFFERS" not in after_rules
