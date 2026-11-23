"""Alpha 元数据快照回归；测试仅使用临时夹具。"""

import io
import json
import os
import tarfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO

import pytest

from rdp.jobs.agibot_alpha import adapter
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
