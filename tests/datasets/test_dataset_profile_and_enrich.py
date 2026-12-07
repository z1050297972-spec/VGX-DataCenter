"""数据集磁盘画像自动提取、存储同步默认来源保护及元信息无损补全作业契约测试。

覆盖契约：
1. `extract_dataset_profile` 兼容 LeRobot v3.0 `meta/tasks.parquet`、字典形态 `features.*.names`、
   相机编码声明与 `.download_receipt.json`，一次只读输出完整 13 项 Markdown 与顶层分类标签；
2. `storage_sync_apply` 在前端默认提交 `batch_data_origin="未知"` 时绝不抹除候选自身的 `开源下载` 来源
   （含子集带回执的多子集容器），并在新建时同步写入 13 项说明、`subtask_notes` 与 `来源.json` 下载血缘；
3. `dataset_enrich_metadata` 作业对存量空白数据集执行无损补齐：保留已有人工标注与第 4 项统计大小、
   补齐空白说明与下载血缘、字节级同步全部按格式入口副本并刷新数据库检索索引。
全部测试均在 `tmp_path` 假目录与假导航层内执行，严禁触碰任何宿主机真实路径。
"""

from __future__ import annotations

import json
from importlib import import_module
from pathlib import Path
from typing import Any, cast

from sqlalchemy import select

from rdp.infra.db.connection import session_scope
from rdp.jobs._dataset_profile import extract_dataset_profile
from rdp.jobs.datasets.models import DatasetRow
from rdp.jobs.navwrite.create_models import INFORMATION_FIELD_NAMES
from rdp.jobs.navwrite.enrich_metadata import DATASET_ENRICH_METADATA_TYPE
from rdp.jobs.outcome import JobOutcome
from tests.storage_sync.test_apply_and_api import sync_api_env
from tests.storage_sync.test_scanner import create_nav_dataset


def _write_rich_v3_lerobot(
    target: Path,
    *,
    robot_type: str | None = "so-101",
    fps: int = 20,
    tasks: tuple[str, ...] = (
        "Pick up the orange block and place it into the basket",
        "Fold the brown towel neatly on the table",
    ),
    dict_names: bool = False,
    with_receipt_repo: str | None = "armnet/armnetbench_v01_lerobot_so101",
) -> Path:
    """在临时目录内构造带 `meta/info.json`、`meta/tasks.parquet` 与可选下载回执的 LeRobot v3.0 目录。"""
    (target / "meta" / "episodes" / "chunk-000").mkdir(parents=True, exist_ok=True)
    (target / "meta" / "episodes" / "chunk-000" / "file-000.parquet").write_bytes(b"PAR1stub")
    (target / "data" / "chunk-000").mkdir(parents=True, exist_ok=True)
    (target / "videos" / "observation.images.top" / "chunk-000").mkdir(parents=True, exist_ok=True)
    (target / "data" / "chunk-000" / "file-000.parquet").write_bytes(b"PAR1")
    (target / "videos" / "observation.images.top" / "chunk-000" / "file-000.mp4").write_bytes(
        b"\x00\x00\x00\x18ftypmp42"
    )

    axis_names = [
        "left_arm_joint_1_rad",
        "left_arm_joint_2_rad",
        "left_gripper_open",
        "right_arm_joint_1_rad",
        "right_arm_joint_2_rad",
        "right_gripper_open",
    ]
    names_field: object = {"axes": axis_names} if dict_names else axis_names
    info_payload = {
        "codebase_version": "v3.0",
        "robot_type": robot_type,
        "fps": fps,
        "total_episodes": 120,
        "total_frames": 36000,
        "total_tasks": len(tasks),
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": {
            "observation.images.top": {
                "dtype": "video",
                "shape": [480, 640, 3],
                "names": ["height", "width", "channels"],
                "info": {
                    "video.height": 480,
                    "video.width": 640,
                    "video.codec": "h264",
                    "video.pix_fmt": "yuv420p",
                    "video.is_depth_map": False,
                },
            },
            "observation.state": {
                "dtype": "float32",
                "shape": [6],
                "names": names_field,
            },
            "action": {
                "dtype": "float32",
                "shape": [6],
                "names": names_field,
            },
        },
    }
    (target / "meta" / "info.json").write_text(
        json.dumps(info_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    pa_mod: Any = import_module("pyarrow")
    pq_mod: Any = import_module("pyarrow.parquet")
    tasks_table: Any = pa_mod.table(
        {
            "task_index": list(range(len(tasks))),
            "__index_level_0__": list(tasks),
        }
    )
    pq_mod.write_table(tasks_table, target / "meta" / "tasks.parquet")

    if with_receipt_repo is not None:
        empty_subdirs: list[str] = []
        receipt_payload: dict[str, object] = {
            "schema_version": 1,
            "tool": "rdp-dl",
            "tool_version": "0.2.0",
            "repo_type": "dataset",
            "repo_id": with_receipt_repo,
            "revision": "main",
            "commit": "1db69c82b589c7172ee31a6b8f7ef58d1fc2c663",
            "endpoint": "https://hf-mirror.com",
            "source_url": f"https://hf-mirror.com/datasets/{with_receipt_repo}/tree/1db69c82b589c7172ee31a6b8f7ef58d1fc2c663",
            "filters": {"subdirs": empty_subdirs, "strip_subdir": False},
            "file_count": 42,
            "total_bytes": 1048576,
            "started_at": "2026-12-06T10:00:00Z",
            "finished_at": "2026-12-06T10:05:00Z",
            "dataset_meta": {"format": "lerobot", "codebase_version": "v3.0"},
        }
        (target / ".download_receipt.json").write_text(
            json.dumps(receipt_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return target


def test_extract_profile_v3_parquet_dict_names_and_receipt(tmp_path: Path) -> None:
    """契约：只读解析 v3.0 tasks.parquet、字典形态 names 与下载回执，完整生成 13 项非大小说明与分类。"""
    ds_dir = _write_rich_v3_lerobot(tmp_path / "armnet_sample", dict_names=True)
    profile = extract_dataset_profile(
        (ds_dir,),
        dataset_name="armnet_sample",
        now_iso="2026-12-07T00:00:00Z",
    )

    assert profile.robot_model == "so-101"
    assert profile.fps == 20
    assert profile.data_origin == "开源下载"
    assert "tabletop" in profile.scene
    assert "pick_place" in profile.tasks
    assert "fold" in profile.tasks
    assert "bimanual" in profile.tasks
    assert "Fold the brown towel neatly on the table" in profile.subtask_notes
    assert profile.receipt is not None
    assert profile.codebase_version == "v3.0"

    for idx, field_name in enumerate(INFORMATION_FIELD_NAMES, start=1):
        if idx == 4:
            assert field_name not in profile.fields
            continue
        val = profile.fields.get(field_name, "")
        assert val.strip(), f"第 {idx} 项 {field_name} 不应为空"

    assert "armnet/armnetbench_v01_lerobot_so101" in profile.fields["数据集标识"]
    assert "480x640" in profile.fields["相机配置"]
    assert "h264" in profile.fields["相机配置"]
    assert "6 维" in profile.fields["状态维度"]
    assert "rad" in profile.fields["动作控制方式及单位"]
    assert "120" in profile.fields[INFORMATION_FIELD_NAMES[12]]


def test_storage_sync_apply_preserves_receipt_origin_under_default_batch_unknown_and_populates_14_fields(
    tmp_path: Path,
) -> None:
    """契约：UI 默认 batch_data_origin='未知' 不得抹除候选自身的开源下载来源，且新建自动写齐 13 项与下载血缘。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root = env.make_root("nas_platform")

        _write_rich_v3_lerobot(
            root / "robodojo_v3",
            robot_type="unified_robot",
            fps=25,
            with_receipt_repo="OpenMOSS-Team/robodojo-lerobot-v3.0",
        )
        # 容器顶层无回执、子集各自携带回执（对应真实 dexora_real_world 结构）。
        _write_rich_v3_lerobot(
            root / "dexora_real_world" / "airbot_assemble",
            robot_type="airbot_play",
            fps=20,
            with_receipt_repo="Dexora/Dexora_Real-World_Dataset",
        )
        _write_rich_v3_lerobot(
            root / "dexora_real_world" / "airbot_dexterous",
            robot_type="airbot_play",
            fps=20,
            with_receipt_repo="Dexora/Dexora_Real-World_Dataset",
        )

        scan_resp = env.api.client.post("/api/storage-sync/scan", json={})
        assert scan_resp.status_code == 201
        scan_id = int(scan_resp.json()["job_id"])
        scan_rec = env.run_queued_job(scan_id)
        assert scan_rec.summary is not None
        assert scan_rec.summary.outcome in (
            JobOutcome.SUCCEEDED,
            JobOutcome.SUCCEEDED_WITH_WARNINGS,
        )

        latest = env.api.client.get(f"/api/storage-sync/scans/{scan_id}").json()
        new_items = {item["rel_path"]: item for item in latest["report"]["new_datasets"]}
        assert new_items["robodojo_v3"]["default_data_origin"] == "开源下载"
        assert new_items["dexora_real_world"]["default_data_origin"] == "开源下载"

        # 模拟前端抽屉默认载荷：batch_data_origin="未知" 且未逐条手改 data_origin。
        apply_resp = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_id),
                "batch_data_origin": "未知",
                "items": [
                    {"item_id": new_items["robodojo_v3"]["item_id"], "kind": "new_dataset"},
                    {
                        "item_id": new_items["dexora_real_world"]["item_id"],
                        "kind": "new_dataset",
                        "container_mode": "merged",
                    },
                ],
            },
        )
        assert apply_resp.status_code == 201, apply_resp.text
        apply_rec = env.run_queued_job(int(apply_resp.json()["job_id"]))
        assert apply_rec.summary is not None and apply_rec.summary.outcome is JobOutcome.SUCCEEDED

        robodojo_info = json.loads(
            (env.nav_root / "按任务" / "robodojo_v3" / "数据集信息.json").read_text(
                encoding="utf-8"
            )
        )
        assert "unified_robot" in {p.strip() for p in str(robodojo_info["robot_model"]).split("/")}

        for ds_name in ("robodojo_v3", "dexora_real_world"):
            info = json.loads(
                (env.nav_root / "按任务" / ds_name / "数据集信息.json").read_text(encoding="utf-8")
            )
            assert info["data_origin"] == "开源下载"
            assert info.get("robot_model")
            assert isinstance(info.get("fps"), int) and info["fps"] > 0
            assert info.get("scene")
            assert info.get("tasks")
            assert info.get("subtask_notes")
            fields = cast(list[dict[str, object]], info["fields"])
            non_size_filled = [
                f for f in fields if f["number"] != 4 and str(f["value_markdown"]).strip()
            ]
            assert len(non_size_filled) == 13

            prov = json.loads(
                (env.nav_root / "按任务" / ds_name / "来源.json").read_text(encoding="utf-8")
            )
            lineage = cast(list[dict[str, object]], prov["lineage"])
            assert len(lineage) == 1
            assert lineage[0]["kind"] == "下载"


def test_enrich_metadata_job_backfills_sparse_entries_preserves_manual_and_size_and_syncs_replicas(
    tmp_path: Path,
) -> None:
    """契约：dataset_enrich_metadata 无损补齐存量空白数据集、保留人工字段与第4项大小、同步按格式副本与索引。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root = env.make_root("nas_platform")
        ds_dir = _write_rich_v3_lerobot(
            root / "Galbot_G1_clear_table_trash_1",
            robot_type=None,
            fps=30,
            tasks=("Move to the front of the table and place the trash into the trash bin.",),
            with_receipt_repo="Galbot/Galbot_G1_clear_table_trash_1",
        )

        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-42",
            name="Galbot_G1_clear_table_trash_1",
            links={"原始数据": ds_dir},
            format_entry_rel="按格式/lerobot/3.0/Galbot_G1_clear_table_trash_1",
        )
        canonical_info_path = (
            env.nav_root / "按任务" / "Galbot_G1_clear_table_trash_1" / "数据集信息.json"
        )
        replica_info_path = (
            env.nav_root
            / "按格式"
            / "lerobot"
            / "3.0"
            / "Galbot_G1_clear_table_trash_1"
            / "数据集信息.json"
        )
        size_text = "12.34 GB（12,340,000,000 B；LeRobot 只计 parquet、mp4 和 meta，其他格式计全部文件；统计于 2026-12-06）"
        manual_task_note = "人工核验备注：银河通用 G1 桌面垃圾清理。"
        sparse_info = json.loads(canonical_info_path.read_text(encoding="utf-8"))
        for f in sparse_info["fields"]:
            if f["number"] == 4:
                f["value_markdown"] = size_text
            elif f["number"] == 6:
                f["value_markdown"] = manual_task_note
            else:
                f["value_markdown"] = ""
        sparse_info.pop("robot_model", None)
        sparse_info.pop("tasks", None)
        sparse_info["data_origin"] = "未知"
        sparse_info["scene"] = []
        encoded = json.dumps(sparse_info, ensure_ascii=False, indent=2) + "\n"
        canonical_info_path.write_text(encoded, encoding="utf-8")
        replica_info_path.write_text(encoded, encoding="utf-8")

        submit_resp = env.api.client.post(
            "/api/jobs",
            json={
                "type_name": DATASET_ENRICH_METADATA_TYPE,
                "parameters": {"dataset_id": "dataset-42", "overwrite": False},
            },
        )
        assert submit_resp.status_code == 201, submit_resp.text
        enrich_job = env.run_queued_job(int(submit_resp.json()["job_id"]))
        assert enrich_job.summary is not None and enrich_job.summary.outcome is JobOutcome.SUCCEEDED

        after_canonical_raw = canonical_info_path.read_text(encoding="utf-8")
        after_replica_raw = replica_info_path.read_text(encoding="utf-8")
        assert after_canonical_raw == after_replica_raw

        after_info = json.loads(after_canonical_raw)
        assert after_info["robot_model"] == "Galbot G1"
        assert after_info["fps"] == 30
        assert after_info["data_origin"] == "开源下载"
        assert "tabletop" in after_info["scene"]
        assert "tidy" in after_info["tasks"]
        assert "place the trash" in after_info["subtask_notes"]

        by_num = {int(f["number"]): str(f["value_markdown"]) for f in after_info["fields"]}
        assert by_num[4] == size_text
        assert by_num[6] == manual_task_note
        for num in range(1, 15):
            assert by_num[num].strip(), f"第 {num} 项在补全后不应为空"

        prov = json.loads(
            (env.nav_root / "按任务" / "Galbot_G1_clear_table_trash_1" / "来源.json").read_text(
                encoding="utf-8"
            )
        )
        assert len(prov["lineage"]) == 1
        assert prov["lineage"][0]["kind"] == "下载"

        with session_scope(env.api.engine, read_only=True) as session:
            row = session.scalar(select(DatasetRow).where(DatasetRow.dataset_id == "dataset-42"))
            assert row is not None
            assert row.robot_model == "Galbot G1"
            assert row.fps == 30
            assert row.data_origin == "open_source"
            assert "tidy" in row.tasks
            assert "tabletop" in row.scene


def test_extract_profile_short_circuits_uuid_episode_containers(tmp_path: Path) -> None:
    """契约：面对含海量 UUID 轨迹子目录的非 LeRobot 多任务容器（如 EgoSuite），有界探测自动短路且完整生成 13 项。"""
    ego_root = tmp_path / "EgoSuite-LightWheel"
    for task_idx, task_name in enumerate(
        ("Fold_Shirts_On_Bed", "Wash_Dishes_In_Kitchen", "Arrange_Cups_On_Table")
    ):
        for ep_idx in range(120):
            ep_uuid = f"{task_idx:08x}-1234-4abc-8def-{ep_idx:012x}"
            (ego_root / task_name / ep_uuid).mkdir(parents=True, exist_ok=True)
    (ego_root / ".gitattributes").write_text("*.mp4 filter=lfs\n", encoding="utf-8")

    profile = extract_dataset_profile(
        (ego_root,),
        dataset_name="EgoSuite-LightWheel",
        now_iso="2026-12-07T00:00:00Z",
    )

    assert "人体穿戴" in profile.robot_model
    assert profile.fps is None
    assert "human_demo" in profile.tasks
    assert "fold" in profile.tasks
    assert "Fold_Shirts_On_Bed" in profile.subtask_notes
    assert all(val.strip() for val in profile.fields.values())
    assert len(profile.fields) == 13
