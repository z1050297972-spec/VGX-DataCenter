"""Unit tests for lingbot_pretrain_utils/dataset_seal.py (Contract C4)."""

from __future__ import annotations

import builtins
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

UTILS_DIR = Path(__file__).resolve().parent.parent
if str(UTILS_DIR) not in sys.path:
    sys.path.insert(0, str(UTILS_DIR))

import dataset_seal as ds_seal  # noqa: E402

LINGBOT_PY = Path(os.environ.get("LINGBOT_ADAPTER_PYTHON", "/home/shawn/miniconda3/envs/lingbotvla/bin/python"))


def _make_sample_dataset(root: Path, *, use_real_parquet: bool = False) -> Path:
    """Create a minimal valid LeRobot v3.0 dataset directory for sealing tests."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "meta/episodes/chunk-000").mkdir(parents=True, exist_ok=True)
    (root / "data/chunk-000").mkdir(parents=True, exist_ok=True)
    (root / "videos/observation.images.top/chunk-000").mkdir(parents=True, exist_ok=True)

    info = {
        "codebase_version": "v3.0",
        "robot_type": "test_arm",
        "total_episodes": 2,
        "total_frames": 10,
        "total_tasks": 1,
        "fps": 10,
    }
    (root / "meta/info.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    (root / ".download_receipt.json").write_text(json.dumps({"repo_id": "test/sample"}) + "\n", encoding="utf-8")
    (root / ".lingbot_adapted.json").write_text(json.dumps({"tool_version": "0.3.0", "note": "v1"}) + "\n", encoding="utf-8")
    (root / "videos/observation.images.top/chunk-000/file-000.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"A" * 256)

    if use_real_parquet or ds_seal._pq is not None:
        if ds_seal._pq is not None:
            import pyarrow as pa  # type: ignore

            tbl = pa.table({
                "observation.state": pa.array([float(i) for i in range(10)], type=pa.float32()),
                "action": pa.array([float(i) * 2.0 for i in range(10)], type=pa.float32()),
                "timestamp": pa.array([float(i) / 10.0 for i in range(10)], type=pa.float32()),
                "frame_index": pa.array([0, 1, 2, 3, 4, 0, 1, 2, 3, 4], type=pa.int64()),
                "episode_index": pa.array([0, 0, 0, 0, 0, 1, 1, 1, 1, 1], type=pa.int64()),
                "index": pa.array(list(range(10)), type=pa.int64()),
                "task_index": pa.array([0] * 10, type=pa.int64()),
            })
            ds_seal._pq.write_table(tbl, root / "data/chunk-000/file-000.parquet", compression="NONE")
            ep_tbl = pa.table({
                "episode_index": pa.array([0, 1], type=pa.int64()),
                "length": pa.array([5, 5], type=pa.int64()),
            })
            ds_seal._pq.write_table(ep_tbl, root / "meta/episodes/chunk-000/file-000.parquet", compression="NONE")
        else:
            subprocess.run(
                [
                    str(LINGBOT_PY),
                    "-c",
                    """
import sys, pyarrow as pa, pyarrow.parquet as pq
from pathlib import Path
root = Path(sys.argv[1])
tbl = pa.table({
    "observation.state": pa.array([float(i) for i in range(10)], type=pa.float32()),
    "action": pa.array([float(i) * 2.0 for i in range(10)], type=pa.float32()),
    "timestamp": pa.array([float(i) / 10.0 for i in range(10)], type=pa.float32()),
    "frame_index": pa.array([0, 1, 2, 3, 4, 0, 1, 2, 3, 4], type=pa.int64()),
    "episode_index": pa.array([0, 0, 0, 0, 0, 1, 1, 1, 1, 1], type=pa.int64()),
    "index": pa.array(list(range(10)), type=pa.int64()),
    "task_index": pa.array([0] * 10, type=pa.int64()),
})
pq.write_table(tbl, root / "data/chunk-000/file-000.parquet", compression="NONE")
ep_tbl = pa.table({
    "episode_index": pa.array([0, 1], type=pa.int64()),
    "length": pa.array([5, 5], type=pa.int64()),
})
pq.write_table(ep_tbl, root / "meta/episodes/chunk-000/file-000.parquet", compression="NONE")
""",
                    str(root),
                ],
                check=True,
            )
    else:
        # Pure stdlib fallback when running in an interpreter without pyarrow
        (root / "data/chunk-000/file-000.parquet").write_bytes(b"PAR1" + b"\x11" * 128 + b"PAR1")
        (root / "meta/episodes/chunk-000/file-000.parquet").write_bytes(b"PAR1" + b"\x22" * 64 + b"PAR1")
    return root


def test_seal_schema_path_mtime_invariance_and_verify(tmp_path: Path) -> None:
    ds_a = _make_sample_dataset(tmp_path / "dir_alpha/subset_x", use_real_parquet=True)
    sealed = ds_seal.write_dataset_seal(ds_a)
    seal_path = ds_a / ds_seal.SEAL_FILENAME
    raw_text = seal_path.read_text(encoding="utf-8")
    parsed = json.loads(raw_text)

    # Fixed 5 top-level keys in exact bounded header order
    assert list(parsed.keys()) == ["schema_version", "F", "total_episodes", "total_frames", "files"]
    assert parsed["schema_version"] == 1
    assert len(parsed["F"]) == 64
    assert parsed["total_episodes"] == 2
    assert parsed["total_frames"] == 10

    # .dataset_seal.json itself must NOT be listed
    listed_paths = [row[0] for row in parsed["files"]]
    assert ds_seal.SEAL_FILENAME not in listed_paths
    assert ".download_receipt.json" in listed_paths
    assert ".lingbot_adapted.json" in listed_paths
    # Strictly sorted in UTF-8 byte order
    assert [p.encode("utf-8") for p in listed_paths] == sorted(p.encode("utf-8") for p in listed_paths)

    # Verify passes on original path
    ver = ds_seal.verify_dataset_seal(ds_a)
    assert ver["ok"] is True
    assert ver["F"] == sealed["F"]

    # Copy to a completely different absolute path AND change mtimes -> F MUST be identical
    ds_b = tmp_path / "completely/different/abs/path/subset_y"
    shutil.copytree(ds_a, ds_b)
    for p in ds_b.rglob("*"):
        if p.is_file():
            os.utime(p, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    sealed_b = ds_seal.compute_dataset_seal(ds_b)
    assert sealed_b["F"] == sealed["F"]
    assert ds_seal.verify_dataset_seal(ds_b)["F"] == sealed["F"]


def test_same_size_same_mtime_parquet_mutation_changes_F(tmp_path: Path) -> None:
    ds = _make_sample_dataset(tmp_path / "ds_mut", use_real_parquet=True)
    sealed_before = ds_seal.write_dataset_seal(ds)
    pq_path = ds / "data/chunk-000/file-000.parquet"
    st_before = pq_path.stat()

    # Rewrite parquet changing 1 numeric value in-place with uncompressed layout -> exact same size, restore exact mtime
    if ds_seal._pq is not None:
        import pyarrow as pa  # type: ignore

        tbl = ds_seal._pq.read_table(pq_path)
        vals = tbl["observation.state"].to_pylist()
        vals[3] = 999.5
        idx = tbl.schema.get_field_index("observation.state")
        tbl2 = tbl.set_column(idx, "observation.state", pa.array(vals, type=pa.float32()))
        ds_seal._pq.write_table(tbl2, pq_path, compression="NONE")
    else:
        subprocess.run(
            [
                str(LINGBOT_PY),
                "-c",
                """
import sys, pyarrow as pa, pyarrow.parquet as pq
from pathlib import Path
p = Path(sys.argv[1])
tbl = pq.read_table(p)
vals = tbl["observation.state"].to_pylist()
vals[3] = 999.5
idx = tbl.schema.get_field_index("observation.state")
tbl2 = tbl.set_column(idx, "observation.state", pa.array(vals, type=pa.float32()))
pq.write_table(tbl2, p, compression="NONE")
""",
                str(pq_path),
            ],
            check=True,
        )
    os.utime(pq_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    st_after = pq_path.stat()
    assert st_after.st_size == st_before.st_size, "Expected identical Parquet byte size"
    assert st_after.st_mtime_ns == st_before.st_mtime_ns, "Expected identical Parquet mtime"

    # Existing seal MUST fail verification
    with pytest.raises(ds_seal.SealError, match="SHA-256 mismatch"):
        ds_seal.verify_dataset_seal(ds)

    # Recomputed F MUST differ
    sealed_after = ds_seal.compute_dataset_seal(ds)
    assert sealed_after["F"] != sealed_before["F"]


def test_adapted_marker_and_receipt_excluded_from_F_but_change_seal_sha256(tmp_path: Path) -> None:
    ds = _make_sample_dataset(tmp_path / "ds_receipt", use_real_parquet=True)
    s1 = ds_seal.write_dataset_seal(ds)
    h1 = ds_seal.seal_file_sha256(ds / ds_seal.SEAL_FILENAME)

    # Modify .lingbot_adapted.json (same byte length, different content) and re-seal
    marker = ds / ".lingbot_adapted.json"
    marker.write_text(json.dumps({"tool_version": "0.3.0", "note": "v2"}) + "\n", encoding="utf-8")
    s2 = ds_seal.write_dataset_seal(ds)
    h2 = ds_seal.seal_file_sha256(ds / ds_seal.SEAL_FILENAME)

    assert s2["F"] == s1["F"], "Modifying .lingbot_adapted.json must NOT change F"
    assert h2 != h1, "Modifying .lingbot_adapted.json MUST change seal_file_sha256"

    # Modify .download_receipt.json and re-seal -> F still invariant, seal_file_sha256 changes again
    (ds / ".download_receipt.json").write_text(json.dumps({"repo_id": "test/other_repo"}) + "\n", encoding="utf-8")
    s3 = ds_seal.write_dataset_seal(ds)
    h3 = ds_seal.seal_file_sha256(ds / ds_seal.SEAL_FILENAME)
    assert s3["F"] == s1["F"]
    assert h3 != h2


def test_68k_line_seal_bounded_header_read_and_stream_iter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dummy_sha = "sha256:" + "a" * 64
    small_entries = [ds_seal.SealFileEntry(f"data/chunk-000/file-{i:06d}.parquet", 1024 + i, dummy_sha) for i in range(500)]
    large_entries = [ds_seal.SealFileEntry(f"data/chunk-{i // 1000:03d}/file-{i % 1000:03d}.parquet", 1024 + i, dummy_sha) for i in range(68_000)]

    small_seal = tmp_path / "small.dataset_seal.json"
    large_seal = tmp_path / "large.dataset_seal.json"
    small_seal.write_text(
        ds_seal.format_seal_json(
            F="1" * 64,
            total_episodes=500,
            total_frames=50_000,
            entries=small_entries,
        ),
        encoding="utf-8",
    )
    large_seal.write_text(
        ds_seal.format_seal_json(
            F="2" * 64,
            total_episodes=68_000,
            total_frames=6_800_000,
            entries=large_entries,
        ),
        encoding="utf-8",
    )
    assert large_seal.stat().st_size > 5_000_000  # >5 MiB

    # Instrument open() to prove read_seal_header reads exact bounded bytes independent of line count
    orig_open = builtins.open
    read_counts: list[int] = []

    class _CountingBinaryReader:
        def __init__(self, inner: io.BufferedReader) -> None:
            self._inner = inner

        def read(self, n: int = -1) -> bytes:
            data = self._inner.read(n)
            read_counts[-1] += len(data)
            return data

        def __enter__(self) -> _CountingBinaryReader:
            return self

        def __exit__(self, *args: object) -> None:
            self._inner.close()

    def _tracked_open(file: object, mode: str = "r", *args: object, **kwargs: object) -> object:
        fh = orig_open(file, mode, *args, **kwargs)  # type: ignore[call-overload]
        if "b" in mode:
            read_counts.append(0)
            return _CountingBinaryReader(fh)  # type: ignore[arg-type]
        return fh

    monkeypatch.setattr(builtins, "open", _tracked_open)

    h_small = ds_seal.read_seal_header(small_seal)
    bytes_small = read_counts[-1]
    h_large = ds_seal.read_seal_header(large_seal)
    bytes_large = read_counts[-1]

    monkeypatch.undo()

    assert h_small == {"schema_version": 1, "F": "1" * 64, "total_episodes": 500, "total_frames": 50_000}
    assert h_large == {"schema_version": 1, "F": "2" * 64, "total_episodes": 68_000, "total_frames": 6_800_000}
    assert bytes_small == ds_seal.HEADER_READ_LIMIT
    assert bytes_large == ds_seal.HEADER_READ_LIMIT
    assert bytes_large == bytes_small, "Header read bytes must be strictly independent of file line count"

    # Streaming iterator reads all 68,000 entries cleanly
    count = 0
    first_e = None
    last_e = None
    for entry in ds_seal.iter_seal_files(large_seal):
        if first_e is None:
            first_e = entry
        last_e = entry
        count += 1
    assert count == 68_000
    assert first_e == large_entries[0]
    assert last_e == large_entries[-1]


def test_known_sha256_and_legacy_size_only_videos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ds = _make_sample_dataset(tmp_path / "ds_legacy", use_real_parquet=True)
    vid_rel = "videos/observation.images.top/chunk-000/file-000.mp4"
    vid_path = ds / vid_rel

    # Legacy mode: video is marked size-only, meta & parquet MUST still be sha256
    s_leg = ds_seal.write_dataset_seal(ds, legacy_size_only_videos=True)
    by_path = {e.path: e for e in s_leg["files"]}
    assert by_path[vid_rel].digest == "size-only"
    assert by_path["meta/info.json"].digest.startswith("sha256:")
    assert by_path["data/chunk-000/file-000.parquet"].digest.startswith("sha256:")
    assert ds_seal.verify_dataset_seal(ds)["ok"] is True

    # Known sha256 avoids re-reading newly written MP4
    real_vid_hex = ds_seal.compute_file_sha256(vid_path)
    hashed_paths: list[Path] = []
    orig_hash = ds_seal.compute_file_sha256

    def _spy_hash(p: Path) -> str:
        hashed_paths.append(p.resolve())
        return orig_hash(p)

    monkeypatch.setattr(ds_seal, "compute_file_sha256", _spy_hash)
    s_known = ds_seal.compute_dataset_seal(ds, known_sha256={vid_rel: real_vid_hex})
    monkeypatch.undo()

    assert vid_path.resolve() not in hashed_paths, "known_sha256 should avoid re-reading MP4"
    assert {e.path: e.digest for e in s_known["files"]}[vid_rel] == f"sha256:{real_vid_hex}"

    # Tampering seal to put size-only on a parquet MUST be rejected
    tampered = json.loads((ds / ds_seal.SEAL_FILENAME).read_text(encoding="utf-8"))
    for row in tampered["files"]:
        if row[0] == "data/chunk-000/file-000.parquet":
            row[2] = "size-only"
    (ds / ds_seal.SEAL_FILENAME).write_text(
        ds_seal.format_seal_json(
            F=tampered["F"],
            total_episodes=tampered["total_episodes"],
            total_frames=tampered["total_frames"],
            entries=tampered["files"],
        ),
        encoding="utf-8",
    )
    with pytest.raises(ds_seal.SealError, match="size-only"):
        ds_seal.verify_dataset_seal(ds)


@pytest.mark.parametrize(
    "bad_rel",
    [
        "meta/.info.json.swp",
        "videos/observation.images.top/chunk-000/file-000.mp4.part",
        "videos/observation.images.top/chunk-000/file-000.mp4.aria2",
        "data/chunk-000/file-000.parquet.incomplete",
        "videos/observation.images.top/chunk-000/.file-001.mp4.abc123",
        ".rsync-partial/temp.bin",
        ".rdp-dl-verified.json",
    ],
)
def test_rejects_transfer_garbage(tmp_path: Path, bad_rel: str) -> None:
    ds = _make_sample_dataset(tmp_path / "ds_garbage", use_real_parquet=True)
    bad_p = ds / bad_rel
    bad_p.parent.mkdir(parents=True, exist_ok=True)
    bad_p.write_bytes(b"junk")
    with pytest.raises(ds_seal.SealError, match="Forbidden residual/transfer artifact"):
        ds_seal.compute_dataset_seal(ds)


def test_rejects_symlinks_duplicates_and_path_traversal(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    # File symlink rejected
    ds1 = _make_sample_dataset(tmp_path / "ds_sym_file", use_real_parquet=True)
    (ds1 / "link.txt").symlink_to(outside)
    with pytest.raises(ds_seal.SealError, match="Symlink"):
        ds_seal.compute_dataset_seal(ds1)

    # Dir symlink rejected
    ds2 = _make_sample_dataset(tmp_path / "ds_sym_dir", use_real_parquet=True)
    outside_dir = tmp_path / "out_dir"
    outside_dir.mkdir()
    (ds2 / "extra_dir").symlink_to(outside_dir)
    with pytest.raises(ds_seal.SealError, match="Symlink"):
        ds_seal.compute_dataset_seal(ds2)

    # Duplicate path & path escape in seal JSON rejected by iter_seal_files
    bad_dup = tmp_path / "dup.dataset_seal.json"
    bad_dup.write_text(
        ds_seal.format_seal_json(
            F="0" * 64,
            total_episodes=1,
            total_frames=1,
            entries=[
                ("meta/info.json", 10, "sha256:" + "a" * 64),
                ("meta/info.json", 10, "sha256:" + "a" * 64),
            ],
        ),
        encoding="utf-8",
    )
    with pytest.raises(ds_seal.SealError, match="Duplicate path"):
        list(ds_seal.iter_seal_files(bad_dup))

    bad_esc = tmp_path / "esc.dataset_seal.json"
    bad_esc.write_text(
        ds_seal.format_seal_json(
            F="0" * 64,
            total_episodes=1,
            total_frames=1,
            entries=[("../escape.txt", 10, "sha256:" + "a" * 64)],
        ),
        encoding="utf-8",
    )
    with pytest.raises(ds_seal.SealError, match="traversal"):
        list(ds_seal.iter_seal_files(bad_esc))


def test_readonly_directory_dry_run_check_and_verify_cli(tmp_path: Path) -> None:
    ds = _make_sample_dataset(tmp_path / "ds_ro", use_real_parquet=True)
    sealed = ds_seal.write_dataset_seal(ds)

    all_dirs = [ds] + [p for p in ds.rglob("*") if p.is_dir()]
    try:
        for d in reversed(all_dirs):
            d.chmod(0o555)

        # CLI verify on read-only directory succeeds without writing
        r_ver = subprocess.run(
            [sys.executable, str(UTILS_DIR / "dataset_seal.py"), "verify", str(ds), "--json"],
            capture_output=True, text=True, check=True,
        )
        assert json.loads(r_ver.stdout)["F"] == sealed["F"]

        # CLI seal --check on read-only directory succeeds without writing
        r_chk = subprocess.run(
            [sys.executable, str(UTILS_DIR / "dataset_seal.py"), "seal", str(ds), "--check", "--json"],
            capture_output=True, text=True, check=True,
        )
        assert json.loads(r_chk.stdout)["ok"] is True

        # CLI seal --dry-run on read-only directory succeeds without writing
        r_dry = subprocess.run(
            [sys.executable, str(UTILS_DIR / "dataset_seal.py"), "seal", str(ds), "--dry-run", "--json"],
            capture_output=True, text=True, check=True,
        )
        dry_obj = json.loads(r_dry.stdout)
        assert dry_obj["F"] == sealed["F"]
        assert dry_obj["written"] is False

        # CLI read-header succeeds
        r_hdr = subprocess.run(
            [sys.executable, str(UTILS_DIR / "dataset_seal.py"), "read-header", str(ds)],
            capture_output=True, text=True, check=True,
        )
        assert json.loads(r_hdr.stdout)["F"] == sealed["F"]
    finally:
        for d in all_dirs:
            d.chmod(0o755)


def test_parquet_count_mismatch_rejected_with_pyarrow(tmp_path: Path) -> None:
    ds = _make_sample_dataset(tmp_path / "ds_bad_cnt", use_real_parquet=True)
    info = json.loads((ds / "meta/info.json").read_text(encoding="utf-8"))
    info["total_frames"] = 999
    (ds / "meta/info.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")

    res = subprocess.run(
        [str(LINGBOT_PY), str(UTILS_DIR / "dataset_seal.py"), "seal", str(ds), "--dry-run"],
        capture_output=True, text=True,
    )
    assert res.returncode != 0
    assert "Frame count mismatch" in res.stderr
