"""工单 03 的请求契约；跨进程验收使用与 A1 至 A12 相同的临时登记和只读工具。

业务验收清单：
- 临时重建仅链接登记的 task_info、H5 本体、无关 parameters 和重叠观测目录/归档。
- 仅选一个任务，检查实际清单、全局同名消歧及最终产物；不同源投影冲突须拒绝。
- 覆盖旧清单 1 MiB、16 MiB 边界，以及大小观测包的元数据准备和只读索引复用。
- 替换、追加、清空裁剪后核对新摘要、原帧、精确相对 ns、动作映射、跨集偏移和总帧。
- 用真实工具对新计划转换并逐帧验证；旧摘要、动作裁空、越界、重叠、余帧不足均被拒绝。
- 编辑失败、取消、并发编辑或确认后，文件和 SQLite 仍引用同一份有效报告。
- 详情页重开恢复、范围多选、时间与帧段展示、脏编辑禁确认和新摘要确认由页面测试验证。
"""

import hashlib
import json
import shutil
import tarfile
from importlib import import_module
from pathlib import Path
from subprocess import CalledProcessError

import pytest
from pydantic import ValidationError

from rdp.api.agibot_workflow import PreviewBody
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import ConflictError
from rdp.jobs.agibot_workflow import _identity
from rdp.jobs.agibot_workflow.edits import EditIntervalsBody
from rdp.jobs.conversion.ingest_models import APPLY_TYPE, CHECK_TYPE
from rdp.jobs.datasets.catalog import RESCAN_TYPE
from rdp.jobs.records import StateChange, transition_job
from rdp.jobs.types import JobState
from tests.agibot.alpha.alpha_managed_support import API, Managed
from tests.agibot.alpha.alpha_managed_support import managed as managed
from tests.agibot.alpha.alpha_workflow_support import alpha_raw as alpha_raw
from tests.agibot.alpha.alpha_workflow_support import stage


@pytest.mark.parametrize(
    "selection", [[], ["327", "327"], ["\uff13\uff12\uff17"], [327], ["327/1"], [True]]
)
def test_preview_rejects_invalid_task_numbers(selection: list[object]) -> None:
    """显式任务清单不能为空；编号只接受 ASCII 十进制文本，不从数字或路径隐式转换。"""
    with pytest.raises(ValidationError):
        PreviewBody.model_validate({"depth": "keep", "task_ids": selection})


@pytest.mark.parametrize("ranges", [[[True, 7]], [[0, 7.0]], [["0", 7]], [[0]], [[0, 7, 8]]])
def test_edit_requires_exact_integer_pairs(ranges: list[list[object]]) -> None:
    """端点必须是两个 JSON 整数，防止 bool、浮点数或字符串改变源帧位置。"""
    with pytest.raises(ValidationError):
        EditIntervalsBody.model_validate(
            {
                "report_sha256": "a" * 64,
                "edits": [{"task_id": "327", "source_episode_id": "2", "cut_ranges": ranges}],
            }
        )


def test_edit_empty_ranges_preserves_whole_episode() -> None:
    """单集裁剪可置空，但仍需指定编辑目标和完整摘要。"""
    body = EditIntervalsBody.model_validate(
        {
            "report_sha256": "a" * 64,
            "edits": [{"task_id": "327", "source_episode_id": "2", "cut_ranges": []}],
        }
    )
    assert body.edits[0].cut_ranges == ()
    with pytest.raises(ValidationError):
        EditIntervalsBody.model_validate({"report_sha256": "a" * 64, "edits": []})


@pytest.mark.parametrize("key", ["robot_model", "source_ids", "intervals", "output_version"])
def test_selecting_tasks_does_not_allow_other_overrides(key: str) -> None:
    """只新增任务选择，客户端不能替换工具配置、源编号、裁剪规则或输出格式。"""
    with pytest.raises(ValidationError):
        PreviewBody.model_validate({"depth": "remove", "task_ids": ["327"], key: []})


def _dataset31(managed: Managed) -> None:
    """临时导航按生产方式建索引：标注仅挂链接，观测同时登记目录和 tar。"""
    raw = managed.raw
    # 362 借用普通夹爪原集，475 保持灵巧手及归档本体。
    (raw / "observations/362").mkdir()
    with tarfile.open(raw / "observations/362/one.tar", "x") as tar:
        tar.add(raw / "observations/327/2", arcname="2")
    shutil.copytree(raw / "proprio_stats/327/2", raw / "proprio_stats/362/2")
    records = json.loads((raw / "task_info/task_327.json").read_bytes())
    (raw / "task_info/task_362.json").write_text(json.dumps([records[1]]))
    entries = [
        ("observations/327", "agibot_native"),
        ("proprio_stats/327", "hdf5"),
        ("observations/362", "agibot_native"),
        ("observations/362/one.tar", "archives"),
        ("proprio_stats/362", "hdf5"),
        ("observations/475", "agibot_native"),
        ("proprio_stats/fixture.tar", "archives"),
        ("parameters/unused.tar", "archives"),
    ]
    for path in managed.deps.rescan.nav_root.glob("**/agibot_world_alpha/原始路径.json"):
        document = json.loads(path.read_bytes())
        template = document["sources"][0]
        document["sources"] = [
            {
                **template,
                "source_id": f"src_{i:012x}",
                "format": fmt,
                "original_path": str(raw / name),
                "direct_path": str(raw / name),
                "entry_path": str(path.parent.relative_to(managed.deps.rescan.nav_root) / name),
            }
            for i, (name, fmt) in enumerate(entries, 1)
        ]
        path.write_text(json.dumps(document, ensure_ascii=False))
    scan = managed.deps.service.submit_system(
        RESCAN_TYPE, {"dataset_id": "dataset-31"}, now=managed.api.clock()
    )
    managed.run(scan.job_id)


def test_dataset31_registered_layout_and_selected_preview(managed: Managed) -> None:
    """目录和子 tar 只挂载一次；全库命名不随勾选变化，只冻结所选任务和共享输入。"""
    _dataset31(managed)
    endpoint = API + "/datasets/dataset-31"
    tasks = managed.api.client.get(endpoint + "/alpha-tasks").json()
    assert [t["task_id"] for t in tasks] == ["327", "362", "475"]
    assert (tasks[1]["source_count"], tasks[1]["has_native"], tasks[1]["has_archives"]) == (
        2,
        True,
        True,
    )
    assert tasks[2]["robot_model"] == "agibot_g1_dexhand"
    assert tasks[0]["task_name"] == "超市取货放入购物车"
    identifier = managed.post(endpoint + "/preview", {"depth": "remove", "task_ids": ["362"]})
    managed.run(identifier)
    view = managed.api.client.get(f"{API}/{identifier}/report").json()
    report = view["report"]
    assert report["executable_ids"] == report["selected_task_ids"] == ["362"], report
    assert report["tasks"][0]["output_dir"] == "move__task_362"
    assert {
        s["relative_path"].split("agibot_world_alpha/")[-1] for s in report["source"]["sources"]
    } == {
        "task_info",
        "observations/362",
        "observations/362/one.tar",
        "proprio_stats/362",
        "proprio_stats/fixture.tar",
    }
    assert "link:task_info" in {s["source_id"] for s in report["source"]["sources"]}
    managed.run(managed.confirm(identifier, view["report_sha256"]))
    outcomes = managed.statuses(identifier)
    assert set(outcomes) == {"362"}
    managed.run(outcomes["362"]["conversion_job_id"])
    for kind in (CHECK_TYPE, APPLY_TYPE):
        for queued in managed.queued(kind):
            managed.run(queued)
    assert managed.statuses(identifier)["362"]["status"] == "ingested"
    _, full = managed.preview("remove")
    assert full["report"]["executable_ids"] == ["327", "362", "475"]
    bad = managed.post(endpoint + "/preview", {"depth": "remove", "task_ids": ["999"]})
    managed.run(bad, success=False)


def test_edit_refreeze_converts_exact_frames_and_restores_jobs(managed: Managed) -> None:
    """从 HTTP 到真实转换和逐帧验证；旧摘要、过期编辑及已确认编辑均拒绝。"""
    endpoint = API + "/datasets/dataset-31"
    identifier = managed.post(endpoint + "/preview", {"depth": "remove", "task_ids": ["327"]})
    latest = endpoint + "/alpha-latest"
    assert managed.api.client.get(latest).json() == {
        "preview_job_id": str(identifier),
        "edit_job_id": None,
        "confirm_job_id": None,
    }
    managed.run(identifier)
    url = f"{API}/{identifier}"
    before = managed.api.client.get(url + "/report").json()
    assert before["report"]["executable_ids"] == ["327"], before
    old = before["report_sha256"]
    body = {
        "report_sha256": old,
        "edits": [
            {"task_id": "327", "source_episode_id": "1", "cut_ranges": [[0, 49], [120, 129]]}
        ],
    }
    edit = managed.post(url + "/edit-intervals", body)
    stale = managed.post(url + "/edit-intervals", body)
    managed.run(edit)
    managed.run(stale, success=False)
    after = managed.api.client.get(url + "/report").json()
    assert before["report"]["manifest_version"] == after["report"]["manifest_version"] == 3
    digest = after["report_sha256"]
    assert old != digest
    assert managed.api.client.post(url + "/confirm", json={"report_sha256": old}).status_code == 409
    task = after["report"]["tasks"][0]
    expected = [*range(50, 120), *range(130, 181)]
    assert task["episodes"][0]["kept_indices"] == expected
    assert task["after_frames"] == 382
    assert [
        (i["start_ns"], i["end_ns"], i["reason"])
        for i in task["episodes"][0]["intervals"]
        if i["action"] == "cut"
    ] == [
        (0, 49 * 33333333, "人工调整裁剪区间"),
        (120 * 33333333, 129 * 33333333, "人工调整裁剪区间"),
    ]
    confirm = managed.confirm(identifier, digest)
    managed.run(confirm)
    assert (
        managed.api.client.post(
            url + "/edit-intervals", json={**body, "report_sha256": digest}
        ).status_code
        == 409
    )
    assert managed.api.client.get(latest).json() == {
        "preview_job_id": str(identifier),
        "edit_job_id": str(stale),
        "confirm_job_id": str(confirm),
    }
    child = managed.statuses(identifier)["327"]["conversion_job_id"]
    managed.run(child)
    out = managed.output / "暂存/转换" / str(child) / "out"
    # 独立读取实际 parquet，而非工具计划或自报帧数。
    pq = import_module("pyarrow.parquet")
    sidecar = pq.read_table(out / "meta/agibot_timestamps.parquet").to_pydict()
    assert sidecar["source_frame_index"][:121] == expected
    assert sidecar["timestamp_ns"][:121] == [1700000000000000001 + i * 33333333 for i in expected]
    second = pq.read_table(
        out / "data/chunk-000/episode_000001.parquet", columns=["index"]
    ).to_pydict()
    assert second["index"] == list(range(121, 181))


def test_rejected_edits_preserve_original_report(managed: Managed) -> None:
    """越界、交叠、少于保留数、裁空动作、错误归属均失败；多任务批次没有部分提交。"""
    # 缩短原动作，使“动作被裁空”与“剩余帧不足”可独立判定。
    path = managed.raw / "task_info/task_327.json"
    items = json.loads(path.read_bytes())
    items[0]["label_info"]["action_config"][0]["end_frame"] = 10
    path.write_text(json.dumps(items))
    identifier, before = managed.preview("remove")
    base = managed.output / "暂存/工作流" / str(identifier)
    original = {
        name: (base / name).read_bytes()
        for name in ("report.json", "manifest.jsonl", "plans/327.json", "plans/475.json")
    }
    for tid, eid, ranges, reason in [
        ("327", "1", [[181, 181]], "越界"),
        ("327", "1", [[20, 30], [30, 40]], "重叠"),
        ("327", "1", [[0, 179]], "最少保留"),
        ("327", "1", [[0, 20]], "裁空"),
        ("327", "9", [], "可执行"),
    ]:
        job = managed.post(
            f"{API}/{identifier}/edit-intervals",
            {
                "report_sha256": before["report_sha256"],
                "edits": [
                    {"task_id": "475", "source_episode_id": "2", "cut_ranges": [[0, 2]]},
                    {"task_id": tid, "source_episode_id": eid, "cut_ranges": ranges},
                ],
            },
        )
        result = managed.run(job, success=False)
        assert reason in str(result.diagnostics), result.diagnostics
        assert managed.api.client.get(f"{API}/{identifier}/report").json() == before
        assert all((base / name).read_bytes() == data for name, data in original.items())


def test_manifest_binary_metadata_and_frozen_config_boundaries(tmp_path: Path) -> None:
    """小文件、16 MiB 内元数据及任意计划/配置按内容冻结；大二进制只记录大小和修改时间。"""
    roots = {label: tmp_path / label for label in ("source", "plans", "recipes")}
    for directory in roots.values():
        directory.mkdir()
    for label, name, size in [
        ("source", "small.tar", 1024**2),
        ("source", "large.h5", 1024**2 + 1),
        ("source", "labels.jsonl", 16 * 1024**2),
        ("source", "huge.json", 16 * 1024**2 + 1),
        ("plans", "327.json", 16 * 1024**2 + 1),
        ("recipes", "config.toml", 16 * 1024**2 + 1),
    ]:
        with (roots[label] / name).open("wb") as stream:
            stream.truncate(size)
    dest = tmp_path / "manifest.jsonl"
    digest, count = _identity.manifest(roots, dest)
    assert count == 6
    assert digest == hashlib.sha256(dest.read_bytes()).hexdigest()
    for line in dest.read_bytes().splitlines():
        label, root, name, size, mtime, identity = json.loads(line)
        if label == "source" and name in {"large.h5", "huge.json"}:
            assert identity == ["meta", size, mtime]
        else:
            with (Path(root) / name).open("rb") as stream:
                assert identity == hashlib.file_digest(stream, "sha256").hexdigest()


@pytest.mark.parametrize("large", [False, True])
def test_index_reused_and_large_archive_members_checked(
    alpha_raw: Path, tmp_path: Path, large: bool
) -> None:
    """大小观测包均不做成员哈希，后续工具阶段复用索引；解出文件大小不符仍拒绝。"""
    raw = tmp_path / "raw"
    shutil.copytree(alpha_raw, raw)
    archive = raw / "observations/475/fixture.tar"
    if large:
        with archive.open("ab") as stream:
            stream.truncate(64 * 1024**2 + 1)
    marker = Path(stage(raw, tmp_path, "keep", "prepare", task_id="475"))
    cache = tmp_path / "prepared/.tar_index"
    files = sorted(cache.glob("*.json"))
    assert len(files) == 2
    assert any(f.name.startswith("obs-475-") for f in files)
    stamps = {f: f.stat().st_mtime_ns for f in files}
    native = Path(stage(raw, tmp_path, "keep", "plan", task_id="475"))
    out = stage(
        raw,
        tmp_path,
        "keep",
        "convert",
        plan=str(native),
        plan_sha256=hashlib.sha256(native.read_bytes()).hexdigest(),
    )
    stage(raw, tmp_path, "keep", "verify", plan=str(native), output=out)
    assert not list(tmp_path.glob("*/index/*.json"))
    assert {f: f.stat().st_mtime_ns for f in files} == stamps
    evidence = json.loads(marker.read_bytes())
    assert evidence["members"]
    assert all(expected is None for _, _, _, expected in evidence["members"])
    Path(evidence["members"][0][0]).write_bytes(b"")
    with pytest.raises(CalledProcessError):
        stage(raw, tmp_path, "keep", "prepare", task_id="475")


def test_virtual_overlap_requires_same_physical_subtree(tmp_path: Path) -> None:
    """按任一登记顺序去重真实父子；不同存储目录的同一虚拟后缀必须拒绝。"""
    parent = tmp_path / "disk/observations/362"
    archive = parent / "one.tar"
    assert _identity.bindings({"child": archive, "parent": parent}) == {
        Path("observations/362"): parent
    }
    assert _identity.bindings({"parent": parent, "child": archive}) == {
        Path("observations/362"): parent
    }
    with pytest.raises(ValueError, match="重叠"):
        _identity.bindings({"parent": parent, "other": tmp_path / "other/observations/362/one.tar"})


def test_edit_publish_rollback_restores_all_frozen_files(managed: Managed) -> None:
    """候选文件已就绪时强制 SQLite 最终事务回滚，旧冻结件可读，恢复后能够重试。"""
    job, view = managed.preview("remove")
    base = managed.output / "暂存/工作流" / str(job)
    originals = {
        name: (base / name).read_bytes()
        for name in ("report.json", "manifest.jsonl", "plans/327.json")
    }
    url = f"{API}/{job}/edit-intervals"
    body: dict[str, object] = {
        "report_sha256": view["report_sha256"],
        "edits": [{"task_id": "327", "source_episode_id": "1", "cut_ranges": []}],
    }
    edit = managed.post(url, body)
    with managed.api.engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER reject_edit BEFORE UPDATE ON cleaning_previews WHEN json_extract(NEW.report,'$.sha256') != json_extract(OLD.report,'$.sha256') BEGIN SELECT RAISE(ABORT,'test rollback'); END"
        )
    try:
        # 作业框架把最终 SQLite 事务失败上交 worker；原始报告依然有效。
        with pytest.raises(ConflictError):
            managed.run(edit, success=False)
    finally:
        with managed.api.engine.begin() as connection:
            connection.exec_driver_sql("DROP TRIGGER reject_edit")
    assert all((base / name).read_bytes() == data for name, data in originals.items())
    assert managed.api.client.get(f"{API}/{job}/report").json() == view
    # 模拟 worker 重启后的正常中断恢复，释放失败终态事务留下的运行中所有权。
    with session_scope(managed.api.engine) as session:
        transition_job(
            session, edit, StateChange(JobState.RUNNING, JobState.INTERRUPTED, managed.api.clock())
        )
    # 重试同一份调整后，用实际 worker 转换确认整集无裁剪。
    managed.run(managed.post(url, body))
    updated = managed.api.client.get(f"{API}/{job}/report").json()
    assert updated["report"]["tasks"][0]["episodes"][0]["kept_indices"] == list(range(181))
    managed.run(managed.confirm(job, updated["report_sha256"]))
    managed.run(managed.statuses(job)["327"]["conversion_job_id"])


def test_alpha_readonly_noatime_eperm_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：NFS 属主映射致 O_NOATIME 报 EPERM 时回退只读，真实 EACCES 仍拒绝。"""
    import errno
    import os

    sample = tmp_path / "dir" / "recipe.toml"
    sample.parent.mkdir()
    sample.write_bytes(b"ok=1\n")
    real_open = os.open

    def eperm_noatime(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if flags & os.O_NOATIME:
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", eperm_noatime)
    assert len(_identity.file_digest(sample)) == 64
    assert [p for p, _ in _identity.entries(sample.parent)] == [sample]

    def eacces_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(os, "open", eacces_open)
    with pytest.raises(PermissionError):
        _identity.file_digest(sample)
