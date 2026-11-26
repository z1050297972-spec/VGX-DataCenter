"""用临时登记工具模拟外部 CLI；真实 worker 执行冻结、四层检查、复验和导航入库。"""

import hashlib
import json
import shutil
import sys
import tarfile
from pathlib import Path
from typing import Any, Literal

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import ExternalError
from rdp.jobs.agibot_g2 import _stage
from rdp.jobs.agibot_g2._io import diagnostic
from rdp.jobs.cleaning.records import CleaningPreviewRow
from tests.agibot.g2 import agibot_g2_support, agibot_g2_worker_support
from tests.agibot.g2.agibot_g2_worker_support import Case, g2_case
from tests.conversion.conversion_ingest_support import product, version_two


def _product(tmp_path: Path) -> Path:
    """复用通过四层检查的临时 v2.1 数据，将型号绑定到 G2 测试登记。"""
    source = product(tmp_path / "product")
    version_two(source)
    info = source / "meta/info.json"
    info.write_text(json.dumps({**json.loads(info.read_bytes()), "robot_type": "g2a"}))
    return source


def _test_tool(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """用临时工具目录替换外部登记位置；启用真正的启动器、配置和源码指纹检查。"""
    tool = root / "library/agibot2026"
    for directory in ("configs", "agibot2026", "bin"):
        (tool / directory).mkdir(parents=True)
    launcher = tool / "bin/agibot2026"
    launcher.write_text(f'#!/bin/sh\nexec {sys.executable} -B -m agibot2026 "$@"\n')
    launcher.chmod(0o755)
    (tool / "agibot2026/__init__.py").write_text('"""测试工具身份。"""\n')
    (tool / "configs/agibot_g2.toml").write_text('robot_type = "g2a"\n')
    (tool / "configs/agibot_g2.cleaning.toml").write_text(
        "[trim]\nmin_delete_s=1\nbuffer_frames=1\nlong_static_s=1\nmin_episode_frames=1\n"
    )
    monkeypatch.setattr(agibot_g2_support, "TOOL", tool)
    monkeypatch.setattr(agibot_g2_worker_support, "TOOL", tool)


def _verify(source: Path, rules: Path, result: Path) -> None:
    """生成不裁帧的外部 verify 响应；子集与每个原集的身份仍由平台独立复核。"""
    meta = json.loads((source / "meta/info.json").read_bytes())
    episodes = [
        json.loads(row) for row in (source / "meta/episodes.jsonl").read_text().splitlines()
    ]
    result.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "tool_version": "0.1.0",
                "config_sha256": hashlib.sha256(rules.read_bytes()).hexdigest(),
                "trim_scope": "head-tail",
                "min_delete_s": 1,
                "buffer_frames": 1,
                "long_static_s": 1,
                "subsets": [
                    {
                        "subset_root": str(source),
                        "status": "ok",
                        "codebase_version": "v2.1",
                        "total_episodes": meta["total_episodes"],
                        "total_frames": meta["total_frames"],
                        "episodes": [
                            {
                                "episode_index": e["episode_index"],
                                "frames": e["length"],
                                "remaining_frames": e["length"],
                                "deleted_frames": 0,
                                "status": "ok",
                                "issues": [],
                                "delete_ranges": [],
                            }
                            for e in episodes
                        ],
                    }
                ],
            }
        )
    )


def _simulate_tool(
    monkeypatch: pytest.MonkeyPatch, archive: Path | None = None
) -> list[tuple[str, dict[str, object]]]:
    """记录外部命令并模拟第一次比对失败；归档用测试自己的 tar 文件实际解压。"""
    calls: list[tuple[str, dict[str, object]]] = []
    comparisons = 0

    def external(_stage: _stage.Stage, op: str, body: dict[str, object]) -> None:
        nonlocal comparisons
        calls.append((op, body))
        if op == "extract" and archive is not None:
            with tarfile.open(archive, "r:gz") as contents:
                contents.extractall(str(body["output"]), filter="data")
        elif op == "rename":
            Path(str(body["result"])).write_text(json.dumps("收桌子"))
        elif op == "verify":
            _verify(Path(str(body["source"])), Path(str(body["rules"])), Path(str(body["result"])))
        elif op == "clean":
            shutil.copytree(str(body["source"]), str(body["output"]))
        elif op == "compare":
            comparisons += 1
            if comparisons == 1:
                raise ExternalError((diagnostic("模拟首次工具比对中断"),))
        elif op not in ("info", "statistics"):
            pytest.fail(f"未预期的外部工具动作 {op}")

    monkeypatch.setattr(_stage.Stage, "invoke", external)
    return calls


def _guard_preview(session: Session) -> None:
    """从确认前到入库后拒绝任何对原预览的 UPDATE，包括内容相同的重写。"""
    session.execute(
        text(
            "CREATE TRIGGER frozen BEFORE UPDATE ON cleaning_previews WHEN old.job_id = "
            "(SELECT min(job_id) FROM cleaning_previews) BEGIN SELECT RAISE(ABORT, '改写冻结预览'); END"
        )
    )


def _restore_legacy(case: Case, preview: int, execution: int) -> None:
    """在临时库内回放旧部署留下的授权，恢复禁止更新的触发器后再发复验请求。"""
    with session_scope(case.api.engine) as session:
        session.execute(text("DROP TRIGGER frozen"))
        old = session.get(CleaningPreviewRow, preview)
        state = session.get(CleaningPreviewRow, execution)
        assert old and state
        old.report = {
            **old.report,
            **{key: state.report[key] for key in ("confirmation", "execution", "children")},
        }
        session.delete(state)
        session.flush()
        _guard_preview(session)


def _assert_locked(case: Case, report: dict[str, Any]) -> None:
    """确认与区间编辑入口必须共同识别新的执行态授权。"""
    api = case.api.client
    url = f"/api/agibot-workflows/previews/{report['preview_id']}"
    assert api.post(url + "/confirm", json={"digest": report["digest"]}).status_code == 409
    edit: dict[str, object] = {
        "task_key": report["tasks"][0]["task_key"],
        "subset_dir": "sub/data",
        "source_episode": 0,
        "delete_ranges": [],
    }
    assert (
        api.post(
            url + "/edit-intervals", json={"digest": report["digest"], "edits": [edit]}
        ).status_code
        == 409
    )


def _authorize_once(case: Case, report: dict[str, Any]) -> int:
    """相同摘要的并发确认意向只能授予一个执行作业。"""
    api = case.api.client
    preview = report["preview_id"]
    # 两个意向在同一摘要上先后排队，后执行的一方必须在 worker 内再次拒绝。
    queued = api.post(
        f"/api/agibot-workflows/previews/{preview}/confirm", json={"digest": report["digest"]}
    )
    assert queued.status_code == 201
    execution = int(case.authorize(report))
    duplicate = case.run(queued.json()["job_id"])
    assert duplicate.summary and duplicate.summary.aborted
    assert (
        api.get(f"/api/agibot-workflows/confirmations/{duplicate.job_id}/execution").json() is None
    )
    return execution


@pytest.mark.parametrize("upgrade", ["current", "before_dispatch", "before_recheck"])
def test_worker_rechecks_and_ingests_frozen_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upgrade: Literal["current", "before_dispatch", "before_recheck"],
) -> None:
    """两种持久化格式均从真实失败作业换发授权，复验后只入库一次，冻结行无更新。"""
    _test_tool(tmp_path, monkeypatch)
    _simulate_tool(monkeypatch)
    with g2_case(tmp_path, _product(tmp_path)) as case:
        report = case.preview(depth="keep")
        preview = int(report["preview_id"])
        api = case.api.client
        base = "/api/agibot-workflows"
        # 在确认前禁止原预览 UPDATE，覆盖确认、派发、检查和入库的所有成功事务。
        with session_scope(case.api.engine) as session:
            _guard_preview(session)
        execution = _authorize_once(case, report)
        with session_scope(case.api.engine, read_only=True) as session:
            state = session.get(CleaningPreviewRow, execution)
            assert state and state.report["children"] is None
            assert state.report["tasks"] == [
                {"task_key": report["tasks"][0]["task_key"], "executable": True, "diagnostics": []}
            ]
        if upgrade == "before_dispatch":
            _restore_legacy(case, preview, execution)
        _assert_locked(case, report)
        result = case.run(str(execution))
        assert result.summary and not result.summary.aborted, result.diagnostics
        (child,) = case.pending("agibot_g2_task")
        result = case.run(child)
        assert result.summary and result.summary.aborted, result.diagnostics
        if upgrade == "before_recheck":
            _restore_legacy(case, preview, execution)
        recovery = api.post(f"{base}/tasks/{child}/recheck")
        assert recovery.status_code == 201, recovery.text
        result = case.run(recovery.json()["job_id"])
        assert result.summary and not result.summary.aborted, result.diagnostics
        (ingest,) = case.pending("conversion_ingest_apply")
        result = case.run(ingest)
        assert result.summary and not result.summary.aborted, result.diagnostics
        (task,) = api.get(f"{base}/executions/{execution}/tasks").json()
        assert task["status"] == "ingested" and task["dataset_id"]
        assert task["checks"][0][1]["result"] == "通过"
        assert (tmp_path / "writable/转换/收桌子/sub/meta/info.json").is_file()
        assert not (tmp_path / "writable/暂存/G2" / str(preview)).exists()


def _assert_frozen_inputs_reused(
    calls: list[tuple[str, dict[str, object]]], tmp_path: Path, preview: str, first: str, retry: str
) -> None:
    """相同冻结材料只准备一次；两个 clean 的输出分属原作业及重跑作业。"""
    actions = [op for op, _ in calls]
    assert actions.count("extract") == actions.count("verify") == 1
    old, new = [body for op, body in calls if op == "clean"]
    frozen = tmp_path / "writable/暂存/G2" / preview
    for key in ("source", "report"):
        assert old[key] == new[key] and Path(str(new[key])).is_relative_to(frozen)
    slots = tmp_path / "writable/暂存/转换"
    assert Path(str(old["output"])).is_relative_to(slots / first / "out")
    assert Path(str(new["output"])).is_relative_to(slots / retry / "out")


def test_worker_retries_cancelled_recheck_from_frozen_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复验排队即取消后，从原解压子集和 verify 报告重新清洗到新槽，四层通过才入库。"""
    _test_tool(tmp_path, monkeypatch)
    root = tmp_path / "input/agibot_world_2026"
    archive = root / "input.tar.gz"
    calls = _simulate_tool(monkeypatch, archive)
    with g2_case(tmp_path, _product(tmp_path)) as case:
        with tarfile.open(archive, "w:gz") as contents:
            contents.add(root / "category", arcname="category")
        shutil.rmtree(root / "category")
        api = case.api.client
        base = "/api/agibot-workflows"
        report = case.preview(depth="keep")
        assert report["tasks"][0]["subsets"][0]["preparation"] == "prepared"
        with session_scope(case.api.engine) as session:
            _guard_preview(session)
        execution = case.authorize(report)
        case.run(execution)
        (first,) = case.pending("agibot_g2_task")
        result = case.run(first)
        assert result.summary and result.summary.aborted
        recheck = api.post(f"{base}/tasks/{first}/recheck").json()["job_id"]
        cancelled = api.post(f"/api/jobs/{recheck}/cancel").json()
        assert cancelled["state"] == "cancelled" and cancelled["started_at"] is None
        response = api.post(f"{base}/tasks/{recheck}/retry")
        assert response.status_code == 201, response.text
        retry = response.json()["job_id"]
        assert "reuse_staging_from" not in response.json()["parameters"]
        result = case.run(retry)
        assert result.summary and not result.summary.aborted, result.diagnostics
        _assert_frozen_inputs_reused(calls, tmp_path, report["preview_id"], first, retry)
        (apply,) = case.pending("conversion_ingest_apply")
        result = case.run(apply)
        assert result.summary and not result.summary.aborted, result.diagnostics
        (task,) = api.get(f"{base}/executions/{execution}/tasks").json()
        assert task["status"] == "ingested" and task["retry_job_id"] is None
        check = task["checks"][0][1]
        assert check["result"] == "通过" and len(check["layers"]) == 4
        assert (tmp_path / "writable/转换/收桌子/sub/meta/info.json").is_file()
