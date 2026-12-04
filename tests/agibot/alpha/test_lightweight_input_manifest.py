"""Alpha 元数据快照回归；测试仅使用临时夹具。"""

import errno
import hashlib
import io
import json
import os
import shutil
import tarfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO

import pytest

from rdp.jobs.agibot_alpha import _host, adapter
from rdp.jobs.agibot_workflow import _identity, _record, freeze
from rdp.jobs.errors import JobCancelledError
from rdp.jobs.navwrite.errors import nav_conflict_error
from rdp.jobs.progress import ProgressReporter
from rdp.jobs.types import JobProgress, JobState
from tests.agibot.alpha.alpha_managed_support import API, Managed
from tests.agibot.alpha.alpha_managed_support import managed as managed
from tests.agibot.alpha.alpha_workflow_support import alpha_raw as alpha_raw


def test_source_payload_is_never_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """观测、H5、标注、归档及已解压帧只取元数据；原生计划和配置更改仍被检测。"""
    source = tmp_path / "observations/42"
    prepared, recipes, plans = (tmp_path / k for k in ("prepared", "recipes", "plans"))
    payloads = (
        source / "1/color/head.mp4",
        source / "subset.tar",
        tmp_path / "proprio_stats/42/1.h5",
        tmp_path / "task_info/task_42.json",
        prepared / "observations/42/2/head.png",
    )
    control = (prepared / "complete-42.json", recipes / "g1.toml", plans / "42.json")
    for path in (*payloads, *control):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"before")
    calls: list[Path] = []
    file_digest = _identity.file_digest

    def record_digest(path: Path) -> str:
        assert path in control, "数据文件不应参与字节摘要"
        calls.append(path)
        return file_digest(path)

    monkeypatch.setattr(_identity, "file_digest", record_digest)
    source_roots = {
        "source:1": source,
        "source:2": tmp_path / "proprio_stats",
        "source:3": tmp_path / "task_info",
    }
    roots = {**source_roots, "prepared": prepared, "recipes": recipes, "plans": plans}
    dest = tmp_path / "manifest.jsonl"
    result = _identity.input_manifest(roots, "keep", dest=dest)
    assert result.file_count == 8
    assert set(calls) == set(control)
    rows = [json.loads(line) for line in dest.read_bytes().splitlines()]
    assert {Path(row[1]) / row[2] for row in rows if isinstance(row[-1], list)} == set(payloads)
    assert result.source_sha256 == _identity.input_manifest(source_roots, "keep").source_sha256
    for path in control:
        previous = path.stat()
        path.write_bytes(b"change")
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        assert _identity.input_manifest(roots, "keep").sha256 != result.sha256
        path.write_bytes(b"before")
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))


def test_remove_prunes_depth_subtree(tmp_path: Path) -> None:
    """去除时不枚举深度目录；保留时仍校验，并保留同时存在的 RGB 和观测 tar。"""
    root = tmp_path / "observations/42"
    depth = root / "1/depth/0001.png"
    rgb = root / "1/color/head.mp4"
    for path in (depth, rgb, root / "subset.tar"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    roots = {"source:1": root}
    without_depth = _identity.input_manifest(roots, "remove")
    assert without_depth.file_count == 2
    assert _identity.input_manifest(roots, "keep").file_count == 3
    depth.unlink()
    depth.symlink_to(tmp_path / "missing")
    assert _identity.input_manifest(roots, "remove") == without_depth
    with pytest.raises(ValueError, match="链接或特殊文件"):
        _identity.input_manifest(roots, "keep")
    rgb.unlink()
    assert _identity.input_manifest(roots, "remove").sha256 != without_depth.sha256


@pytest.mark.parametrize("change", ["add", "delete", "rename", "size", "mtime", "same_metadata"])
def test_metadata_changes_invalidate_the_frozen_report(tmp_path: Path, change: str) -> None:
    """新增、删除、改名、大小或纳秒 mtime 变化均失效；同元数据换字节不是校验目标。"""
    root = tmp_path / "task_info"
    root.mkdir()
    annotation = root / "task_42.json"
    annotation.write_bytes(b"old")
    roots = {"source:1": root}
    before = _identity.input_manifest(roots, "remove")
    st = annotation.stat()
    if change == "add":
        (root / "task_43.json").touch()
    elif change == "delete":
        annotation.unlink()
    elif change == "rename":
        annotation.rename(root / "task_43.json")
    elif change == "size":
        annotation.write_bytes(b"more")
        os.utime(annotation, ns=(st.st_atime_ns, st.st_mtime_ns))
    elif change == "mtime":
        os.utime(annotation, ns=(st.st_atime_ns, st.st_mtime_ns + 1))
    else:
        annotation.write_bytes(b"new")
        os.utime(annotation, ns=(st.st_atime_ns, st.st_mtime_ns))
    after = _identity.input_manifest(roots, "remove")
    assert (after == before) == (change == "same_metadata")


@pytest.mark.parametrize("cancel", [False, True])
def test_reports_scan_start_and_honours_cancel(
    managed: Managed, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    """发现首个任务前即显示扫描；取消不发布半份报告。"""
    progress: list[JobProgress] = []
    report = ProgressReporter.report
    checkpoint = ProgressReporter.check_cancelled

    def observe(reporter: ProgressReporter, value: JobProgress) -> None:
        progress.append(value)
        report(reporter, value)

    def stop_during_scan(reporter: ProgressReporter) -> None:
        if cancel and progress and progress[-1].stage_name == "扫描登记输入":
            response = managed.api.client.post(f"/api/jobs/{job}/cancel")
            assert response.status_code == 200, response.text
            # 单次执行夹具没有后台轮询；模拟它在下一检查点交付已登记的取消信号。
            raise JobCancelledError(nav_conflict_error("TEST_CANCEL", "取消预览").diagnostics)
        checkpoint(reporter)

    monkeypatch.setattr(ProgressReporter, "report", observe)
    monkeypatch.setattr(ProgressReporter, "check_cancelled", stop_during_scan)
    job = managed.post(API + "/datasets/dataset-31/preview", {"depth": "remove"})
    result = managed.run(job, success=not cancel)
    first = progress[0]
    assert (first.stage_name, first.done, first.total, first.unit) == (
        "扫描登记输入",
        0,
        None,
        "文件",
    )
    if cancel:
        assert result.state == JobState.CANCELLED
        assert not (managed.output / "暂存/工作流" / str(job) / "report.json").exists()
        assert managed.api.client.get(f"{API}/{job}/report").status_code == 404
    else:
        assert any(p.stage_index == 1 and p.done > 0 for p in progress)
        assert any(p.stage_index == 2 and p.unit == "任务" for p in progress)
        assert any(p.stage_index == 3 and p.done > 0 and p.unit == "文件" for p in progress)
        response = managed.api.client.get(f"{API}/{job}/report")
        assert response.status_code == 200
        assert response.json()["report"]["manifest_version"] == 3


def test_archive_reads_headers_without_hashing_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """小 tar 同样不读成员载荷算摘要；路径逃逸、重复成员或解出大小不符均失败。"""

    def reject_payload(*args: object, **kwargs: object) -> None:
        pytest.fail("观测准备不应打开 tar 成员载荷")

    def open_ro(path: Path) -> BinaryIO:
        return path.open("rb")

    def safe_member(member: tarfile.TarInfo) -> bool:
        return ".." not in Path(member.name).parts and member.isfile()

    def dependency(name: str) -> SimpleNamespace:
        if name == "fsio":
            return SimpleNamespace(open_ro=open_ro)
        assert name == "archive"
        return SimpleNamespace(safe_member=safe_member)

    def write_archive(*members: str) -> Path:
        archive = tmp_path / "observation.tar"
        with tarfile.open(archive, "w") as stream:
            for name in members:
                member = tarfile.TarInfo(name)
                member.size = 4
                stream.addfile(member, io.BytesIO(b"data"))
        return archive

    monkeypatch.setattr(adapter, "_tool", dependency)
    monkeypatch.setattr(tarfile.TarFile, "extractfile", reject_payload)
    inputs = adapter.AlphaInputs(tmp_path, tmp_path, tmp_path, tmp_path, "remove")
    archive = write_archive("1/color/head.mp4", "1/depth/0001.png")
    assert adapter.archive_member_sizes(inputs, "42", archive) == {"1/color/head.mp4": 4}
    for names in (("1/color/head.mp4", "1/color/head.mp4"), ("1/depth/../../outside",)):
        with pytest.raises(ValueError, match="不安全或重复"):
            adapter.archive_member_sizes(inputs, "42", write_archive(*names))


def test_legacy_manifest_is_not_reinterpreted(managed: Managed) -> None:
    """历史 v1/v2 保持原规则；新版用同一范围编辑、确认及执行，不会错用旧规则。"""
    job, view = managed.preview("remove")
    report = _record.REPORT.validate_python(view["report"])
    assert report.manifest_version == 3
    manifest = managed.output / "暂存/工作流" / str(job) / "manifest.jsonl"
    roots = freeze.snapshot_roots(managed.conversion, report)
    freeze.check_snapshot(managed.conversion, report)
    for version in (1, 2):
        manifest.unlink()
        digest, _ = _identity.manifest(roots, manifest, legacy=version == 1)
        historical = replace(report, manifest_version=version, input_sha256=digest)
        freeze.check_snapshot(managed.conversion, historical)


def _fake_fsio_module(opened: list[Path]) -> SimpleNamespace:
    """构造带打开次数追踪的最小 fsio 工具替身。"""

    def open_seq(path: Path | str) -> BinaryIO:
        opened.append(Path(path))
        return Path(path).open("rb")

    def listdir(path: Path | str) -> list[str]:
        target = Path(path)
        return sorted(x.name for x in target.iterdir()) if target.is_dir() else []

    def write_json(path: Path | str, obj: object, indent: int | None = None) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(obj, indent=indent))

    def free_bytes(_path: Path | str) -> int:
        return 10 * 1024**3

    return SimpleNamespace(
        open_ro=open_seq,
        open_ro_seq=open_seq,
        listdir=listdir,
        free_bytes=free_bytes,
        human=str,
        write_json=write_json,
    )


def _fake_alpha_tools(opened: list[Path]) -> Callable[[str], SimpleNamespace]:
    """构造准备阶段所需的最小 agibot2lerobot 工具模块查找表。"""

    def safe_member(member: tarfile.TarInfo) -> bool:
        return ".." not in Path(member.name).parts and member.isfile()

    def proprio_index(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {}

    def manifest_path(layout: SimpleNamespace, tid: str) -> Path:
        return Path(layout.extracted_root) / f".manifest-{tid}.json"

    def noop(*_args: object, **_kwargs: object) -> None:
        return None

    def create_layout(raw: Path | str, ext: Path | str, idx: Path | str) -> SimpleNamespace:
        raw_dir, ext_dir = Path(raw), Path(ext)

        def observation_tars(tid: str) -> list[Path]:
            return [raw_dir / "observations" / tid / "1-1.tar"]

        def observation_dir(tid: str, eid: str) -> Path:
            return ext_dir / "observations" / tid / eid

        return SimpleNamespace(
            raw_root=raw_dir,
            extracted_root=ext_dir,
            index_dir=Path(idx),
            proprio_tars=list,
            observation_tars=observation_tars,
            observation_dir=observation_dir,
        )

    modules = {
        "fsio": _fake_fsio_module(opened),
        "archive": SimpleNamespace(safe_member=safe_member, proprio_index=proprio_index),
        "extract": SimpleNamespace(SPACE_MARGIN=1024, manifest_path=manifest_path),
        "report": SimpleNamespace(
            Reporter=lambda: SimpleNamespace(log=noop, progress=noop, event=noop)
        ),
        "layout": SimpleNamespace(Layout=SimpleNamespace(create=create_layout)),
    }
    return modules.__getitem__


def test_prepare_task_scans_archive_once_and_reuses_cached_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：prepare_task 单遍完成校验与按需解压，续跑直接复用 .tar_index 成员缓存而不重扫归档。"""
    raw_root = tmp_path / "raw"
    prepared = tmp_path / "prepared"
    recipes = tmp_path / "recipes"
    work = tmp_path / "work"
    for d in (raw_root / "task_info", raw_root / "observations/42", raw_root / "proprio_stats"):
        d.mkdir(parents=True)
    for d in (prepared, recipes, work):
        d.mkdir()
    (raw_root / "task_info/task_42.json").write_text('[{"episode_id": 1, "task_name": "demo"}]')
    (recipes / "agibot_g1.toml").write_text("robot = 'g1'\n")
    (recipes / "agibot_g1.cleaning.toml").write_text("rules = 1\n")
    archive_path = raw_root / "observations/42/1-1.tar"
    with tarfile.open(archive_path, "w") as tf:
        for name, payload in (("1/videos/head.mp4", b"rgb!"), ("1/depth/0001.png", b"dep!")):
            ti = tarfile.TarInfo(name)
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))

    opened: list[Path] = []
    monkeypatch.setattr(adapter, "_tool", _fake_alpha_tools(opened))
    inputs = adapter.AlphaInputs(raw_root, prepared, work, recipes, "remove")
    marker = adapter.prepare_task(inputs, "42")
    assert marker.is_file()
    assert (prepared / "observations/42/1/videos/head.mp4").read_bytes() == b"rgb!"
    assert not (prepared / "observations/42/1/depth").exists()
    # 1-1.tar 在首次 prepare 时只打开 1 次，续跑命中 .tar_index 后不再打开归档。
    assert opened.count(archive_path) == 1
    opened.clear()
    assert adapter.prepare_task(inputs, "42") == marker
    assert opened.count(archive_path) == 0


def test_host_plan_isolates_nfs_recipe_permission_error_after_tool_failure(
    managed: Managed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：单任务工具超时/失败且暂存 recipes 不可读时，依赖内存快照转化为单任务阻断而非整单崩溃。"""
    from rdp.infra.diagnostics import Diagnostic, DiagnosticCategory, DiagnosticLevel, ExternalError
    from rdp.jobs.agibot_workflow.report import SourceScope

    base = managed.output / "broken-nfs"
    (base / "recipes").mkdir(parents=True)
    locked = base / "recipes/agibot_g1.toml"
    locked.write_bytes(b"locked")
    locked.chmod(0o000)
    try:
        dummy_run = _host.Run(
            managed.conversion,
            cast_any := SimpleNamespace(),  # pyright: ignore[reportArgumentType]  # 理由：仅构造最小 Run 测试配方快照。
            SourceScope("dataset-31", ()),
            "remove",
            base,
            recipes_snapshot={
                "agibot_g1.toml": b"robot = 'g1'\n",
                "agibot_g1.cleaning.toml": b"rules = 1\n",
            },
        )
        del cast_any

        def fail_prepare(*_args: object, **_kwargs: object) -> object:
            raise ExternalError(
                (
                    Diagnostic(
                        level=DiagnosticLevel.ERROR,
                        category=DiagnosticCategory.EXTERNAL,
                        stage="外部工具",
                        source="agibot2lerobot",
                        objects=(),
                        rule="r",
                        actual="工具执行超过timeout_s",
                        expected="0",
                        consequence="c",
                        next_step="n",
                    ),
                )
            )

        monkeypatch.setattr(_host.Run, "invoke", fail_prepare)
        result = _host.plan(dummy_run, "362")
        assert result.task_id == "362"
        assert result.config_text == "robot = 'g1'\n"
        assert result.config_sha256 == hashlib.sha256(b"robot = 'g1'\n").hexdigest()
        assert result.rules_sha256 == hashlib.sha256(b"rules = 1\n").hexdigest()
        assert result.blockers and "timeout_s" in result.blockers[0].actual
    finally:
        locked.chmod(0o600)


def test_alpha_stage_parser_tracks_probe_and_enforces_monotonicity() -> None:
    """验证契约：_AlphaStageParser 解析 archive_list/extract/preview/probe，同归档不倒退且跨归档重置。"""
    base = JobProgress(
        stage_index=2,
        stage_count=3,
        stage_name="准备与规划任务 42",
        done=0,
        total=2,
        unit="任务",
        warning_count=0,
        failed_items=0,
        total_items=0,
    )
    parser = _host._AlphaStageParser(base)  # pyright: ignore[reportPrivateUsage]  # 理由：直接验证领域内部进度解析单调性。
    assert parser.degrade_on_silence is False

    # 忽略普通 log 事件而不重复输出，普通 stderr 行原样透传。
    log_only = parser.feed(
        b'{"event":"log","message":"hello"}\nplain line\n'
        b'{"event":"progress","stage":"archive_list","done":0,"total":2}\n'
        b'{"event":"progress","stage":"extract","done":2097152,"total":4194304}\n'
    )
    assert log_only.lines == ("plain line",)
    assert log_only.progress is not None
    assert [(p.name, p.done, p.total, p.unit) for p in log_only.progress.parts] == [
        ("观测归档", 0, 2, "个"),
        ("当前归档", 2, 4, "MiB"),
    ]

    # 同归档内的倒退进度必须被忽略。
    regressed = parser.feed(
        b'{"event":"progress","stage":"extract","done":1048576,"total":4194304}\n'
    )
    assert regressed.progress is None

    # 切到下一归档后，当前归档进度允许重新从 0 计，同时 probe 映射为裁剪规划。
    next_archive = parser.feed(
        b'{"event":"progress","stage":"archive_list","done":1,"total":2}\n'
        b'{"event":"progress","stage":"extract","done":1048576,"total":2097152}\n'
        b'{"event":"progress","stage":"probe","done":3,"total":5}\n'
    )
    assert next_archive.progress is not None
    assert [(p.name, p.done, p.total, p.unit) for p in next_archive.progress.parts] == [
        ("观测归档", 1, 2, "个"),
        ("当前归档", 1, 2, "MiB"),
        ("裁剪规划", 3, 5, "集"),
    ]
    assert (
        parser.feed(b'{"event":"progress","stage":"probe","done":2,"total":5}\n').progress is None
    )


def _prepare_cache_fixture(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    """构造含单个观测归档与最小配方目录的临时 Alpha 准备夹具。"""
    raw_root, recipes, shared_cache = (
        tmp_path / "raw",
        tmp_path / "recipes",
        tmp_path / "_cache",
    )
    for d in (
        raw_root / "task_info",
        raw_root / "observations/42",
        raw_root / "proprio_stats",
        recipes,
        shared_cache,
    ):
        d.mkdir(parents=True)
    (raw_root / "task_info/task_42.json").write_text('[{"episode_id": 1, "task_name": "demo"}]')
    (recipes / "agibot_g1.toml").write_text("robot = 'g1'\n")
    rules_file = recipes / "agibot_g1.cleaning.toml"
    rules_file.write_text("rules = 1\n")
    archive_path = raw_root / "observations/42/1-1.tar"
    with tarfile.open(archive_path, "w") as tf:
        for name, payload in (("1/videos/head.mp4", b"rgb!"), ("1/depth/0001.png", b"dep!")):
            ti = tarfile.TarInfo(name)
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))
    return raw_root, recipes, shared_cache, rules_file, archive_path


def _job_inputs(
    tmp_path: Path,
    name: str,
    raw_root: Path,
    recipes: Path,
    shared_cache: Path,
) -> tuple[Path, adapter.AlphaInputs]:
    """为指定临时作业名创建独立的 prepared/work 目录并返回 AlphaInputs。"""
    prep, work = tmp_path / name / "prepared", tmp_path / name / "work"
    prep.mkdir(parents=True)
    work.mkdir(parents=True)
    return prep, adapter.AlphaInputs(raw_root, prep, work, recipes, "remove", shared_cache)


def test_prepare_task_caches_recipes_at_entry_and_reuses_cross_job_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：prepare_task 入口一次性读配方并容忍瞬时 EACCES；跨作业通过共享缓存硬链接复用且坏缓存自愈。"""
    raw_root, recipes, shared_cache, rules_file, archive_path = _prepare_cache_fixture(tmp_path)
    opened: list[Path] = []
    monkeypatch.setattr(adapter, "_RETRY_DELAYS", (0.0, 0.0, 0.0))
    tools = _fake_alpha_tools(opened)
    real_open = tools("fsio").open_ro
    rules_attempts = 0

    def flaky_open(path: Path | str) -> BinaryIO:
        nonlocal rules_attempts
        if Path(path) == rules_file:
            rules_attempts += 1
            if rules_attempts == 1:
                raise PermissionError(errno.EACCES, "simulated NFS transient EACCES")
        return real_open(path)

    tools("fsio").open_ro = flaky_open
    monkeypatch.setattr(adapter, "_tool", tools)

    # 作业 1：首次解压并发布到共享缓存；配方只在入口读取一次（含 1 次瞬时重试 = 2 次调用）。
    _, inputs1 = _job_inputs(tmp_path, "job1", raw_root, recipes, shared_cache)
    adapter.prepare_task(inputs1, "42")
    assert opened.count(archive_path) == 1
    assert rules_attempts == 2
    cached_video = shared_cache / "remove/observations/42/1/videos/head.mp4"
    assert cached_video.read_bytes() == b"rgb!"

    # 模拟取消作业 1 并清理 job1 暂存后，作业 2 应直接硬链接复用共享缓存，零次打开源 tar。
    shutil.rmtree(tmp_path / "job1")
    opened.clear()
    prep2, inputs2 = _job_inputs(tmp_path, "job2", raw_root, recipes, shared_cache)
    adapter.prepare_task(inputs2, "42")
    assert opened.count(archive_path) == 0
    reused_video = prep2 / "observations/42/1/videos/head.mp4"
    assert reused_video.read_bytes() == b"rgb!"
    assert reused_video.stat().st_ino == cached_video.stat().st_ino

    # 缓存文件损坏（大小不符）时不得静默复用，必须回退重解并自愈共享缓存。
    cached_video.unlink()
    cached_video.write_bytes(b"bad")
    opened.clear()
    prep3, inputs3 = _job_inputs(tmp_path, "job3", raw_root, recipes, shared_cache)
    adapter.prepare_task(inputs3, "42")
    assert opened.count(archive_path) == 1
    assert (prep3 / "observations/42/1/videos/head.mp4").read_bytes() == b"rgb!"
    assert cached_video.read_bytes() == b"rgb!"


def test_assert_planned_episodes_rejects_unexpected_silent_skips() -> None:
    """验证契约：build_plan 意外跳过健康集时必须显式失败，禁止静默缩小数据集。"""
    with pytest.raises(ValueError, match="不符"):
        adapter._assert_planned_episodes(  # pyright: ignore[reportPrivateUsage]  # 理由：直接验证防静默丢集断言。
            {"episodes": [{"episode_id": "2"}], "skipped": []},
            healthy_ids=["2", "3"],
            excluded_ids=["1"],
        )
    with pytest.raises(ValueError, match="意外跳过"):
        adapter._assert_planned_episodes(  # pyright: ignore[reportPrivateUsage]  # 理由：直接验证防静默丢集断言。
            {
                "episodes": [{"episode_id": "2"}],
                "skipped": [{"episode_id": "99", "reason": "unexpected"}],
            },
            healthy_ids=["2"],
            excluded_ids=["1"],
        )


def test_stage_episodes_caps_workers_isolates_mutations_and_fast_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：单集暂存按深度分级限流、深拷贝隔离可变字典，且单集报错时滑窗快速收敛不继续派发尾部集。"""
    import time
    from threading import Event, Lock
    from typing import Any, cast

    assert adapter._compute_stage_workers("keep", 8, 6) == 2  # pyright: ignore[reportPrivateUsage]  # 理由：验证 keep 模式内存上限。
    assert adapter._compute_stage_workers("remove", 8, 6) == 4  # pyright: ignore[reportPrivateUsage]  # 理由：验证 remove 模式并发上限。
    assert adapter._compute_stage_workers("keep", 8, 1) == 1  # pyright: ignore[reportPrivateUsage]  # 理由：验证单集零线程直跑。

    lock = Lock()
    active = 0
    peak_active = 0
    seen_features: list[str] = []

    def mutating_stage(payload: dict[str, object]) -> dict[str, object]:
        nonlocal active, peak_active
        staging_dir = Path(str(payload["staging"]))
        assert staging_dir.parent.is_dir()
        assert isinstance(payload["features"], dict)
        feats = cast(dict[str, Any], payload["features"])
        assert isinstance(payload["episode"], dict)
        ep = cast(dict[str, Any], payload["episode"])
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            seen_features.append(str(feats["marker"]))
        try:
            feats["marker"] = "mutated"
            ep["mutated_in_worker"] = True
            time.sleep(0.02)
            return {"ok": True}
        finally:
            with lock:
                active -= 1

    def tool_mutating(_name: str) -> SimpleNamespace:
        return SimpleNamespace(stage_episode=mutating_stage)

    monkeypatch.setattr(adapter, "_tool", tool_mutating)
    ctx = adapter._StageContext(  # pyright: ignore[reportPrivateUsage]  # 理由：直接构造暂存上下文验证并发边界。
        task_id="327",
        raw_root=str(tmp_path / "raw"),
        extracted_root=str(tmp_path / "prep"),
        staging=tmp_path / "staging",
        features={"marker": "clean"},
        subtask_map={"移动": 0},
        stats_frames=100,
        robot=SimpleNamespace(),
    )
    episodes = [{"episode_id": str(i + 1), "episode_index": i} for i in range(6)]
    adapter._stage_episodes(ctx, episodes, 2)  # pyright: ignore[reportPrivateUsage]  # 理由：验证 keep=2 有界并发与深拷贝隔离。
    assert 1 <= peak_active <= 2
    assert seen_features == ["clean"] * 6
    assert ctx.features == {"marker": "clean"}
    assert all("mutated_in_worker" not in ep for ep in episodes)

    # 验证滑窗快速失败：12 集中第 1 集报错时，不得把尾部全部 12 集都启动，且返回时在途线程已全部安全退出。
    started: list[str] = []

    def failing_stage(payload: dict[str, object]) -> dict[str, object]:
        nonlocal active
        assert isinstance(payload["episode"], dict)
        ep = cast(dict[str, Any], payload["episode"])
        eid = str(ep["episode_id"])
        with lock:
            active += 1
            started.append(eid)
        try:
            if eid == "1":
                return {"ok": False, "error": "boom"}
            time.sleep(0.05)
            return {"ok": True}
        finally:
            with lock:
                active -= 1

    def tool_failing(_name: str) -> SimpleNamespace:
        return SimpleNamespace(stage_episode=failing_stage)

    monkeypatch.setattr(adapter, "_tool", tool_failing)
    many_episodes = [{"episode_id": str(i + 1), "episode_index": i} for i in range(12)]
    with pytest.raises(ValueError, match="boom"):
        adapter._stage_episodes(ctx, many_episodes, 2)  # pyright: ignore[reportPrivateUsage]  # 理由：验证滑窗快速失败与线程回收。
    assert active == 0
    assert len(started) < len(many_episodes)

    cancelled = Event()
    cancelled.set()
    with pytest.raises(ValueError, match="已取消"):
        adapter._stage_episodes(ctx, many_episodes, 2, cancel_event=cancelled)  # pyright: ignore[reportPrivateUsage]  # 理由：验证取消信号立即终止派发。


def test_verify_video_stream_demux_fallback_and_first_frame_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：流核验覆盖空文件、缺视频流、编码/尺寸/帧率不符、frames==0 demux 回退及空壳首帧拦截。"""
    from types import ModuleType

    video_file = tmp_path / "episode_000000.mp4"
    video_file.write_bytes(b"synthetic-mp4")

    def _make_fake_av(
        packet_pts: list[int | None],
        first_frame: object,
        *,
        has_video: bool = True,
        codec: str = "h264",
        width: int = 32,
        height: int = 32,
        fps: float = 30.0,
        header_frames: int = 0,
    ) -> SimpleNamespace:
        class _FakeContainer:
            def __init__(self) -> None:
                self.seek_calls = 0
                stream = SimpleNamespace(
                    codec_context=SimpleNamespace(name=codec),
                    width=width,
                    height=height,
                    average_rate=fps,
                    base_rate=fps,
                    frames=header_frames,
                )
                self.streams = SimpleNamespace(video=[stream] if has_video else [])

            def __enter__(self) -> "_FakeContainer":
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def demux(self, _stream: object) -> list[SimpleNamespace]:
                return [SimpleNamespace(pts=pts) for pts in packet_pts]

            def seek(self, _offset: int) -> None:
                self.seek_calls += 1

            def decode(self, _stream: object) -> object:
                return iter([] if first_frame is None else [first_frame])

        def _open(*_args: object, **_kwargs: object) -> _FakeContainer:
            return _FakeContainer()

        return SimpleNamespace(AVError=RuntimeError, open=_open)

    real_import = adapter.import_module
    spec = ("h264", 32, 32, 30.0)
    valid_frame = SimpleNamespace(width=32, height=32)

    def _patch_av(fake_av: SimpleNamespace) -> None:
        def _fake_import(name: str) -> SimpleNamespace | ModuleType:
            return fake_av if name == "av" else real_import(name)

        monkeypatch.setattr(adapter, "import_module", _fake_import)

    _patch_av(_make_fake_av([*range(75), None], valid_frame))
    adapter._verify_video_stream(  # pyright: ignore[reportPrivateUsage]  # 理由：直接验证 frames==0 时 demux 回退路径。
        video_file, "observation.images.top_head", 75, spec, trimmed=True
    )

    for fake_av, expected_msg in (
        (_make_fake_av([], valid_frame, has_video=False), "缺少视频流"),
        (_make_fake_av([], valid_frame, codec="mpeg4", header_frames=75), "编码不符"),
        (_make_fake_av([], valid_frame, width=16, height=16, header_frames=75), "分辨率不符"),
        (_make_fake_av([], valid_frame, fps=15.0, header_frames=75), "帧率不符"),
        (_make_fake_av([], valid_frame, header_frames=76), "帧数不符"),
        (_make_fake_av([*range(74), None], valid_frame), "帧数不符"),
        (_make_fake_av([*range(75), None], None), "首帧解码失败"),
    ):
        _patch_av(fake_av)
        with pytest.raises(ValueError, match=expected_msg):
            adapter._verify_video_stream(  # pyright: ignore[reportPrivateUsage]  # 理由：逐分支验证坏视频流拦截诊断。
                video_file, "observation.images.top_head", 75, spec, trimmed=True
            )

    empty_file = tmp_path / "empty.mp4"
    empty_file.write_bytes(b"")
    with pytest.raises(ValueError, match="缺失或为空"):
        adapter._verify_video_stream(  # pyright: ignore[reportPrivateUsage]  # 理由：验证空视频文件拦截。
            empty_file, "observation.images.top_head", 75, spec, trimmed=True
        )
