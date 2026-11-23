"""Pika 预览、转换和入库的契约验收；测试只使用临时目录和合成数据。"""

import hashlib
import io
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from threading import Event

import pytest

from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import (
    ConflictError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    InputError,
)
from rdp.jobs.conversion.ingest_models import CHECK_TYPE
from rdp.jobs.models import JobRow
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.pika import (
    PikaConversionRequest,
    PikaEpisodeSnapshot,
    PikaPreviewSnapshot,
    PikaSource,
    PikaTool,
    pika_convert_argv,
    verify_pika_selection,
)
from rdp.jobs.terminal._pika2lerobot import Pika2LerobotParser
from rdp.jobs.types import JobState
from tests.conversion.conversion_workflow_support import conversion_case
from tests.conversion.pika_platform_support import PikaCase, optional_tool_kit, pika_case
from tests.navwrite.creation_support import run_queued
from tests.support.nav_manifest import FakeNavigation
from tests.tools.tool_registry_support import isolated_tool_cache as isolated_tool_cache


def _submit_preview(case: PikaCase) -> str:
    response = case.submit()
    assert response.status_code == 201, response.text
    return str(response.json()["job_id"])


def _preview(case: PikaCase) -> str:
    job = _submit_preview(case)
    result = case.run(job)
    assert result.summary is not None and result.summary.outcome is JobOutcome.SUCCEEDED, result
    return job


def _submit_conversion(case: PikaCase, preview: str, **changes: object) -> str:
    response = case.convert(preview, **changes)
    assert response.status_code == 201, response.text
    return str(response.json()["job_id"])


@pytest.fixture
def pika_preview(tmp_path: Path) -> PikaPreviewSnapshot:
    """使用不连续且帧数相同的源集，检测仅依靠行号或总数的实现。"""
    digest = "a" * 64
    return PikaPreviewSnapshot(
        PikaSource("sample", "sample-pika", tmp_path / "raw"),
        PikaTool(
            tmp_path / "pika2lerobot",
            tmp_path / "pika.yaml",
            digest,
            digest,
            digest,
            digest,
            (),
            (
                "convert",
                "--config",
                "{config}",
                "--output",
                "{output}",
                "--format",
                "{format}",
                "--episodes",
                "{episodes}",
                "{inputs}",
            ),
        ),
        tuple(PikaEpisodeSnapshot(i, 3, 60, digest, digest, ()) for i in (2, 10)),
    )


def test_pika_workflow_accepts_only_one_registered_pika_source(tmp_path: Path) -> None:
    """预览和转换只接受一个本数据集的 pika_native 数据块编号，不接浏览器路径。"""
    with pika_case(tmp_path) as case:
        assert case.submit(source_ids=["source-preview", "other"]).status_code == 422
        assert case.submit(source_ids=[str(case.source)]).status_code == 422
        assert case.submit(dataset_id="another").status_code == 422
        assert case.submit().status_code == 201


def test_preview_reports_pika_episodes_in_numeric_order(tmp_path: Path) -> None:
    """预览将 episode2 排在 episode10 前，逐集显示 HDF5 已对齐的帧数。"""
    with pika_case(tmp_path) as case:
        preview = _preview(case)
        response = case.api.client.get(f"/api/cleaning-previews/{preview}")
        assert response.status_code == 200, response.text
        report = response.json()["report"]
        assert report["rules"] is None
        assert [item["episode_id"] for item in report["files"]] == [
            "episode2",
            "episode7",
            "episode10",
        ]
        assert [item["frame_count"] for item in report["episodes"]] == [3, 3]
        assert report["files"][1]["fatal_issues"]
        assert case.convert(preview, excluded_files=[]).status_code == 422
        assert (
            case.convert(
                preview, excluded_episodes=[dict(file_index=2, segment_index=0)]
            ).status_code
            == 422
        )


def test_preview_rejects_fatal_pika_episode_selection(pika_preview: PikaPreviewSnapshot) -> None:
    """缺 HDF5、关键字段错误或缺图片的集可见，但提交转换时不能保留。"""
    issue = Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=DiagnosticCategory.INPUT,
        stage="预检",
        source="Pika",
        objects=(),
        rule="引用文件可读",
        actual="相机图片缺失",
        expected="选中的集照片齐全",
        consequence="本集不可转换",
        next_step="剔除本集",
    )
    bad = replace(pika_preview.episodes[0], fatal_issues=(issue,))
    frozen = replace(pika_preview, episodes=(bad,))
    with pytest.raises(InputError):
        verify_pika_selection(frozen, frozen, (2,))


def test_preview_rejects_references_outside_pika_episode(tmp_path: Path) -> None:
    """图片软链接或 HDF5 外部链接、虚拟数据集、外部存储会使本集不可转换。"""
    kit = optional_tool_kit()
    with pika_case(tmp_path, kit=kit) as case:
        picture = case.source / "episode2/camera/color/pikaDepthCamera_l/0.png"
        moved = tmp_path / "outside.png"
        picture.rename(moved)
        picture.symlink_to(moved)
        for number in (11, 12, 13):
            (case.source / f"episode{number}").mkdir()
        command = """
from pathlib import Path
import sys, h5py, numpy as np
root = Path(sys.argv[1])
with h5py.File(root/'episode11/data.hdf5', 'w') as h:
    h['size'] = h5py.ExternalLink(str(root/'episode10/data.hdf5'), '/size')
with h5py.File(root/'episode12/data.hdf5', 'w', libver='latest') as h:
    layout = h5py.VirtualLayout(shape=(1,), dtype=np.int32)
    layout[:] = h5py.VirtualSource(str(root/'episode10/data.hdf5'), '/size', shape=(1,))
    h.create_virtual_dataset('size', layout)
with h5py.File(root/'episode13/data.hdf5', 'w') as h:
    h.create_dataset('size', shape=(1,), dtype=np.int32, external=[('missing.raw',0,4)])
"""
        _runtime(kit, command, str(case.source))
        response = case.api.client.get(f"/api/cleaning-previews/{_preview(case)}")
        rows = {row["episode_id"]: row for row in response.json()["report"]["files"]}
        for number in (2, 11, 12, 13):
            assert rows[f"episode{number}"]["fatal_issues"]
        assert not rows["episode10"]["fatal_issues"]


def test_preview_rebases_only_the_known_capture_path(tmp_path: Path) -> None:
    """已知采集机前缀映射到本集相机目录；任意绝对路径、父级分量不予接受。"""
    kit = optional_tool_kit()
    with pika_case(tmp_path, kit=kit) as case:
        command = """
from pathlib import Path
import sys,h5py
root = Path(sys.argv[1])
with h5py.File(root/'episode10/data.hdf5', 'r+') as h:
    h['camera/color/pikaDepthCamera_l'][0] = '/home/agilex/data/episode2/camera/color/pikaDepthCamera_l/0.png'
"""
        _runtime(kit, command, str(case.source))
        response = case.api.client.get(f"/api/cleaning-previews/{_preview(case)}")
        rows = {row["episode_id"]: row for row in response.json()["report"]["files"]}
        assert not rows["episode2"]["fatal_issues"]  # 样本同时包含合法旧前缀和相对路径
        assert rows["episode10"]["fatal_issues"]


def test_preview_is_not_saved_if_pika_inputs_change_during_scan(tmp_path: Path) -> None:
    """预览前后 HDF5 或引用文件证据不一致时，不保存可提交的清洗预览。"""
    with pika_case(tmp_path) as case:
        (case.source / "conflict").touch()
        job = _submit_preview(case)
        result = case.run(job)
        assert result.summary is not None and result.summary.outcome is JobOutcome.FAILED
        assert case.api.client.get(f"/api/cleaning-previews/{job}").status_code == 404


@pytest.mark.parametrize("change", ["missing", "hdf5", "photo"])
def test_conversion_rejects_stale_pika_preview_before_staging(
    pika_preview: PikaPreviewSnapshot, change: str
) -> None:
    """保留集全被删或 HDF5、图片快照变化时，报告冲突且不建暂存。"""
    first = pika_preview.episodes[0]
    current_items = {
        "missing": (),
        "hdf5": (replace(first, hdf5_sha256="b" * 64),),
        "photo": (replace(first, snapshot_sha256="b" * 64),),
    }
    with pytest.raises(ConflictError):
        verify_pika_selection(
            pika_preview, replace(pika_preview, episodes=current_items[change]), (2,)
        )


def test_pika_conversion_refuses_to_publish_if_input_changes_during_encoding(
    tmp_path: Path,
) -> None:
    """编码期间输入变化，保留暂存但不写成功回执、不入库。"""
    with pika_case(tmp_path, mutate_after_encoding=True) as case:
        job = _submit_conversion(case, _preview(case))
        result = case.run(job)
        assert result.summary is not None and result.summary.outcome is JobOutcome.FAILED
        stage = case.target / "暂存/转换" / job
        assert (stage / "out").is_dir() and not (stage / "转换回执.json").exists()
        jobs = case.api.client.get("/api/jobs").json()["items"]
        assert not any(row["type_name"] == CHECK_TYPE for row in jobs)


def test_conversion_rejects_pika_tool_or_effective_config_drift(
    pika_preview: PikaPreviewSnapshot,
) -> None:
    """启动器、源码或实际 YAML 指纹变化时拒绝旧预览，不创建暂存。"""
    tool = replace(pika_preview.tool, config_sha256="b" * 64)
    with pytest.raises(ConflictError):
        verify_pika_selection(pika_preview, replace(pika_preview, tool=tool), (2, 10))


def test_conversion_rejects_unavailable_pika_storage_before_staging(tmp_path: Path) -> None:
    """输入根离线或目标空间不足，不启动转换或创建作业暂存。"""
    with pika_case(tmp_path, offline=True) as case:
        job = _submit_conversion(case, _preview(case))
        result = case.run(job)
        assert result.summary is not None and result.summary.outcome is JobOutcome.FAILED
        assert not (case.target / "暂存").exists()


def test_conversion_only_encodes_kept_pika_episodes(tmp_path: Path) -> None:
    """定向复核和编码都跳过已剔除坏集，V3 连续集号映射到不连续的源集号。"""
    with pika_case(tmp_path) as case:
        job = _submit_conversion(case, _preview(case), excluded_files=[0, 1])
        # 即使剔除的合格集在两阶段间消失，仍只复核原生集 10。
        (case.source / "episode2/data.hdf5").unlink()
        result = case.run(job)
        assert (
            result.summary is not None
            and result.summary.outcome is JobOutcome.SUCCEEDED_WITH_WARNINGS
        )
        stage = case.target / "暂存/转换" / job
        receipt = (stage / "转换回执.json").read_bytes()
        assert result.progress is not None and result.progress.conversion is not None
        assert result.progress.conversion.receipt_sha256 == hashlib.sha256(receipt).hexdigest()
        assert json.loads(receipt)["pika"]["source_episodes"] == [10]
        mapping = json.loads((stage / "out/meta/conversion_provenance.json").read_bytes())[
            "episode_mapping"
        ]
        assert [(row["source_episode"], row["episode_index"]) for row in mapping] == [
            ("episode10", 0)
        ]
        assert not (stage / "cleaned").exists()
        jobs = case.api.client.get("/api/jobs").json()["items"]
        assert any(row["type_name"] == CHECK_TYPE for row in jobs)


def test_pika_managed_command_uses_sorted_source_numbers(
    pika_preview: PikaPreviewSnapshot, tmp_path: Path
) -> None:
    """用源集号 2、10 生成一个参数；既不是文件索引，也不是字符串排序。"""
    stage = tmp_path / "暂存/转换/9"
    selection = verify_pika_selection(pika_preview, pika_preview, (10, 2))
    assert pika_convert_argv(PikaConversionRequest(selection, stage)) == (
        str(pika_preview.tool.launcher),
        "convert",
        "--config",
        str(pika_preview.tool.config),
        "--output",
        str(stage / "out"),
        "--format",
        "v3.0",
        "--episodes",
        "2,10",
        str(pika_preview.source.root),
    )


@pytest.mark.parametrize("target", ["outside", "overlap", "relative"])
def test_invalid_pika_managed_target_is_never_emitted(
    pika_preview: PikaPreviewSnapshot, target: str, tmp_path: Path
) -> None:
    """不是受管目录、与原生数据重叠或相对路径均不能构造工具命令。"""
    stage = {
        "outside": tmp_path / "output",
        "overlap": pika_preview.source.root / "暂存/转换/9",
        "relative": Path("暂存/转换/9"),
    }[target]
    with pytest.raises(InputError):
        pika_convert_argv(PikaConversionRequest(pika_preview, stage))


def test_conversion_preserves_pika_frame_semantics(tmp_path: Path) -> None:
    """回读 V3 核对 30 fps、源定位系、开合角、同帧动作及四路彩色和两路无损深度。"""
    kit = optional_tool_kit()
    with pika_case(tmp_path, kit=kit) as case:
        job = _submit_conversion(case, _preview(case))
        result = case.run(job)
        assert result.summary is not None and result.summary.outcome is JobOutcome.SUCCEEDED, result
        product = case.target / "暂存/转换" / job / "out"
        parquet = import_module("pyarrow.parquet")
        pillow = import_module("PIL.Image")
        table = parquet.read_table(next((product / "data").rglob("*.parquet")))
        assert table.num_rows == 6
        timestamps = [value / 30 for value in range(3)] * 2
        assert table["timestamp"].to_pylist() == pytest.approx(timestamps)
        assert table["episode_index"].to_pylist() == [0, 0, 0, 1, 1, 1]
        assert table["action"].to_pylist() == table["observation.state"].to_pylist()
        for index, state in enumerate(table["observation.state"].to_pylist()):
            expected = [1, 2, 3, 0, 1, 0, -1, 0, 0, 0.125 * (index % 3 + 1)] * 2
            assert state == pytest.approx(expected, abs=1e-7)
        for arm in ("l", "r"):
            for index, cell in enumerate(
                table[f"observation.depths.pikaDepthCamera_{arm}"].to_pylist()
            ):
                with pillow.open(io.BytesIO(cell["bytes"])) as depth:
                    assert depth.format == "TIFF" and depth.mode == "I;16"
                    assert depth.getextrema() == (1000 + index % 3,) * 2
        assert len(list((product / "videos").rglob("*.mp4"))) == 4


def test_conversion_uses_pika_task_fallback_only_if_source_has_no_task(tmp_path: Path) -> None:
    """有效源任务优先；只有空或无效源任务才使用已登记的兜底文字。"""
    kit = optional_tool_kit()
    with pika_case(tmp_path, kit=kit) as case:
        job = _submit_conversion(case, _preview(case))
        result = case.run(job)
        assert result.summary is not None and result.summary.outcome is JobOutcome.SUCCEEDED, result
        path = case.target / "暂存/转换" / job / "out/meta/conversion_provenance.json"
        rows = json.loads(path.read_bytes())["episode_mapping"]
        assert [(row["source_episode"], row["task"]) for row in rows] == [
            ("episode2", "Pick up sample"),
            ("episode10", "Grab the tube"),
        ]


def test_conversion_does_not_overwrite_or_write_outside_pika_staging(tmp_path: Path) -> None:
    """托管转换只能新建本作业的 out，拒绝已有产物或越界路径，不写输入。"""
    kit = optional_tool_kit()
    stage = tmp_path / "暂存/转换/9"
    stage.mkdir(parents=True)
    (stage / "out").mkdir()
    _runtime(
        kit,
        """
from pathlib import Path
import os, sys
from pika_managed._entry import _target, _publish
stage, raw = Path(sys.argv[1]), Path(sys.argv[2])
os.chdir(stage)
for target in [stage/'out', stage.parents[2]/'out', raw/'out']:
    try:
        _target(raw, target)
    except ValueError:
        continue
    raise AssertionError(target)
candidate = stage/'candidate'
candidate.mkdir()
try:
    _publish(candidate, stage/'out')
except FileExistsError:
    pass
else:
    raise AssertionError('target overwritten')
assert candidate.is_dir() and (stage/'out').is_dir()
""",
        str(stage),
        str(kit / "raw"),
        scripts=True,
    )


def test_legacy_pika_cli_still_rejects_nas_output(tmp_path: Path) -> None:
    """即使旧 CLI 收到覆盖开关，也不能将产物写进模拟 NAS 根。"""
    kit = optional_tool_kit()
    _runtime(
        kit,
        """
from pathlib import Path
from types import SimpleNamespace
import sys, hdf5_to_lerobot_v30 as legacy
legacy.NAS = Path(sys.argv[1])
try:
    legacy.safe_paths(SimpleNamespace(datasetDir=Path(sys.argv[2]), targetDir=legacy.NAS/'out',
                                     overwrite=True))
except ValueError:
    pass
else:
    raise AssertionError('legacy accepted simulated NAS')
""",
        str(tmp_path),
        str(kit / "raw"),
        scripts=True,
    )


def test_pika_progress_counts_completed_episodes_and_ignores_bad_events() -> None:
    """不合法的进度事件留下警告，不导致计数倒退或掩盖作业成败。"""
    parser = Pika2LerobotParser(6, 4, "convert", expected=3)
    event = b'{"event":"progress","stage":"convert","done":2,"total":3}\n'
    assert parser.feed(event[:17]).progress is None
    update = parser.feed(event[17:])
    assert update.progress is not None and update.progress.done == 2
    for bad in (
        event.replace(b'":2', b'":1'),
        event.replace(b'":3', b'":4'),
        event.replace(b'"convert"', b'"scan"'),
        event.replace(b'":2', b'":true'),
    ):
        ignored = parser.feed(bad)
        assert ignored.warning and ignored.progress is None
    final = parser.finish()
    assert final.progress is not None and final.progress.done == 2


def test_pika_cancel_reaps_processes_without_marking_success(tmp_path: Path) -> None:
    """取消时回收进程组，不发布半份预览，也不因取消执行入库。"""
    with pika_case(tmp_path) as case, ThreadPoolExecutor(max_workers=1) as pool:
        (case.source / "pause").touch()
        path = case.source / "scan-started"
        job = _submit_preview(case)
        cancel = Event()
        result = pool.submit(case.run, job, cancel=cancel)
        try:
            deadline = time.monotonic() + 8
            while (not path.exists() or not path.stat().st_size) and time.monotonic() < deadline:
                time.sleep(0.01)
            pid = int(path.read_text())
            assert case.api.client.post(f"/api/jobs/{job}/cancel").status_code == 200
        finally:
            cancel.set()
        record = result.result(timeout=15)
        assert record.state is JobState.CANCELLED
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert case.api.client.get(f"/api/cleaning-previews/{job}").status_code == 404


def test_ingest_rejects_pika_provenance_that_does_not_match_kept_episodes(tmp_path: Path) -> None:
    """换序、额外或缺失集、指纹或实际集索引不匹配，都不允许入库。"""
    with pika_case(tmp_path) as case:
        job = _submit_conversion(case, _preview(case))
        result = case.run(job)
        assert result.progress is not None and result.progress.conversion is not None
        stage = case.target / "暂存/转换" / job
        path = stage / "out/meta/conversion_provenance.json"
        original = json.loads(path.read_bytes())
        expected_file = tmp_path / "expected.json"
        expected_file.write_text(json.dumps(original))
        digest_file = tmp_path / "checked.sha256"
        command = ("_pika_product", str(stage), str(expected_file), str(digest_file))
        assert _worker_child(*command).returncode == 0
        assert digest_file.read_text() == hashlib.sha256(path.read_bytes()).hexdigest()
        digest_file.unlink()
        # 帧数相同；交换源集也必须拒绝。恢复后再制造索引不符。
        original["episode_mapping"].reverse()
        path.write_text(json.dumps(original))
        changed = _worker_child(*command)
        assert changed.returncode != 0 and "集顺序" in changed.stderr.decode()
        original["episode_mapping"].reverse()
        path.write_text(json.dumps(original))
        parquet, arrow = import_module("pyarrow.parquet"), import_module("pyarrow")
        parquet.write_table(
            arrow.table({"episode_index": [0, 1], "length": [2, 4]}),
            next((stage / "out/meta/episodes").rglob("*.parquet")),
        )
        changed = _worker_child(*command)
        assert changed.returncode != 0 and "集索引" in changed.stderr.decode()
        assert not digest_file.exists()


def test_pika_ingest_rechecks_receipt_and_provenance_before_moving(tmp_path: Path) -> None:
    """检查通过后替换溯源，或同时替换回执和溯源，也不能移动已检查的暂存产物。"""
    with pika_case(tmp_path) as case:
        job = _submit_conversion(case, _preview(case))
        result = case.run(job)
        assert result.progress is not None and result.progress.conversion is not None
        stage = case.target / "暂存/转换" / job
        out = stage / "out"
        digest = result.progress.conversion.receipt_sha256
        assert digest is not None
        stat = out.stat()
        (out / "meta/conversion_provenance.json").write_text("{}")
        inspection = _worker_child(
            "_ingest_child", str(case.target), job, "v3.0", "1", str(tmp_path), "out", digest
        )
        assert inspection.returncode == 0, inspection.stderr
        assert json.loads(inspection.stdout)["report"]["result"] == "不通过"
        target_args = (
            "_ingest_child",
            "move-pika",
            str(case.target),
            job,
            "转换/test",
            digest,
            str(stat.st_dev),
            str(stat.st_ino),
        )
        moved = _worker_child(*target_args)
        assert moved.returncode != 0 and "溯源" in moved.stderr.decode()
        path = stage / "转换回执.json"
        changed = json.loads(path.read_bytes())
        changed["pika"]["provenance_sha256"] = hashlib.sha256(b"{}").hexdigest()
        path.write_text(json.dumps(changed))
        moved = _worker_child(*target_args)
        assert moved.returncode != 0 and "回执" in moved.stderr.decode()
        assert out.exists() and not (case.target / "转换/test").exists()


def test_pika_output_passes_standard_ingest_with_source_lineage(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """V3 走既有四层检查并入库，血缘保留源数据块、源集号和已核对的溯源摘要。"""
    import shutil

    kit = optional_tool_kit()
    with pika_case(tmp_path / "pika", kit=kit) as case:
        job = _submit_conversion(case, _preview(case))
        result = case.run(job)
        assert result.summary is not None and result.summary.outcome is JobOutcome.SUCCEEDED
        stage = case.target / "暂存/转换" / job
        with conversion_case(tmp_path / "ingest", fake_nav) as (api, deps, output):
            shutil.rmtree(output)
            shutil.copytree(stage / "out", output)
            receipt_path = output.parent / "转换回执.json"
            receipt = json.loads((stage / receipt_path.name).read_bytes())
            with session_scope(api.engine) as session:
                row = session.get(JobRow, 60)
                assert row is not None and row.progress is not None and row.summary is not None
                row.type_name = "convert_pika2lerobot"
                receipt["job_id"] = 60
                receipt["inputs"][0]["dataset_id"] = row.parameters["dataset_id"]
                receipt_path.write_text(json.dumps(receipt))
                row.parameters = {
                    **row.parameters,
                    "cleaning_preview_job_id": receipt["pika"]["preview_job_id"],
                }
                row.progress = {
                    **row.progress,
                    "conversion": {
                        "total_episodes": 2,
                        "total_frames": 6,
                        "codebase_version": "v3.0",
                        "output_path": str(output),
                        "receipt_sha256": hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
                    },
                }
                row.summary = {**row.summary, "progress": row.progress}
            check = deps.service.submit_system(
                CHECK_TYPE,
                {"conversion_job_id": 60, "automatic": True},
                now=api.clock(),
            )
            checked = run_queued(api, deps, str(check.job_id))
            assert checked.progress is not None and checked.progress.ingest_check is not None
            assert checked.progress.ingest_check.report.result == "通过", (
                checked.progress.ingest_check
            )
            apply = next(
                x
                for x in api.client.get("/api/jobs").json()["items"]
                if x["type_name"] == "conversion_ingest_apply"
            )
            applied = run_queued(api, deps, apply["job_id"])
            assert applied.summary is not None and applied.summary.outcome is JobOutcome.SUCCEEDED
            path = fake_nav.nav_root / "按任务/EgoProDemo_lerobot/来源.json"
            entry = json.loads(path.read_bytes())["lineage"][0]
            assert json.loads(entry["parameters"]["pika"]) == receipt["pika"]
            assert entry["inputs"][0]["source_id"] == "source-preview"
            assert not output.exists()


def _runtime(kit: Path, program: str, *args: str, scripts: bool = False) -> None:
    """从临时工具运行 HDF5/旧入口验收，不把依赖装进平台环境。"""
    completed = subprocess.run(  # noqa: S603 # 理由：固定临时解释器和测试代码，不经 shell。
        (str(kit / ".venv/bin/python"), "-c", program, *args),
        env={
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            **({"PYTHONPATH": str(kit / "scripts")} if scripts else {}),
        },
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode()


def _worker_child(name: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    """模拟受管子进程入口，无需在 pytest 进程改变工作目录。"""
    return subprocess.run(  # noqa: S603 # 理由：仅固定本地模块和临时测试参数，无 shell。
        (sys.executable, "-m", f"rdp.jobs.conversion.{name}", *args),
        capture_output=True,
        timeout=30,
        check=False,
    )
