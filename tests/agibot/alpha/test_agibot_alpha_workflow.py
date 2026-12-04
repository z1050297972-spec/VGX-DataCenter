"""工单 01 真实 seam 清单：临时登记根、假导航层、自造微型数据，禁止访问生产数据。

正向链从详情操作/API 排真实 worker 作业，通过只读沙箱及真实 Alpha 工具，
经暂存验证到逐任务入库与血缘；不能用 mock 结果替代。A4 到 A6 先记录旧接线的失败证据。
"""

import hashlib
import json
import logging
import os
import shutil
from pathlib import Path
from statistics import mean
from subprocess import CalledProcessError
from typing import Literal

import pytest
from pydantic import SecretStr, ValidationError

from rdp.api.agibot_workflow import ConfirmBody, PreviewBody
from rdp.jobs.conversion import _cleaning_child
from rdp.jobs.conversion.ingest_models import APPLY_TYPE, CHECK_TYPE
from tests.accounts.account_api_support import add_actor
from tests.agibot.alpha.alpha_managed_support import (
    API,
    Managed,
    check_frozen_inputs,
    inventory,
    shift_video_clock,
)
from tests.agibot.alpha.alpha_managed_support import managed as managed
from tests.agibot.alpha.alpha_workflow_support import alpha_raw as alpha_raw
from tests.agibot.alpha.alpha_workflow_support import probe, product, stage


def test_a1_detail_requires_depth_and_rejects_overrides() -> None:
    """未选、null、未知选项、任务/子集/原集/型号/区间/输出覆盖均拒绝；详情无对应控件。"""
    for depth in (None, "", "auto", True):
        with pytest.raises(ValidationError):
            PreviewBody.model_validate({"depth": depth})
    with pytest.raises(ValidationError):
        PreviewBody.model_validate({})
    for key in ("task", "source_ids", "episodes", "model", "ranges", "output"):
        with pytest.raises(ValidationError):
            PreviewBody.model_validate({"depth": "keep", key: []})
        with pytest.raises(ValidationError):
            ConfirmBody.model_validate({"report_sha256": "a" * 64, key: []})


@pytest.mark.parametrize("depth", ["keep", "remove"])
def test_a1_real_worker_tool_to_independent_lineage(depth: str, managed: Managed) -> None:
    """两策略分别从登记微型归档的详情/API 经真实 worker、真实工具、检查到整批单一派生数据集与逐任务血缘。

    以原夹具的 RGB、H5 与 16 位深度像素为独立对照，观察实际准备成员、产物特征及内容。
    """
    identifier, view = managed.preview(depth)
    assert view["report"]["executable_ids"] == ["327", "475"], view["report"]["tasks"]
    managed.run(managed.confirm(identifier, view["report_sha256"]))
    for outcome in managed.statuses(identifier).values():
        managed.run(outcome["conversion_job_id"])
    for job in managed.queued(CHECK_TYPE):
        managed.run(job)
    for job in managed.queued(APPLY_TYPE):
        managed.run(job)
    nav_root = managed.deps.rescan.nav_root
    batch_entry = nav_root / "按任务/agibot_world_alpha_lerobot"
    assert batch_entry.is_dir()
    lineage_records = json.loads((batch_entry / "来源.json").read_bytes())["lineage"]
    assert len(lineage_records) == 2
    by_task = {
        json.loads(item["parameters"]["workflow"])["task_id"]: item for item in lineage_records
    }
    for task, outcome in managed.statuses(identifier).items():
        assert outcome["status"] == "ingested", outcome
        root = managed.output / "转换" / f"move__task_{task}"
        info = json.loads((root / "meta/info.json").read_bytes())
        assert ("observation.images.cam_top_depth" in info["features"]) == (depth == "keep")
        assert info["codebase_version"] == "v2.1"
        assert not (nav_root / "按任务" / root.name).exists()
        binding = json.loads(by_task[task]["parameters"]["workflow"])
        assert (binding["report_sha256"], binding["task_id"], binding["depth"]) == (
            view["report_sha256"],
            task,
            depth,
        )
    manifest = json.loads((batch_entry / "原始路径.json").read_bytes())
    assert [link["source_path"] for link in manifest["links"]] == [str(managed.output / "转换")]
    assert {s["direct_path"] for s in manifest["sources"]} == {
        str(managed.output / "转换/move__task_327"),
        str(managed.output / "转换/move__task_475"),
    }
    subtasks = json.loads((batch_entry / "子任务.json").read_bytes())
    assert subtasks["task_count"] == 2
    assert {item["task_key"] for item in subtasks["tasks"]} == {"task_327", "task_475"}
    replica = nav_root / "按格式/lerobot/2.1/agibot_world_alpha_lerobot"
    assert len(json.loads((replica / "原始路径.json").read_bytes())["sources"]) == 2
    assert json.loads((replica / "子任务.json").read_bytes())["task_count"] == 2

    # 普通成员能读同一份结果，但不能经专用写接口提交任何作业。
    add_actor(managed.api)
    assert managed.api.login("member", SecretStr("member-updated-value")).status_code == 200
    for path in ("report", "tasks"):
        assert managed.api.client.get(f"{API}/{identifier}/{path}").status_code == 200
    assert (
        managed.api.client.post(
            f"{API}/{identifier}/confirm", json={"report_sha256": view["report_sha256"]}
        ).status_code
        == 403
    )
    assert (
        managed.api.client.post(
            f"{API}/datasets/dataset-31/preview", json={"depth": depth}
        ).status_code
        == 403
    )


def test_a2_discovers_both_robot_configurations(alpha_raw: Path, tmp_path: Path) -> None:
    """同报告发现普通任务及 475，核对配置全文和摘要、状态/动作维度分别为 20/22、30/32。"""
    assert stage(alpha_raw, tmp_path, "keep", "discover") == ["327", "475"]
    for task, dims in (("327", (20, 22)), ("475", (30, 32))):
        stage(alpha_raw, tmp_path, "keep", "prepare", task_id=task)
        plan = json.loads(
            Path(stage(alpha_raw, tmp_path, "keep", "plan", task_id=task)).read_bytes()
        )
        features = plan["preview"]["feature_names"]
        assert (len(features["observation.state"]), len(features["action"])) == dims
        assert (
            plan["preview"]["robot_config"]["sha256"]
            == hashlib.sha256(plan["config"].encode()).hexdigest()
        )


def test_a3_resumes_only_verified_preparations(alpha_raw: Path, tmp_path: Path) -> None:
    """混合已解压、观测归档及 H5/本体归档只在作业暂存按需准备，中断后只复用有效完成项。

    验证原生项不解压、本体归档可直读；错作业、源、深度、缺成员或伪标记不能当完成。
    """
    marker = Path(stage(alpha_raw, tmp_path, "keep", "prepare", task_id="475"))
    stamp = marker.stat().st_mtime_ns
    assert (
        Path(stage(alpha_raw, tmp_path, "keep", "prepare", task_id="475")).stat().st_mtime_ns
        == stamp
    )
    assert not (tmp_path / "prepared/proprio_stats").exists()
    with pytest.raises(CalledProcessError):
        stage(alpha_raw, tmp_path, "remove", "prepare", task_id="475")
    depth = tmp_path / "prepared/observations/475/2/depth/head_depth_000050.png"
    depth.write_bytes(bytes(depth.stat().st_size))
    with pytest.raises(CalledProcessError):
        stage(alpha_raw, tmp_path, "keep", "prepare", task_id="475")


def test_a4_executes_frozen_trim_not_preview_input_length(alpha_raw: Path, tmp_path: Path) -> None:
    """真实工具生成一个实际裁剪集和一个未裁集；按夹具帧标识核对计划、源相对时间及产物。

    裁前数大于计划裁后数，闭区间两端均删除，仅报告区间仍在；未裁视频逐字节一致。
    执行只消费同一原生计划，不能再规划；保留接线前失败输出作为回归基线。
    """
    task = {"task_id": "327"}
    stage(alpha_raw, tmp_path, "remove", "prepare", **task)
    plan = Path(stage(alpha_raw, tmp_path, "remove", "plan", **task))
    frozen = json.loads(plan.read_bytes())
    first, second, third = frozen["episodes"]
    assert (first["raw_length"], first["length"], first["deleted_ranges"]) == (181, 75, [[0, 105]])
    assert first["kept_indices"] == list(range(106, 181))
    assert second["kept_indices"] == list(range(60))
    assert third["reported_static_ranges"] and third["length"] == 201
    product = Path(
        stage(
            alpha_raw,
            tmp_path,
            "remove",
            "convert",
            plan=str(plan),
            plan_sha256=hashlib.sha256(plan.read_bytes()).hexdigest(),
        )
    )
    old = _cleaning_child._check(product, [181, 60, 201])  # pyright: ignore[reportPrivateUsage] # 理由：留存既有接线的回归对照。
    assert old == "episode 0 帧数 75，预览 181"
    logging.info(
        "A4 legacy _check: %s; frozen kept: %s..%s",
        old,
        first["kept_indices"][0],
        first["kept_indices"][-1],
    )
    source_video = alpha_raw / "observations/327/2/videos/head_color.mp4"
    assert (
        product / "videos/chunk-000/observation.images.top_head/episode_000001.mp4"
    ).read_bytes() == source_video.read_bytes()
    stage(alpha_raw, tmp_path, "remove", "verify", plan=str(plan), output=str(product))


@pytest.mark.parametrize("mutation", ["swap_frames", "replace_frame", "swap_episodes"])
def test_a5_rejects_equal_count_wrong_identity(
    mutation: str, alpha_raw: Path, tmp_path: Path
) -> None:
    """在真实暂存注入等长交换或替换，保留计数和自报标签但改变内容或原集；必须拒绝入库。"""
    plan, out = product(alpha_raw, tmp_path, "remove", "327")
    probe(out, mutation)
    old = _cleaning_child._check(out, [75, 60, 201])  # pyright: ignore[reportPrivateUsage] # 理由：同数错帧须由旧核验实测放行。
    assert old is None
    logging.info("A5 %s legacy _check: %s", mutation, old)
    with pytest.raises(CalledProcessError):
        stage(alpha_raw, tmp_path, "remove", "verify", plan=str(plan), output=str(out))


def test_a6_keeps_exact_ns_subtasks_actions_and_statistics(alpha_raw: Path, tmp_path: Path) -> None:
    """按手算的保留原帧，验证大于 2^53 且相邻低位不同的 int64 纳秒与标准时间分别正确。

    比对逐帧 subtask_index、meta/subtasks.jsonl 词表、跨删除边界的 action_config 及源区间，
    用夹具手算的非恒定状态动作和深度统计核对逐集及汇总值，不采信产物自报期望。
    """
    plan, out = product(alpha_raw, tmp_path, "keep", "327")
    stage(alpha_raw, tmp_path, "keep", "verify", plan=str(plan), output=str(out))
    actual = probe(out, "inspect")
    assert actual["ns"] == [1700000000000000001 + i * 33333333 for i in range(106, 181)]
    assert actual["clock"] == pytest.approx([i / 30 for i in range(75)])
    assert actual["subtasks"] == [0] * 71 + [-1] * 4
    rows = [json.loads(row) for row in (out / "meta/episodes.jsonl").read_text().splitlines()]
    segment = rows[0]["action_config"][0]
    assert (
        segment["source_start_frame"],
        segment["source_end_frame"],
        segment["start_frame"],
        segment["end_frame"],
    ) == (1, 176, 0, 70)
    stats = [
        json.loads(row)["stats"]
        for row in (out / "meta/episodes_stats.jsonl").read_text().splitlines()
    ]
    expected = [1 + max(0, i - 120) * 0.02 for i in range(106, 181)]
    assert stats[0]["observation.state"]["mean"][0] == pytest.approx(mean(expected))
    assert stats[0]["observation.images.cam_top_depth"]["mean"][0][0][0] == pytest.approx(
        (1200 + 143 + 7.5) / 1000
    )
    probe(out, "timestamp_ns")
    old = _cleaning_child._check(out, [75, 60, 201])  # pyright: ignore[reportPrivateUsage] # 理由：旧核验不能发现纳秒低位被改。
    assert old is None
    logging.info("A6 +1 ns legacy _check: %s; original ns: %s", old, actual["ns"][0])
    with pytest.raises(CalledProcessError):
        stage(alpha_raw, tmp_path, "keep", "verify", plan=str(plan), output=str(out))


def test_a7_conflict_id_preserves_episode_ownership(alpha_raw: Path, tmp_path: Path) -> None:
    """不同 ID 使用同 task_name 和重叠原集编号；预览消歧拟名与两份独立产物一致且无覆盖。"""
    for task in ("327", "475"):
        base = tmp_path / task
        base.mkdir()
        plan, out = product(alpha_raw, base, "remove", task)
        assert json.loads(plan.read_bytes())["dataset_name"] == out.name == f"move__task_{task}"
        mapping = [
            json.loads(row) for row in (out / "meta/agibot_episodes.jsonl").read_text().splitlines()
        ]
        assert all(row["agibot_task_id"] == int(task) for row in mapping)
        assert any(row["agibot_episode_id"] == 2 for row in mapping)


@pytest.mark.parametrize("gate", ["confirm", "execute"])
def test_a8_stale_whole_report_is_rejected(
    gate: Literal["confirm", "execute"], managed: Managed
) -> None:
    """确认和执行前分别拒绝已过期或被替换的整份报告。

    各关口独立检测源路径、大小、纳秒 mtime 及控制文件内容变化；旧确认不能自动重算。
    """
    identifier, view = managed.preview("remove")
    digest = view["report_sha256"]
    if gate == "execute":
        managed.run(managed.confirm(identifier, digest))
    check_frozen_inputs(managed, identifier, view, gate)
    # 保持长度，只改纳秒 mtime；新版不读取标注字节来计算源身份。
    annotation = managed.raw / "task_info/task_327.json"
    st = annotation.stat()
    annotation.write_bytes(annotation.read_bytes().replace(b"Move", b"Same"))
    os.utime(annotation, ns=(st.st_atime_ns, st.st_mtime_ns + 1))
    if gate == "confirm":
        job = managed.confirm(identifier, digest)
    else:
        job = managed.statuses(identifier)["327"]["conversion_job_id"]
    failure = managed.run(job, success=False)
    assert any("重新预览" in d.actual for group in failure.diagnostics for d in group.samples)
    assert not (managed.output / "转换").exists()


def test_a9_task_block_failure_success_are_isolated(managed: Managed) -> None:
    """一任务含坏集则全阻断；另两个中一个运行失败，另一个独立四层检查、入库且血缘完整。

    断言阻断任务无启动、失败任务留暂存、无两者的导航入口；全阻断的报告不能整份确认。
    """
    # 标注含原集但没有数据，整任务应阻断，其他二项仍有独立的转换编号。
    (managed.raw / "task_info/task_328.json").write_bytes(
        (managed.raw / "task_info/task_327.json").read_bytes()
    )
    identifier, view = managed.preview("remove")
    assert view["report"]["executable_ids"] == ["327", "475"]
    managed.run(managed.confirm(identifier, view["report_sha256"]))
    tasks = managed.statuses(identifier)
    assert tasks["328"]["status"] == "blocked" and tasks["328"]["conversion_job_id"] is None
    failed = tasks["327"]["conversion_job_id"]
    stage = managed.output / "暂存/转换" / str(failed)
    stage.mkdir(parents=True)
    (stage / "已有证据").touch()
    managed.run(failed, success=False)
    managed.run(tasks["475"]["conversion_job_id"])
    for kind in (CHECK_TYPE, APPLY_TYPE):
        (job,) = managed.queued(kind)
        managed.run(job)
    tasks = managed.statuses(identifier)
    assert [tasks[t]["status"] for t in ("327", "328", "475")] == ["failed", "blocked", "ingested"]
    assert (stage / "已有证据").is_file()
    assert list((managed.output / "转换").iterdir()) == [managed.output / "转换/move__task_475"]
    nav_root = managed.deps.rescan.nav_root
    assert not (nav_root / "按任务/move__task_475").exists()
    assert not (nav_root / "按任务/move__task_327").exists()
    batch_entry = nav_root / "按任务/agibot_world_alpha_lerobot"
    lineage = json.loads((batch_entry / "来源.json").read_bytes())["lineage"]
    assert len(lineage) == 1
    assert json.loads(lineage[0]["parameters"]["workflow"])["task_id"] == "475"
    subtasks = json.loads((batch_entry / "子任务.json").read_bytes())
    assert subtasks["task_count"] == 1 and subtasks["tasks"][0]["task_key"] == "task_475"
    # 移除微型夹具中的观测（仍保留标注），下一份全阻断报告也必须可读。
    shutil.rmtree(managed.raw / "observations")
    (managed.raw / "observations").mkdir()
    blocked, report = managed.preview("keep")
    assert report["report"]["executable_ids"] == []
    assert (
        managed.api.client.post(
            f"{API}/{blocked}/confirm", json={"report_sha256": report["report_sha256"]}
        ).status_code
        == 409
    )


def test_a10_depth_policy_validates_both_directions(alpha_raw: Path, tmp_path: Path) -> None:
    """选择 keep 后单集缺深度自动剔除并保留其余集深度，全任务无深度则整任务阻断不降级。

    remove 时残留深度文件、列、特征或统计即拒绝；两策略均核对 RGB、状态、动作未损坏。
    """
    raw = tmp_path / "raw"
    shutil.copytree(alpha_raw, raw)
    (raw / "observations/327/1/depth/head_depth_000012.png").unlink()
    partial = json.loads(Path(stage(raw, tmp_path, "keep", "plan", task_id="327")).read_bytes())
    assert not partial["blocked"]
    assert partial["excluded_episodes"] == ["1"]
    assert [ep["episode_id"] for ep in partial["episodes"]] == ["2", "3"]
    assert partial["preview"]["episodes"][0]["problems"]
    # 若全部集在 keep 模式下都缺深度，整任务必须阻断，不能静默降级为 remove。
    for eid in ("2", "3"):
        shutil.rmtree(raw / f"observations/327/{eid}/depth")
    blocked_dir = tmp_path / "all-no-depth"
    blocked_dir.mkdir()
    blocked = json.loads(Path(stage(raw, blocked_dir, "keep", "plan", task_id="327")).read_bytes())
    assert blocked["blocked"] and set(blocked["excluded_episodes"]) == {"1", "2", "3"}
    plan, out = product(raw, tmp_path, "remove", "327")
    _reject_depth_mutations(raw, tmp_path, "remove", plan, out)
    keep = tmp_path / "keep"
    keep.mkdir()
    keep_plan, kept = product(alpha_raw, keep, "keep", "475")
    stage(alpha_raw, keep, "keep", "verify", plan=str(keep_plan), output=str(kept))
    _reject_depth_mutations(alpha_raw, keep, "keep", keep_plan, kept)
    (out / "depth.png").write_bytes(b"residue")
    with pytest.raises(CalledProcessError):
        stage(raw, tmp_path, "remove", "verify", plan=str(plan), output=str(out))


def test_partial_missing_observations_excludes_bad_episodes_and_ingests_healthy(
    managed: Managed,
) -> None:
    """验证契约：任务缺少部分观测集时自动剔除缺失集，放行完好集完成转换、核验、入库与血缘记录。"""
    shutil.rmtree(managed.raw / "observations/327/1")
    identifier, view = managed.preview("remove")
    report = view["report"]
    assert report["executable_ids"] == ["327", "475"], report["tasks"]
    task_327 = next(t for t in report["tasks"] if t["task_id"] == "327")
    assert task_327["blockers"] == []
    assert "自动剔除缺失/异常 1 集（保留 2 集）" in task_327["preparation"]
    assert task_327["before_frames"] == 60 + 201
    assert task_327["after_frames"] == 60 + 201
    by_ep = {ep["source_episode_id"]: ep for ep in task_327["episodes"]}
    assert by_ep["1"]["blockers"] and by_ep["1"]["kept_indices"] is None
    assert not by_ep["2"]["blockers"] and not by_ep["3"]["blockers"]

    managed.run(managed.confirm(identifier, view["report_sha256"]))
    for outcome in managed.statuses(identifier).values():
        managed.run(outcome["conversion_job_id"])
    for kind in (CHECK_TYPE, APPLY_TYPE):
        for job in managed.queued(kind):
            managed.run(job)
    assert managed.statuses(identifier)["327"]["status"] == "ingested"
    root = managed.output / "转换/move__task_327"
    info = json.loads((root / "meta/info.json").read_bytes())
    assert info["total_episodes"] == 2 and info["total_frames"] == 261
    nav_root = managed.deps.rescan.nav_root
    assert not (nav_root / "按任务/move__task_327").exists()
    lineage_records = json.loads(
        (nav_root / "按任务/agibot_world_alpha_lerobot/来源.json").read_bytes()
    )["lineage"]
    lineage = next(
        item
        for item in lineage_records
        if json.loads(item["parameters"]["workflow"])["task_id"] == "327"
    )
    binding = json.loads(lineage["parameters"]["workflow"])
    assert binding["original_episodes"] == ["2", "3"]
    assert binding["excluded_episodes"] == ["1"]


def _reject_depth_mutations(raw: Path, base: Path, depth: str, plan: Path, out: Path) -> None:
    """还原每次注入的独立缺陷，确保文件、物理内容、特征声明与统计各自受到核验。"""
    field = "observation.images.cam_top_depth"
    parquet = out / "data/chunk-000/episode_000000.parquet"
    original = parquet.read_bytes()
    for mode in ("depth_swap", "depth_precision") if depth == "keep" else ("residual_column",):
        probe(out, mode)
        with pytest.raises(CalledProcessError):
            stage(raw, base, depth, "verify", plan=str(plan), output=str(out))
        parquet.write_bytes(original)
    for name in ("info", "stats"):
        path = out / "meta" / f"{name}.json"
        before = path.read_bytes()
        data = json.loads(before)
        entries = data["features"] if name == "info" else data
        if depth == "keep":
            del entries[field]
        else:
            entries[field] = entries["observation.state"]
        path.write_text(json.dumps(data))
        with pytest.raises(CalledProcessError):
            stage(raw, base, depth, "verify", plan=str(plan), output=str(out))
        path.write_bytes(before)


def test_a11_ingest_warning_requires_separate_confirmation(managed: Managed) -> None:
    """各任务独立四层检查：失败留暂存；警告须另行人工确认后才允许 worker 入库追加血缘。

    确认前无导航和最终产物，不能用预览确认、工具 publish 或其他任务的警告确认绕过。
    """
    # 第二任务使用相同编码的原生观测和自己的灵巧手 H5，两个偏差都经过真实工具验证。
    first = managed.raw / "observations/327/2"
    second = managed.raw / "observations/475/2"
    (second.parent / "fixture.tar").unlink()
    shutil.copytree(first, second)
    shift_video_clock(first / "videos/head_color.mp4", 1)
    shift_video_clock(second / "videos/head_color.mp4", 2)
    identifier, view = managed.preview("remove")
    managed.run(managed.confirm(identifier, view["report_sha256"]))
    tasks = managed.statuses(identifier)
    for item in tasks.values():
        managed.run(item["conversion_job_id"])
    # 一帧偏差属于非阻断警告，目标空闲时自动排队入库；两帧偏差在视频层硬拒绝并保留暂存。
    stage = managed.output / "暂存/转换" / str(tasks["475"]["conversion_job_id"]) / "out"
    warning_job, rejected_job = managed.queued(CHECK_TYPE)
    managed.run(warning_job)
    managed.run(rejected_job, success=False)
    tasks = managed.statuses(identifier)
    assert tasks["327"]["status"] == "ingest_pending" and tasks["475"]["status"] == "failed", tasks
    (auto_apply,) = managed.queued(APPLY_TYPE)
    assert [layer["result"] for layer in tasks["475"]["check"]["layers"]] == [
        "通过",
        "通过",
        "不通过",
        "未检查",
    ]
    assert tasks["327"]["check_job_id"] == str(warning_job)
    assert stage.exists()
    managed.run(auto_apply)
    assert managed.statuses(identifier)["327"]["status"] == "ingested"


def test_a12_readonly_sandbox_preserves_source_and_existing_outputs(
    managed: Managed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式启用 bwrap 沙箱时，流程前后用无 atime 副作用的清点对照源与模拟已入库树的名称、内容、元数据及 atime。

    审核受管命令与实际写入只在作业暂存及受控新产物，工具安装目录只读，不运行源清理。
    """
    monkeypatch.setenv("RDP_ENABLE_SANDBOX", "1")
    existing = managed.output / "转换/原有产物"
    existing.mkdir(parents=True)
    (existing / "内容").write_bytes(b"existing")
    # 置旧访问时间，即使底层为 relatime，意外的普通读取也能被检出。
    for root in (existing, managed.raw):
        for path in [*root.rglob("*"), root]:
            os.utime(path, ns=(1, path.stat().st_mtime_ns))
    before = [inventory(root) for root in (existing, managed.raw)]
    identifier, view = managed.preview("remove")
    managed.run(managed.confirm(identifier, view["report_sha256"]))
    for row in managed.statuses(identifier).values():
        managed.run(row["conversion_job_id"])
        for kind in (CHECK_TYPE, APPLY_TYPE):
            (job,) = managed.queued(kind)
            managed.run(job)
    assert before == [inventory(root) for root in (existing, managed.raw)]
    assert {p.name for p in managed.output.iterdir()} == {"暂存", "转换"}
    assert {p.name for p in existing.parent.iterdir()} == {
        "原有产物",
        "move__task_327",
        "move__task_475",
    }


def test_alpha_custom_target_dir_and_staging_cleanup(managed: Managed) -> None:
    """验证契约：Alpha 支持自定义输出存储根与目标目录，每任务独立落盘并在入库后清理暂存。"""
    identifier, view = managed.preview("remove")
    for bad in ("/abs", "../escape", "a/../b", " ", "a\\b"):
        assert (
            managed.api.client.post(
                f"{API}/{identifier}/confirm",
                json={"report_sha256": view["report_sha256"], "target_dir": bad},
            ).status_code
            == 422
        )
    confirm = managed.post(
        f"{API}/{identifier}/confirm",
        {
            "report_sha256": view["report_sha256"],
            "output_root": "nas",
            "target_dir": "agibot_world_alpha",
        },
    )
    managed.run(confirm)
    for outcome in managed.statuses(identifier).values():
        managed.run(outcome["conversion_job_id"])
    for job in managed.queued(CHECK_TYPE):
        managed.run(job)
    for job in managed.queued(APPLY_TYPE):
        managed.run(job)
    for task, outcome in managed.statuses(identifier).items():
        assert outcome["status"] == "ingested", outcome
        dest = managed.output / "agibot_world_alpha" / f"move__task_{task}"
        assert (dest / "meta/info.json").is_file()
        assert (dest / "data").is_dir() and (dest / "videos").is_dir()
    assert not (managed.output / "转换").exists()
    assert not (managed.output / "暂存/工作流" / str(identifier)).exists()
    assert list((managed.output / "暂存/转换").glob("*")) == []
    # 自定义目录名与原输入数据集 agibot_world_alpha 同名时自动加 _lerobot，不动原集且整批合入单一派生数据集。
    nav_root = managed.deps.rescan.nav_root
    assert not (nav_root / "按任务/move__task_327").exists()
    assert not (nav_root / "按任务/move__task_475").exists()
    batch_entry = nav_root / "按任务/agibot_world_alpha_lerobot"
    assert (batch_entry / "原始数据").readlink() == managed.output / "agibot_world_alpha"
    manifest = json.loads((batch_entry / "原始路径.json").read_bytes())
    assert len(manifest["sources"]) == 2
    subtasks = json.loads((batch_entry / "子任务.json").read_bytes())
    assert subtasks["task_count"] == 2
    assert (nav_root / "按格式/lerobot/2.1/agibot_world_alpha_lerobot/原始路径.json").is_file()


def test_verify_rejects_corrupted_or_mismatched_video_streams(
    alpha_raw: Path, tmp_path: Path
) -> None:
    """验证契约：verify_product 基于 PyAV 流核验精准拒绝空文件、坏容器、缺视频流及帧数/分辨率/帧率/编码不符的坏片。"""
    plan, out = product(alpha_raw, tmp_path, "remove", "327")
    stage(alpha_raw, tmp_path, "remove", "verify", plan=str(plan), output=str(out))
    target_video = out / "videos/chunk-000/observation.images.top_head/episode_000000.mp4"
    original = target_video.read_bytes()
    for mode in ("video_short_frames", "video_wrong_resolution", "video_wrong_fps"):
        probe(out, mode)
        with pytest.raises(CalledProcessError):
            stage(alpha_raw, tmp_path, "remove", "verify", plan=str(plan), output=str(out))
        target_video.write_bytes(original)
    target_video.write_bytes(b"corrupted-mp4-header-payload")
    with pytest.raises(CalledProcessError):
        stage(alpha_raw, tmp_path, "remove", "verify", plan=str(plan), output=str(out))
    target_video.write_bytes(original)


def test_concurrent_multi_episode_conversion_is_deterministic(
    alpha_raw: Path, tmp_path: Path
) -> None:
    """验证契约：多 episode 并发转换与重复运行及单并发转换生成的 Parquet、视频与元数据字节严格确定一致。"""
    shared = tmp_path / "shared"
    shared.mkdir()
    stage(alpha_raw, shared, "remove", "prepare", task_id="327")
    raw_plan = Path(stage(alpha_raw, shared, "remove", "plan", task_id="327"))
    plan_data = json.loads(raw_plan.read_bytes())
    assert len(plan_data["episodes"]) == 3

    def _run_with_workers(tag: str, workers: int, *, verify: bool = False) -> Path:
        run_dir = tmp_path / tag
        run_dir.mkdir()
        (run_dir / "prepared").symlink_to(shared / "prepared", target_is_directory=True)
        custom = {**plan_data, "options": {**plan_data["options"], "workers": workers}}
        plan_file = run_dir / "plan-327.json"
        plan_file.write_text(
            json.dumps(custom, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )
        out_str = stage(
            alpha_raw,
            run_dir,
            "remove",
            "convert",
            plan=str(plan_file),
            plan_sha256=hashlib.sha256(plan_file.read_bytes()).hexdigest(),
        )
        out_path = Path(out_str)
        if verify:
            stage(alpha_raw, run_dir, "remove", "verify", plan=str(plan_file), output=str(out_path))
        return out_path

    concurrent_a = _run_with_workers("conc_a", 4, verify=True)
    concurrent_b = _run_with_workers("conc_b", 4)
    sequential = _run_with_workers("seq_1", 1)

    def _snapshot_bytes(root: Path) -> dict[str, bytes]:
        return {
            str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
        }

    snap_a = _snapshot_bytes(concurrent_a)
    snap_b = _snapshot_bytes(concurrent_b)
    snap_seq = _snapshot_bytes(sequential)
    assert snap_a == snap_b
    assert set(snap_a) == set(snap_seq)
    for rel_path, content in snap_a.items():
        if rel_path == "meta/agibot_conversion.json":
            conv_a = json.loads(content)
            conv_seq = json.loads(snap_seq[rel_path])
            assert conv_a["options"]["workers"] == 4 and conv_seq["options"]["workers"] == 1
            conv_a["options"]["workers"] = conv_seq["options"]["workers"] = 0
            assert conv_a == conv_seq
        else:
            assert content == snap_seq[rel_path], rel_path
