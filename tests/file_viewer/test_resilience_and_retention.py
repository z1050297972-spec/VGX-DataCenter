"""Wave-2 状态目录保留期、有界解压/读取、子进程/FD 防泄漏与脏数据韧性回归测试。"""

import asyncio
import gzip
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from threading import BoundedSemaphore, Event
from typing import Any, cast
from urllib.parse import urlencode

import pytest

from rdp.api._asgi import ASGIMessage
from rdp.infra.config import StorageConfig, StorageRootConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
    InputError,
)
from rdp.infra.fs_readonly import open_file as readonly_open_file
from rdp.infra.hf_token import CREDENTIAL_FILENAME, read_hf_token
from rdp.infra.storage import DeviceNumber, MountInspector
from rdp.jobs import _file_video
from rdp.jobs import logs as logs_mod
from rdp.jobs._download_receipt import DOWNLOAD_RECEIPT_FILENAME, read_download_receipt
from rdp.jobs._lerobot_inspect import (
    SubsetInspectSpec,
    inspect_lerobot_shallow,
    inspect_lerobot_subset,
)
from rdp.jobs._process_io import reap_process_in_background, run_bounded_command
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.file_viewer import AccessSlot, FileViewerService, stat_dir_entry
from rdp.jobs.logs import JobLog, JobLogMetadata
from rdp.jobs.maintenance import MaintenanceService
from rdp.jobs.model_registry.weights_scan import (
    WeightsScanSnapshot,
    measure_weight_dir,
    read_weights_scan_snapshot,
    weights_scan_snapshot_path,
    write_weights_scan_snapshot,
)
from rdp.jobs.navwrite import previews as previews_mod
from rdp.jobs.navwrite.changes import read_change_record
from rdp.jobs.navwrite.previews import read_gzip_bounded, read_preview
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.records import find_jobs
from rdp.jobs.storage_sync import store as sync_store
from rdp.jobs.storage_sync.models import (
    StorageSyncPreviewReport,
    StorageSyncScanParams,
    build_report_summary,
)
from rdp.jobs.storage_sync.scanner import (
    fit_dataset_name_utf8,
    removed_target_dirname,
    scan_storage_roots,
)
from rdp.jobs.types import JobProgress, JobState, JobSummary, RecoveryMode
from tests.accounts.accounts_support import NOW as ACCOUNT_NOW
from tests.datasets.dataset_api_support import browser_case
from tests.jobs.jobs_storage_support import job_database, job_row
from tests.support.nav_manifest import FakeNavigation

_BASE_NOW = datetime(2026, 12, 6, 8, 0, 0, tzinfo=UTC)


def _bind_viewer(case: Any, nav: FakeNavigation, *, timeout_s: int = 2) -> None:
    """绑定指向临时假导航层的 FileViewerService。"""
    devices = {
        root.uuid: DeviceNumber(8, index + 1) for index, root in enumerate(nav.storage_roots)
    }
    table = "\n".join(
        f"{index + 1} 0 8:{index + 1} / {root.path} rw - ext4 /dev/fake rw"
        for index, root in enumerate(nav.storage_roots)
    )
    case.app.state.file_viewer_service = FileViewerService(
        case.engine,
        nav.nav_root,
        MountInspector(nav.storage_roots, lambda: table, devices.get, lambda: ACCOUNT_NOW),
        StorageConfig(access_timeout_s=timeout_s),
    )


def test_job_log_cap_emits_single_notice_and_preserves_terminal_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：过程日志达上限后仅写一次省略提示，但终态诊断、中断记录与尾部摘要仍完整落盘。"""
    monkeypatch.setattr(logs_mod, "JOB_LOG_MAX_FILE_BYTES", 450)
    with job_database(tmp_path / "state") as (engine, paths):
        with session_scope(engine) as session:
            session.add(job_row(JobState.RUNNING, job_id=71))
        with session_scope(engine, read_only=True) as session:
            record = find_jobs(session, (71,))[71]

        log_path = paths.logs / "capped.log"
        job_log = JobLog(log_path)
        try:
            job_log.write_header(record, JobLogMetadata(None, None, None))
            for idx in range(30):
                job_log.write_line(
                    f"stdout tool│长过程输出行编号={idx:03d}-填充内容", now=_BASE_NOW
                )
            job_log.write_lines(["stdout tool│批量补写1", "stdout tool│批量补写2"], now=_BASE_NOW)
            job_log.write_diagnostic(
                Diagnostic(
                    level=DiagnosticLevel.WARNING,
                    category=DiagnosticCategory.INPUT,
                    stage="执行",
                    source="测试",
                    objects=(),
                    rule="TEST_CAP",
                    actual="示例告警",
                    expected="正常保留",
                    consequence="无",
                    next_step="无",
                ),
                now=_BASE_NOW,
            )
            job_log.write_interruption(
                None, RecoveryMode.INTERRUPT, now=_BASE_NOW, reason="示例重启恢复"
            )
            progress = JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name="完成",
                done=1,
                total=1,
                unit="项",
                total_items=1,
                failed_items=0,
                warning_count=1,
            )
            job_log.write_summary(
                JobSummary(
                    state=JobState.COMPLETED,
                    outcome=JobOutcome.SUCCEEDED,
                    progress=progress,
                    total_items=1,
                    failed_items=0,
                    warning_count=1,
                    aborted=False,
                    elapsed_s=1.0,
                    artifacts=(),
                    tool_exit_code=0,
                ),
                now=_BASE_NOW,
            )
        finally:
            job_log.close()

        content = log_path.read_text(encoding="utf-8")
        assert content.count("上限，后续过程输出省略") == 1
        assert "长过程输出行编号=029" not in content
        assert "批量补写1" not in content
        assert "TEST_CAP" in content
        assert "interruption=" in content
        assert "作业结尾 summary=" in content


def test_maintenance_prunes_expired_logs_scratch_runs_and_temp_files(tmp_path: Path) -> None:
    """验证契约：维护作业清理超期终态日志、无活跃作业时的陈旧临时目录、超期运行单及残留 .tmp 文件。"""
    with job_database(tmp_path / "state") as (engine, paths):
        old_row = job_row(JobState.COMPLETED, job_id=10)
        old_row.ended_at = _BASE_NOW - timedelta(days=45)
        old_row.log_path = "logs/示例：数数/old_10.log"

        recent_row = job_row(JobState.COMPLETED, job_id=11)
        recent_row.ended_at = _BASE_NOW - timedelta(days=5)
        recent_row.log_path = "logs/示例：数数/recent_11.log"

        running_row = job_row(JobState.RUNNING, job_id=12)

        old_log = paths.root / "logs/示例：数数/old_10.log"
        recent_log = paths.root / "logs/示例：数数/recent_11.log"
        old_log.write_text("expired\n", encoding="utf-8")
        recent_log.write_text("recent\n", encoding="utf-8")

        with session_scope(engine) as session:
            session.add_all([old_row, recent_row, running_row])

        stale_scratch = paths.tool_scratch / "job-10"
        stale_scratch.mkdir(parents=True)
        (stale_scratch / "payload.bin").write_bytes(b"123")
        fresh_scratch = paths.tool_scratch / "job-11"
        fresh_scratch.mkdir(parents=True)

        paths.tool_runs.mkdir(parents=True, exist_ok=True)
        stale_run = paths.tool_runs / "10.json"
        fresh_run = paths.tool_runs / "11.json"
        active_run = paths.tool_runs / "12.json"
        for target in (stale_run, fresh_run, active_run):
            target.write_text("{}", encoding="utf-8")

        stale_preview_tmp = paths.nav_previews / ".preview.99.tmp"
        nav_snapshots = paths.root / "nav-snapshots"
        nav_snapshots.mkdir(parents=True, exist_ok=True)
        stale_snap_tmp = nav_snapshots / ".snap.tar.gz.tmp-123"
        stale_dot_tmp = nav_snapshots / ".tmp-orphan"
        stale_preview_tmp.write_bytes(b"tmp")
        stale_snap_tmp.write_bytes(b"tmp")
        stale_dot_tmp.write_bytes(b"tmp")

        ten_days_ago = (_BASE_NOW - timedelta(days=10)).timestamp()
        forty_days_ago = (_BASE_NOW - timedelta(days=40)).timestamp()
        two_days_ago = (_BASE_NOW - timedelta(days=2)).timestamp()
        os.utime(stale_scratch, (ten_days_ago, ten_days_ago))
        os.utime(fresh_scratch, (_BASE_NOW.timestamp(), _BASE_NOW.timestamp()))
        os.utime(stale_run, (forty_days_ago, forty_days_ago))
        os.utime(active_run, (forty_days_ago, forty_days_ago))
        os.utime(fresh_run, (two_days_ago, two_days_ago))
        os.utime(stale_preview_tmp, (two_days_ago, two_days_ago))
        os.utime(stale_snap_tmp, (two_days_ago, two_days_ago))
        os.utime(stale_dot_tmp, (two_days_ago, two_days_ago))

        svc = MaintenanceService(engine, error_retention_days=30, paths=paths)
        # 存在运行中非维护作业时，保留 tool-scratch 且不删活跃作业的 tool-runs 状态文件。
        svc.purge_logs(_BASE_NOW)
        assert not old_log.exists()
        assert recent_log.exists()
        assert stale_scratch.exists()
        assert not stale_run.exists()
        assert active_run.exists()
        assert fresh_run.exists()
        assert not stale_preview_tmp.exists()
        assert not stale_snap_tmp.exists()
        assert not stale_dot_tmp.exists()

        with session_scope(engine) as session:
            active = session.get(type(running_row), 12)
            assert active is not None
            session.delete(active)
            session.flush()
            session.add(job_row(JobState.COMPLETED, job_id=12))
        svc.purge_logs(_BASE_NOW)
        assert not stale_scratch.exists()
        assert fresh_scratch.exists()


def test_weights_scan_snapshot_retention_size_cap_and_oserror_translation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：权重扫描快照至少保留最新 20 份并清理 >7 天旧文件；超 32 MiB 返回 None，写错误转 ExternalError。"""
    with job_database(tmp_path / "state") as (_engine, paths):
        old_ts = time.time() - 10 * 86_400
        for job_id in range(1, 25):
            snap = WeightsScanSnapshot(
                job_id=job_id,
                arch_id=1,
                arch_slug="pi0",
                storage_root_name="nas",
                weights_base_rel_dir="weights/pi0",
                scanned_at=_BASE_NOW,
                root_online=True,
                dir_exists=True,
                existing_updated=0,
                missing_marked=0,
                transferring_count=0,
                auto_registered_count=0,
            )
            written = write_weights_scan_snapshot(paths, snap)
            os.utime(written, (old_ts + job_id, old_ts + job_id))

        latest = WeightsScanSnapshot(
            job_id=25,
            arch_id=1,
            arch_slug="pi0",
            storage_root_name="nas",
            weights_base_rel_dir="weights/pi0",
            scanned_at=_BASE_NOW,
            root_online=True,
            dir_exists=True,
            existing_updated=1,
            missing_marked=0,
            transferring_count=0,
            auto_registered_count=0,
        )
        write_weights_scan_snapshot(paths, latest)
        remaining_ids = sorted(
            int(item.stem.rsplit("-", 1)[1])
            for item in paths.nav_previews.glob("model-weights-scan-*.json")
        )
        assert len(remaining_ids) == 20
        assert remaining_ids[0] == 6 and remaining_ids[-1] == 25

        oversized_path = weights_scan_snapshot_path(paths, 99)
        with oversized_path.open("wb") as stream:
            stream.truncate(33 * 1024 * 1024)
        assert read_weights_scan_snapshot(paths, 99) is None

        def fail_mkstemp(*_args: object, **_kwargs: object) -> Any:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr("tempfile.NamedTemporaryFile", fail_mkstemp)
        with pytest.raises(ExternalError):
            write_weights_scan_snapshot(paths, latest)


def test_bounded_gzip_rejects_bomb_and_scan_report_caches_by_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：流式 gzip 解压拦截超限压缩炸弹而不分配全量内存，且存储同步报告命中单槽缓存。"""
    with job_database(tmp_path / "state") as (_engine, paths):
        monkeypatch.setattr(previews_mod, "MAX_GZIP_DECOMPRESSED_BYTES", 64 * 1024)

        bomb_payload = gzip.compress(b"0" * (256 * 1024), mtime=0)
        assert len(bomb_payload) < 2048
        bomb_preview = paths.nav_previews / "1.json.gz"
        bomb_preview.write_bytes(bomb_payload)
        with pytest.raises(ValueError, match="解压后体积超过"):
            read_gzip_bounded(bomb_preview, max_decompressed_bytes=64 * 1024)
        with pytest.raises(InputError):
            read_preview(paths, 1)

        bomb_sync = paths.nav_previews / "storage-sync-scan-2.json.gz"
        bomb_sync.write_bytes(bomb_payload)
        with pytest.raises(InputError):
            sync_store.read_scan_report(paths, 2)

        paths.nav_changes.mkdir(parents=True, exist_ok=True)
        bomb_change = paths.nav_changes / "3.json.gz"
        bomb_change.write_bytes(bomb_payload)
        with pytest.raises(InputError):
            read_change_record(paths, 3)

        monkeypatch.setattr(previews_mod, "MAX_GZIP_DECOMPRESSED_BYTES", 256 * 1024 * 1024)
        report = StorageSyncPreviewReport(
            scan_job_id=7,
            nav_root=str(tmp_path / "nav"),
            created_at=_BASE_NOW,
            scanned_roots=(),
            offline_roots=(),
            new_datasets=(),
            renames_or_replacements=(),
            existing_updates=(),
            suspected_removals=(),
            path_migrations=(),
            diagnostics=(),
            summary=build_report_summary(
                scanned_roots=(),
                new_datasets=(),
                renames_or_replacements=(),
                existing_updates=(),
                suspected_removals=(),
                path_migrations=(),
                diagnostics=(),
            ),
        )
        sync_store.write_scan_report(paths, report)
        decompress_calls = 0
        orig_read_gzip = sync_store.read_gzip_bounded

        def counting_read_gzip(path: Path) -> bytes:
            nonlocal decompress_calls
            decompress_calls += 1
            return orig_read_gzip(path)

        monkeypatch.setattr(sync_store, "read_gzip_bounded", counting_read_gzip)
        first = sync_store.read_scan_report(paths, 7)
        second = sync_store.read_scan_report(paths, 7)
        assert first == second
        assert decompress_calls == 1

        updated = report.model_copy(update={"offline_roots": ("nas_backup",)})
        time.sleep(0.01)
        sync_store.write_scan_report(paths, updated)
        third = sync_store.read_scan_report(paths, 7)
        assert third.offline_roots == ("nas_backup",)
        assert decompress_calls == 2


def test_run_bounded_command_kills_process_group_and_handles_d_state_reap(tmp_path: Path) -> None:
    """验证契约：超时子进程连同同组孙进程一并强杀回收；内核 D 状态阻塞进程移交守护线程收割不卡调用方。"""
    child_pid_file = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys, time, pathlib; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(p.pid)); "
        "sys.stdout.write('started\\n'); sys.stdout.flush(); "
        "time.sleep(30)"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded_command([sys.executable, "-c", code], timeout_s=0.2)

    assert child_pid_file.exists()
    grandchild_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild_pid, 0)
            time.sleep(0.02)
        except ProcessLookupError:
            break
    with pytest.raises(ProcessLookupError):
        os.kill(grandchild_pid, 0)

    unblock = Event()
    reaped = Event()

    class _FakeStuckProcess:
        pid = 999999

        def wait(self) -> int:
            unblock.wait(timeout=2.0)
            reaped.set()
            return -9

    reap_process_in_background(cast(subprocess.Popen[bytes], _FakeStuckProcess()))
    assert not reaped.is_set()
    unblock.set()
    assert reaped.wait(timeout=1.5)


def test_video_stream_d_state_slot_deferral_large_probe_and_nvenc_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：视频工具 D 状态延迟归还转码槽、ffprobe 支持 >64KiB JSON、NVENC 首字节前失败自动回退 libx264。"""
    slots = BoundedSemaphore(1)
    assert slots.acquire(blocking=False)
    unblock_reap = Event()

    stream = _file_video.VideoStream(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        (),
        10.0,
        slots.release,
    )

    orig_wait = stream.process.wait
    first_call = True

    def simulated_d_state_wait(timeout: float | None = None) -> int:
        nonlocal first_call
        if first_call and timeout is not None:
            first_call = False
            raise subprocess.TimeoutExpired(stream.command, timeout)
        unblock_reap.wait(timeout=3.0)
        return orig_wait(timeout=3.0)

    monkeypatch.setattr(stream.process, "wait", simulated_d_state_wait)
    stream.close()
    # D 状态进程尚未真正退出前，转码槽保持占用以防耗尽 GPU NVENC 会话。
    assert not slots.acquire(blocking=False)
    unblock_reap.set()
    deadline = time.monotonic() + 2.0
    acquired = False
    while time.monotonic() < deadline:
        if slots.acquire(blocking=False):
            acquired = True
            slots.release()
            break
        time.sleep(0.02)
    assert acquired

    # 验证 probe 循环读取 >64KiB 的 JSON 输出不截断报错。
    fake_ffprobe = tmp_path / "fake_ffprobe.py"
    padding = "x" * (90 * 1024)
    fake_ffprobe.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"print(json.dumps({{'streams': [{{'codec_name': 'h264', 'duration': '3.5', 'pad': {padding!r}}}], 'format': {{'duration': '3.5'}}}}))\n",
        encoding="utf-8",
    )
    fake_ffprobe.chmod(0o755)

    # 验证 NVENC 首字节前退出码 > 0 时自动回退 libx264 并正常产出视频流。
    fake_ffmpeg = tmp_path / "fake_ffmpeg.py"
    fake_ffmpeg.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "enc = args[args.index('-c:v') + 1]\n"
        "if 'null' in args:\n"
        "    sys.exit(0)\n"
        "if enc == 'h264_nvenc':\n"
        "    sys.stderr.write('OpenEncodeSessionEx failed: out of memory\\n')\n"
        "    sys.exit(1)\n"
        "fd_num = int(args[args.index('-fd') + 1])\n"
        "data = os.read(fd_num, 16)\n"
        "os.write(1, b'MP4_FALLBACK:' + data)\n",
        encoding="utf-8",
    )
    fake_ffmpeg.chmod(0o755)

    orig_which = shutil.which

    def mock_which(cmd: str) -> str | None:
        if cmd == "ffprobe":
            return str(fake_ffprobe)
        if cmd == "ffmpeg":
            return str(fake_ffmpeg)
        return orig_which(cmd)

    monkeypatch.setattr(shutil, "which", mock_which)

    video_file = tmp_path / "sample.mp4"
    video_file.write_bytes(b"SOURCE_BYTES")
    fd = os.open(video_file, os.O_RDONLY)
    try:
        info = _file_video.probe(fd, 5.0)
        assert info.codec == "h264" and info.duration_s == 3.5
        os.lseek(fd, 0, os.SEEK_SET)
        transcoded = _file_video.transcode(
            fd, _file_video.VideoQuery(link_name="原始数据", path="sample.mp4"), 5.0
        )
    finally:
        # 模拟 file_viewer.video_stream 在返回前立即关闭原始调用方 fd。
        os.close(fd)

    try:
        chunk = transcoded.read()
        assert chunk == b"MP4_FALLBACK:SOURCE_BYTES"
    finally:
        transcoded.close()


def test_fd_leak_guards_and_file_stream_response_error_cleanup(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：目录误作普通文件打开不泄漏 fd，且 ASGI 发送中途抛错时立即关闭流句柄归还槽位。"""
    fd_dir = Path("/proc/self/fd")
    before_fds = len(list(fd_dir.iterdir()))
    for _ in range(15):
        with pytest.raises(IsADirectoryError), readonly_open_file(tmp_path, retry_delays=()):
            pass
    hf_dir = tmp_path / CREDENTIAL_FILENAME
    hf_dir.mkdir()
    for _ in range(15):
        with pytest.raises(ExternalError):
            read_hf_token(tmp_path)
    after_fds = len(list(fd_dir.iterdir()))
    assert after_fds <= before_fds + 1

    target = (fake_nav.nav_root / "按任务/libero_10/原始数据").resolve()
    (target / "big_stream.bin").write_bytes(b"z" * (2 * 1024 * 1024))
    with browser_case(tmp_path / "viewer_state", fake_nav) as case:
        _bind_viewer(case, fake_nav)
        cookie = "; ".join(f"{key}={value}" for key, value in case.client.cookies.items())

        async def run_broken_send() -> None:
            sent_request = False

            async def receive() -> ASGIMessage:
                nonlocal sent_request
                if not sent_request:
                    sent_request = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message: ASGIMessage) -> None:
                if message["type"] == "http.response.body":
                    raise OSError("client disconnected mid-stream")

            scope: ASGIMessage = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "server": ("testserver", 80),
                "client": ("127.0.0.1", 12345),
                "root_path": "",
                "path": "/api/datasets/dataset-14/file",
                "query_string": urlencode(
                    {"link_name": "原始数据", "path": "big_stream.bin"}
                ).encode(),
                "headers": [(b"cookie", cookie.encode())],
            }
            with suppress(OSError):
                await case.app(scope, receive, send)

        asyncio.run(run_broken_send())
        # 验证全部 32 个 AccessSlot 均已完整归还，无任何泄漏。
        acquired_slots = [AccessSlot() for _ in range(32)]
        for slot in acquired_slots:
            slot.release()


def test_dirty_data_surrogates_bom_and_nan_resilience(tmp_path: Path) -> None:
    """验证契约：孤立代理码点目录名、UTF-8 BOM 与 NaN/Inf/畸形索引均被优雅隔离或清洗而不崩溃。"""
    storage_dir = tmp_path / "storage_root"
    storage_dir.mkdir()
    bad_str = os.fsdecode(b"bad_\xff\xfe_dir")
    bad_dir_path = storage_dir / bad_str
    bad_dir_path.mkdir()
    (bad_dir_path / os.fsdecode(b"part_\xff.tmp")).write_bytes(b"1")
    (storage_dir / os.fsdecode(b"bad_\xff_file.bin")).write_bytes(b"ok")
    (storage_dir / "bad_sym").symlink_to(os.fsdecode(b"target_\xff_name"))

    safe_ds_name = fit_dataset_name_utf8(bad_str, "__nas")
    safe_ds_name.encode("utf-8")
    removed_name = removed_target_dirname("dataset-9", bad_str)
    removed_name.encode("utf-8")

    # measure_weight_dir 遇到含代理码点的目录与临时标记文件时产出可合法 UTF-8 编码的观察结果。
    obs = measure_weight_dir(
        bad_dir_path, now_ts=_BASE_NOW.timestamp(), grace_s=60.0, checkpoint=lambda: None
    )
    obs.rel_name.encode("utf-8")
    assert obs.transferring_reason is not None
    obs.transferring_reason.encode("utf-8")

    # 公开 scan_storage_roots 跳过非 UTF-8 顶层目录并写入合法 UTF-8 诊断，model_dump_json 不崩溃。
    nav_root = tmp_path / "nav_empty"
    for view_dir in ("按任务", "按格式"):
        (nav_root / view_dir).mkdir(parents=True)
    with job_database(tmp_path / "scan_state") as (engine, _paths):
        deps = RescanDependencies(
            engine=engine,
            nav_root=nav_root,
            storage=None,
            roots=(StorageRootConfig(name="nas", path=storage_dir, writable=True),),
        )
        sync_report = scan_storage_roots(
            deps,
            StorageSyncScanParams(),
            scan_job_id=1,
            now=_BASE_NOW,
            checkpoint=lambda: None,
            retry_delays=(),
        )
        sync_report.model_dump_json().encode("utf-8")
        assert sync_report.new_datasets == ()
        assert any(item.category == "unrecognized" for item in sync_report.diagnostics)

    dir_fd = os.open(storage_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with os.scandir(dir_fd) as entries:
            items = [stat_dir_entry(entry, dir_fd) for entry in entries]
        assert len(items) == 3
        for item in items:
            item.model_dump_json().encode("utf-8")
    finally:
        os.close(dir_fd)

    # 验证 UTF-8 BOM 在下载回执与 LeRobot 检查中正常识别，且 NaN/畸形索引优雅降级不崩溃。
    ds_dir = tmp_path / "lerobot_bom"
    (ds_dir / "meta").mkdir(parents=True)
    (ds_dir / "data" / "chunk-000").mkdir(parents=True)
    bom = b"\xef\xbb\xbf"
    info_doc = {
        "codebase_version": "v2.1",
        "robot_type": "aloha",
        "fps": 30,
        "total_episodes": 1,
        "total_frames": 2,
        "total_tasks": 1,
        "features": {
            "observation.state": {"dtype": "float32", "shape": [2]},
            "action": {"dtype": "float32", "shape": [2]},
        },
    }
    (ds_dir / "meta" / "info.json").write_bytes(bom + json.dumps(info_doc).encode("utf-8"))
    (ds_dir / "meta" / "episodes.jsonl").write_bytes(bom + b'{"episode_index": 0, "length": 2}\n')
    (ds_dir / "meta" / "tasks.jsonl").write_bytes(bom + b'{"task_index": 0, "task": "pick cube"}\n')
    (ds_dir / "meta" / "stats.json").write_bytes(
        bom + b'{"action": {"min": [0.0, 0.0], "max": [1.0, 1.0]}}\n'
    )
    receipt_doc = {
        "schema_version": 1,
        "repo_id": "org/demo",
        "commit": "abc12345",
    }
    (ds_dir / DOWNLOAD_RECEIPT_FILENAME).write_bytes(bom + json.dumps(receipt_doc).encode("utf-8"))

    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    table = pa.table(
        {
            "observation.state": [[0.1, 0.2], [0.2, 0.3]],
            "action": [[0.5, 0.6], [0.8, 0.9]],
            "episode_index": [0, 0],
            "frame_index": [0, 1],
            "timestamp": [0.0, 1.0 / 30.0],
            "task_index": [0, 0],
        }
    )
    pq.write_table(table, ds_dir / "data" / "chunk-000" / "episode_000000.parquet")

    receipt = read_download_receipt(ds_dir)
    assert receipt is not None and receipt.repo_id == "org/demo"

    shallow_ok = inspect_lerobot_shallow(ds_dir)
    assert shallow_ok.is_complete is True and shallow_ok.robot_type == "aloha"
    relaxed_spec = SubsetInspectSpec(min_episode_frames_warn=1, min_cameras_warn=0)
    subset_ok = inspect_lerobot_subset(ds_dir, relaxed_spec)
    assert subset_ok.verdict == "pass"
    subset_ok.model_dump_json().encode("utf-8")

    # 注入畸形 episode_index / length 与 NaN stats.json，验证优雅降级为结构化检查失败/告警而非崩溃。
    (ds_dir / "meta" / "episodes.jsonl").write_bytes(
        b'{"episode_index": "bad_idx", "length": null}\n'
    )
    (ds_dir / "meta" / "stats.json").write_bytes(b'{"action": {"min": [NaN]}}\n')
    subset_dirty = inspect_lerobot_subset(ds_dir, SubsetInspectSpec())
    assert subset_dirty.verdict == "fail"
    by_code = {
        item.code: item.status for item in (*subset_dirty.l1_checks, *subset_dirty.l2_checks)
    }
    assert by_code["counts_consistency"] == "fail"
    assert by_code["stats_validity"] == "warn"
    subset_dirty.model_dump_json().encode("utf-8")

    # info.json 含 NaN 时浅层检查记录 parse_error 而不崩溃。
    (ds_dir / "meta" / "info.json").write_bytes(b'{"codebase_version": "v2.1", "fps": NaN}')
    shallow_nan = inspect_lerobot_shallow(ds_dir)
    assert shallow_nan.is_complete is False and shallow_nan.parse_error is not None
