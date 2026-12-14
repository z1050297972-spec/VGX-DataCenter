"""egopro2lerobot 单元测试与真实数据回归套件（全部对源盘只读，产物仅写临时目录）。"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np
import pyarrow.parquet as pq
import pytest

from egopro2lerobot import convert, discover, fsio, publish, stream, verify

TOOL_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = TOOL_ROOT / "bin" / "egopro2lerobot"
LEROBOT_062_PY = Path("/home/shawn/miniconda3/envs/lerobot/bin/python")

OFFICIAL_DEMO_MCAP = Path(
    "/mnt/dataset2/EgoProDemo/EgoProStandard-body/mcap/Adjust Shelf Labels/"
    "5800ed0b-0fd7-438d-89a8-ef23de66723d.mcap"
)
OFFICIAL_DEMO_LEROBOT = Path(
    "/mnt/dataset2/EgoProDemo/EgoProStandard-body/lerobot/Adjust Shelf Labels/"
    "5800ed0b-0fd7-438d-89a8-ef23de66723d"
)

STD_SAMPLES = [
    Path(
        "/mnt/dataset1/EgoProStandard/mcap/Affix Shipping Label to Package/"
        "5e73bcbc-2559-4b64-80a7-61a7f6179c4f.mcap"
    ),
    Path(
        "/mnt/dataset1/EgoProStandard/mcap/Arrange Pillows Properly/"
        "375b7f72-4c62-4353-82c6-3e893b683db6.mcap"
    ),
    Path(
        "/mnt/dataset1/EgoProStandard/mcap/Flatten Cardboard Boxes for Recycling/"
        "5604bada-13b6-4e65-b683-95c658e89867.mcap"
    ),
]


def _nvme_tempdir(prefix: str = "egopro2lerobot-test-") -> tempfile.TemporaryDirectory[str]:
    """在真实 NVMe 磁盘上建临时目录，避免本机 tmpfs /tmp 触发防 OOM 拦截。"""
    base = Path.home() / ".cache"
    base.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=prefix, dir=str(base))


def _max_nested_diff(a: Any, b: Any) -> float:
    if isinstance(a, list) and isinstance(b, list):
        assert len(a) == len(b)
        return max((_max_nested_diff(x, y) for x, y in zip(a, b, strict=True)), default=0.0)
    return abs(float(a) - float(b))


# --------------------------------------------------------------------------- 1. 权限与 NFSv3 加固测试


def test_open_fd_noatime_eperm_fallback(tmp_path: Path) -> None:
    """验证契约：O_NOATIME 触发 EPERM 时精准回退普通只读打开并成功读取。"""
    sample = tmp_path / "sample.bin"
    sample.write_bytes(b"hello-egopro")
    real_open = os.open
    calls: list[int] = []

    def fake_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        calls.append(flags)
        if flags & getattr(os, "O_NOATIME", 0):
            raise OSError(errno.EPERM, "Operation not permitted")
        return real_open(path, flags, *args, **kwargs)

    with mock.patch("os.open", side_effect=fake_open):
        with fsio.open_ro(sample) as f:
            assert f.read() == b"hello-egopro"
    assert len(calls) == 2


def test_retry_nfs_eacces_refreshes_parent_cache(tmp_path: Path) -> None:
    """验证契约：遇瞬时 EACCES/ESTALE 时触发父目录 READDIRPLUS 缓存刷新并在退避后恢复。"""
    target = tmp_path / "file.parquet"
    attempts = 0

    def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError(errno.EACCES, "Permission denied")
        if attempts == 2:
            raise OSError(errno.ESTALE, "Stale file handle")
        return "recovered"

    with mock.patch.object(fsio, "refresh_parent_cache") as mock_refresh:
        res = fsio.retry_nfs(flaky, refresh_path=target, delays=(0.001, 0.001, 0.001))
    assert res == "recovered"
    assert attempts == 3
    assert mock_refresh.call_count == 2


def test_is_infra_io_error_classification() -> None:
    """验证契约：严格区分存储/权限基础设施错误与普通坏数据解析异常。"""
    assert fsio.is_infra_io_error(PermissionError(errno.EACCES, "denied"))
    assert fsio.is_infra_io_error(OSError(errno.ESTALE, "stale"))
    assert fsio.is_infra_io_error(OSError(errno.ENOSPC, "no space"))
    assert fsio.is_infra_io_error(OSError(errno.EROFS, "read-only"))
    assert fsio.is_infra_io_error(fsio.InfraIOError("nas offline"))
    assert not fsio.is_infra_io_error(ValueError("bad protobuf"))
    assert not fsio.is_infra_io_error(EOFError("truncated mcap"))


def test_copy_file_atomic_no_chmod_and_optional_hash(tmp_path: Path) -> None:
    """验证契约：原子分块写盘不调用 chmod/copy2，支持字节核对与可选 SHA-256 核对。"""
    src = tmp_path / "src.bin"
    payload = os.urandom(256 * 1024)
    src.write_bytes(payload)
    dst1 = tmp_path / "out1" / "dst.bin"
    dst2 = tmp_path / "out2" / "dst.bin"

    with mock.patch("os.chmod", side_effect=AssertionError("禁止调用 chmod")):
        size1, hash1 = fsio.copy_file_atomic(src, dst1, verify_hash=False)
        size2, hash2 = fsio.copy_file_atomic(src, dst2, verify_hash=True)

    assert size1 == len(payload) and hash1 is None
    assert size2 == len(payload) and hash2 is not None and len(hash2) == 64
    assert dst1.read_bytes() == payload
    assert dst2.read_bytes() == payload


def test_atomic_publish_dir_refuses_overwrite(tmp_path: Path) -> None:
    """验证契约：目标目录已存在时拒绝静默覆盖。"""
    inc = tmp_path / ".ep.incoming"
    fin = tmp_path / "ep"
    inc.mkdir()
    (inc / "new.txt").write_text("new", encoding="utf-8")
    fin.mkdir()
    (fin / "old.txt").write_text("old", encoding="utf-8")

    with pytest.raises(FileExistsError):
        fsio.atomic_publish_dir(inc, fin)
    assert (fin / "old.txt").read_text(encoding="utf-8") == "old"


def test_launcher_version_and_no_pycache() -> None:
    """验证契约：启动器可独立执行且绝不在工具目录内生成 __pycache__。"""
    out = subprocess.check_output([str(LAUNCHER), "--version"], text=True).strip()
    assert out.startswith("egopro2lerobot ")
    pycache_dirs = list(TOOL_ROOT.rglob("__pycache__"))
    assert pycache_dirs == [], f"工具目录出现未预期缓存：{pycache_dirs}"


# --------------------------------------------------------------------------- 2. 内存、tmpfs、WAL 与发现过滤测试


def test_tmpfs_guard_blocks_tmp_work_root() -> None:
    """验证契约：本机 /tmp 为 tmpfs 时，批处理默认拒绝将其当作 --work-root。"""
    if not fsio.is_memory_fs("/tmp"):
        pytest.skip("/tmp 在当前环境不是 tmpfs")
    with pytest.raises(fsio.ToolError, match="内存盘"):
        fsio.ensure_non_tmpfs("/tmp/egopro_should_reject", allow_tmpfs=False)
    fsio.ensure_non_tmpfs("/tmp/egopro_allowed", allow_tmpfs=True)


def test_wal_replay_truncates_torn_tail_line(tmp_path: Path) -> None:
    """验证契约：WAL 尾行因掉电半截损坏时自动截断恢复，保留前序完整记录。"""
    journal = tmp_path / "journal.jsonl"
    good1 = json.dumps({"op": "complete", "task": "T1", "uuid": "u1"}) + "\n"
    good2 = json.dumps({"op": "skip", "task": "T1", "uuid": "u2", "reason": "broken"}) + "\n"
    torn = '{"op": "complete", "task": "T1", "uu'
    journal.write_bytes((good1 + good2 + torn).encode("utf-8"))

    completed, skipped, truncated = stream.replay_journal(journal)
    assert completed == {("T1", "u1")}
    assert skipped == {("T1", "u2")}
    assert truncated == 1
    assert journal.read_text(encoding="utf-8") == good1 + good2


def test_discover_skips_aria2_zero_and_symlinks(tmp_path: Path) -> None:
    """验证契约：只读扫描自动跳过 .aria2 未完成文件、0 字节文件与软链接。"""
    tdir = tmp_path / "Task A"
    tdir.mkdir()
    ok = tdir / "ok.mcap"
    ok.write_bytes(b"1234")
    inc = tdir / "downloading.mcap"
    inc.write_bytes(b"1234")
    (tdir / "downloading.mcap.aria2").write_bytes(b"ctrl")
    zero = tdir / "empty.mcap"
    zero.write_bytes(b"")
    link = tdir / "link.mcap"
    link.symlink_to(ok)

    items, skipped = discover.discover_mcaps([tmp_path])
    assert [it.file_uuid for it in items] == ["ok"]
    assert len(skipped["incomplete"]) == 1
    assert len(skipped["zero_bytes"]) == 1


def test_stream_memory_backpressure_and_infra_error() -> None:
    """验证契约：可用内存持续低于阈值时触发 InfraIOError 暂停并保留断点；不静默跳过。"""
    with _nvme_tempdir() as td:
        root = Path(td)
        raw_task = root / "raw" / "Fake Task"
        raw_task.mkdir(parents=True)
        (raw_task / "ep1.mcap").write_bytes(b"not-a-valid-mcap")
        work = root / "work"
        pub = root / "pub"
        pub.mkdir()

        cfg = stream.StreamConfig(
            raw_roots=[root / "raw"],
            publish_root=pub,
            work_root=work,
            workers=1,
            min_local_free_gb=0.01,
            min_nas_free_gb=0.01,
            min_free_mem_mb=999_999.0,  # 强制触发内存背压
        )
        with (
            mock.patch.object(stream, "_MEM_BACKPRESSURE_TIMEOUT_S", 0.1),
            mock.patch("time.sleep"),
        ):
            with pytest.raises(fsio.InfraIOError, match="可用内存持续不足"):
                stream.run_stream(cfg)


def test_stream_corrupt_mcap_skipped_without_leftover_stage() -> None:
    """验证契约：损坏 MCAP 记入 journal skip、不中断批处理且不留暂存目录。"""
    with _nvme_tempdir() as td:
        root = Path(td)
        raw_task = root / "raw" / "Corrupt Task"
        raw_task.mkdir(parents=True)
        (raw_task / "bad-ep.mcap").write_bytes(b"corrupted-bytes-123456")
        work = root / "work"
        pub = root / "pub"
        pub.mkdir()

        cfg = stream.StreamConfig(
            raw_roots=[root / "raw"],
            publish_root=pub,
            work_root=work,
            workers=1,
            min_local_free_gb=0.01,
            min_nas_free_gb=0.01,
            min_free_mem_mb=64.0,
        )
        summary = stream.run_stream(cfg)
        assert summary["completed"] == 0
        assert summary["skipped"] == 1
        assert not (work / "stage").exists()
        assert not list(pub.rglob("*.incoming"))
        _, skipped, _ = stream.replay_journal(work / "journal.jsonl")
        assert skipped == {("Corrupt Task", "bad-ep")}


# --------------------------------------------------------------------------- 3. 真实数据端到端回归测试


@pytest.mark.skipif(not OFFICIAL_DEMO_MCAP.is_file(), reason="本机无 EgoProDemo 配套 MCAP")
def test_real_official_egoprodemo_exact_regression() -> None:
    """验证契约：与官方 EgoProDemo 配套真值目录文件集合、Schema、数值、统计 0.0 误差一致且无多余文件。"""
    with _nvme_tempdir() as td:
        out_root = Path(td) / "EgoSuite-LightWheel"
        res = convert.convert_episode(OFFICIAL_DEMO_MCAP, out_root)
        gen_dir = res.output_dir
        assert gen_dir == out_root / "Adjust Shelf Labels" / "5800ed0b-0fd7-438d-89a8-ef23de66723d"

        # 严格校验无多余溯源/指纹/临时文件
        gen_rels = sorted(str(p.relative_to(gen_dir)) for p in gen_dir.rglob("*") if p.is_file())
        off_rels = sorted(
            str(p.relative_to(OFFICIAL_DEMO_LEROBOT))
            for p in OFFICIAL_DEMO_LEROBOT.rglob("*")
            if p.is_file()
        )
        assert gen_rels == off_rels, f"文件集合不完全一致：\nGEN={gen_rels}\nOFF={off_rels}"

        assert json.loads((gen_dir / "meta/info.json").read_text()) == json.loads(
            (OFFICIAL_DEMO_LEROBOT / "meta/info.json").read_text()
        )
        assert json.loads((gen_dir / "annotation.json").read_text()) == json.loads(
            (OFFICIAL_DEMO_LEROBOT / "annotation.json").read_text()
        )
        assert json.loads((gen_dir / "bad_frame_ratio.json").read_text()) == json.loads(
            (OFFICIAL_DEMO_LEROBOT / "bad_frame_ratio.json").read_text()
        )

        gen_data = pq.read_table(gen_dir / "data/chunk-000/file-000.parquet")
        off_data = pq.read_table(OFFICIAL_DEMO_LEROBOT / "data/chunk-000/file-000.parquet")
        assert gen_data.schema.equals(off_data.schema)
        for col in off_data.column_names:
            diff = float(np.max(np.abs(np.asarray(gen_data[col].to_pylist()) - np.asarray(off_data[col].to_pylist()))))
            assert diff == 0.0, f"data 列 {col} 误差={diff}"

        gen_stats = json.loads((gen_dir / "meta/stats.json").read_text())
        off_stats = json.loads((OFFICIAL_DEMO_LEROBOT / "meta/stats.json").read_text())
        assert list(gen_stats.keys()) == list(off_stats.keys())
        for k in off_stats:
            for sk in off_stats[k]:
                assert _max_nested_diff(gen_stats[k][sk], off_stats[k][sk]) == 0.0

        gen_ep = pq.read_table(gen_dir / "meta/episodes/chunk-000/file-000.parquet")
        off_ep = pq.read_table(OFFICIAL_DEMO_LEROBOT / "meta/episodes/chunk-000/file-000.parquet")
        assert gen_ep.schema.equals(off_ep.schema)
        for col in off_ep.column_names:
            gv, ov = gen_ep[col][0].as_py(), off_ep[col][0].as_py()
            if isinstance(ov, (int, float)) or (isinstance(ov, list) and ov and isinstance(ov[0], (int, float, list))):
                assert _max_nested_diff(gv, ov) == 0.0
            else:
                assert gv == ov

        ver = verify.verify_episode(
            gen_dir,
            raw_mcap=OFFICIAL_DEMO_MCAP,
            check_load=True,
            extra_lerobot_python=LEROBOT_062_PY if LEROBOT_062_PY.is_file() else None,
        )
        assert ver["raw_pixel_diff"] == 0


@pytest.mark.skipif(not all(p.is_file() for p in STD_SAMPLES), reason="本机缺少 EgoProStandard 测试样本")
def test_real_egoprostandard_stream_multifps_and_resume() -> None:
    """验证契约：多帧率（24.999/30.0/36.011）并发 stream、输出路径规范、无多余文件、双环境校验与断点续跑。"""
    with _nvme_tempdir() as td:
        root = Path(td)
        work = root / "work"
        pub = root / "EgoSuite-LightWheel"
        pub.mkdir()

        cfg = stream.StreamConfig(
            raw_roots=list(STD_SAMPLES),
            publish_root=pub,
            work_root=work,
            workers=2,
            verify_hash=False,
            min_local_free_gb=0.5,
            min_nas_free_gb=0.5,
            min_free_mem_mb=512.0,
        )
        s1 = stream.run_stream(cfg)
        assert s1["completed"] == 3
        assert s1["skipped"] == 0
        assert not (work / "stage").exists()

        # 检查精确目录布局 <EgoSuite-LightWheel>/<原任务目录名>/<mcap文件名>/ 且无多余文件
        for src in STD_SAMPLES:
            ep_dir = pub / src.parent.name / src.stem
            assert ep_dir.is_dir()
            rels = sorted(str(p.relative_to(ep_dir)) for p in ep_dir.rglob("*") if p.is_file())
            assert rels == sorted(verify.REQUIRED_FILES)
            ver = verify.verify_episode(
                ep_dir,
                raw_mcap=src,
                check_load=True,
                extra_lerobot_python=LEROBOT_062_PY if LEROBOT_062_PY.is_file() else None,
            )
            assert ver["raw_pixel_diff"] == 0

        # 第二次运行：通过 WAL 秒级跳过全部 3 条
        s2 = stream.run_stream(cfg)
        assert s2["completed"] == 0
        assert s2["already_done"] == 3

        # 即使删除 WAL，目标目录已存在完整 meta/info.json 时依然安全跳过不覆盖
        (work / "journal.jsonl").unlink()
        s3 = stream.run_stream(cfg)
        assert s3["completed"] == 0
        assert s3["already_published"] == 3
