"""在临时导航层安装 12 项 LeRobot 校验测试替身（或经环境变量指向独立工具目录），不依赖真实数据盘。"""

import os
import shutil
import sys
from functools import cache
from importlib import import_module
from io import BytesIO
from pathlib import Path

_FAKE_MANIFEST = """schema_version = 1
id = "lerobot_validator"
name = "LeRobot 统一 12 项校验"
version = "1.1.0-test"
description = "测试用 12 项校验假工具"
category = "检验工具"
tool_dir = "."
executable = "bin/lerobot_validator"
formats = ["lerobot"]
requires_gpu = false
requires_input = true
allow_network = false
modifies_input = true
default_ingest_mode = "none"
timeout_s = 60

[run]
args = ["{input_path}", "--report", "{input_path}/report.json"]

[[params]]
key = "rate_tol"
label = "帧率与步长相对偏差容限"
kind = "float"
required = true
flag = "--rate-tol"
"""

_FAKE_VALIDATOR_SCRIPT = r"""import argparse
import json
import math
import os
import sys
import traceback
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import NamedTemporaryFile

import av
import pyarrow.parquet as pq

RESIDUE_SUFFIXES = (
    ".tmp",
    ".part",
    ".aria2",
    ".swp",
    ".rsync-partial",
    ".incomplete",
    ".partial",
)
TITLES = (
    "目录与核心结构",
    "权限、空文件与残留",
    "Parquet 与 MP4 完整性及视频帧数",
    "总集数与总帧数",
    "集编号与连续性",
    "帧编号、全局索引与分片",
    "任务引用与文本",
    "列类型、维度与空值",
    "数据划分区间",
    "集内时间戳递增",
    "时间步长与视频帧率",
    "observation/action 特征 names",
)


def _contains_null(value):
    if value is None:
        return True
    if isinstance(value, list):
        return any(_contains_null(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_null(item) for item in value.values())
    return False


def _parse_rate_tol(raw):
    value = float(raw)
    if not math.isfinite(value) or value < 0.0:
        raise ValueError(f"--rate-tol 须为有限非负浮点数，实际为 {raw!r}")
    return value


def _run(root: Path, rate_tol: float) -> dict:
    if not root.is_dir():
        raise FileNotFoundError(f"数据集目录不存在: {root}")
    errors: Counter[int] = Counter()
    samples: defaultdict[int, list[str]] = defaultdict(list)
    counts: Counter[str] = Counter()

    def issue(num: int, where: str, reason: str) -> None:
        errors[num] += 1
        if len(samples[num]) < 3:
            samples[num].append(f"{where} · {reason}")

    info = {}
    info_path = root / "meta/info.json"
    try:
        info = json.loads(info_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        issue(1, "meta/info.json", str(exc))

    fps = info.get("fps") if isinstance(info, dict) else None
    features = info.get("features") if isinstance(info, dict) else {}
    if not isinstance(features, dict):
        features = {}
    for feat_key, feat_val in features.items():
        if "observation" in feat_key or "action" in feat_key:
            if not isinstance(feat_val, dict) or "names" not in feat_val or _contains_null(feat_val["names"]):
                issue(12, f"meta/info.json features.{feat_key}", "缺少有效 names")

    declared_total = 0
    decoded_total = 0
    compared_streams = 0
    mismatches = []
    parquets = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        low = path.name.lower()
        if low.endswith(RESIDUE_SUFFIXES) or low == ".rdp-dl-verified.json":
            issue(2, str(rel), "存在传输或编辑残留")
        if not path.is_file():
            continue
        if path.suffix.lower() == ".parquet":
            counts["parquet"] += 1
            parquets.append((rel, path))
        elif path.suffix.lower() == ".mp4":
            counts["mp4"] += 1
            try:
                with av.open(str(path), format="mp4") as movie:
                    for stream in movie.streams.video:
                        compared_streams += 1
                        expected = stream.frames or 0
                        actual = sum(1 for _ in movie.decode(stream))
                        declared_total += expected
                        decoded_total += actual
                        if expected and actual != expected:
                            mismatches.append({"path": rel.as_posix(), "declared": expected, "decoded": actual})
                            issue(3, str(rel), f"声明 {expected} 帧，解码 {actual} 帧")
            except Exception as exc:
                issue(3, str(rel), f"MP4 解析失败: {exc}")

    ep_path = root / "meta/episodes.jsonl"
    if ep_path.is_file():
        for idx, line in enumerate(ep_path.read_text(encoding="utf-8-sig").splitlines()):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if type(row.get("episode_index")) is not int or type(row.get("length")) is not int:
                    issue(4, f"meta/episodes.jsonl 行 {idx}", "集数或长度字段非法")
                    issue(5, f"meta/episodes.jsonl 行 {idx}", "episode_index 非法")
            except Exception as exc:
                issue(4, f"meta/episodes.jsonl 行 {idx}", str(exc))

    for rel, path in parquets:
        try:
            table = pq.read_table(path)
            if rel.parts[0] == "data":
                counts["frames"] += table.num_rows
                if isinstance(fps, (int, float)) and fps > 0 and "timestamp" in table.column_names:
                    stamps = table["timestamp"].to_pylist()
                    ep_col = table["episode_index"].to_pylist() if "episode_index" in table.column_names else [0] * len(stamps)
                    for i in range(1, len(stamps)):
                        if ep_col[i] != ep_col[i - 1]:
                            continue
                        delta = stamps[i] - stamps[i - 1]
                        if delta <= 0:
                            issue(10, str(rel), "时间戳未递增")
                        elif not math.isclose(delta, 1.0 / float(fps), rel_tol=rate_tol, abs_tol=1e-6):
                            issue(11, str(rel), f"步长 {delta} 超出容限 rate_tol={rate_tol}")
        except Exception as exc:
            issue(3, str(rel), f"Parquet 解析失败: {exc}")

    checks = []
    for num, title in enumerate(TITLES, 1):
        status = "warn" if errors[num] else "pass"
        detail = "；".join(samples[num]) if errors[num] else "通过"
        evidence = {"count": errors[num], "examples": samples[num]}
        if num == 3 and counts["mp4"]:
            evidence["video_frames"] = {
                "compared_streams": compared_streams,
                "declared_frames": declared_total,
                "decoded_frames": decoded_total,
                "mismatched_streams": len(mismatches),
                "mismatches": mismatches,
            }
        checks.append(
            {
                "number": num,
                "code": f"lerobot_{num:02d}",
                "title": f"{num}. {title}",
                "status": status,
                "detail": detail,
                "evidence": evidence,
            }
        )

    overall = "warn" if errors else "pass"
    return {
        "schema_version": 1,
        "directory": str(root),
        "deep": True,
        "coverage": "full",
        "status": overall,
        "verdict": overall,
        "shallow": {
            "codebase_version": info.get("codebase_version") if isinstance(info, dict) else None,
            "fps": fps,
        },
        "l1_checks": checks,
        "l1_warn_count": sum(1 for item in checks if item["status"] == "warn"),
        "incomplete_count": 0,
        "counts": dict(counts),
    }


def main() -> int:
    parser = argparse.ArgumentParser(prog="lerobot_validator")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--rate-tol", required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    rate_tol = _parse_rate_tol(args.rate_tol)
    report = _run(args.directory.absolute(), rate_tol)
    payload = json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2 if args.report else None)
    if args.report:
        with NamedTemporaryFile("w", dir=args.report.parent, suffix=".tmp", encoding="utf-8", delete=False) as out:
            tmp_name = out.name
            out.write(payload + "\n")
        os.replace(tmp_name, args.report)
        return 0
    print(payload)
    return 0 if report["verdict"] == "pass" else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc(file=sys.stderr)
        sys.exit(2)
"""


def install_validator(nav_root: Path) -> Path:
    """在临时导航层安装假工具；若显式提供 RDP_TEST_VALIDATOR_DIR 则复制对应工具目录。"""
    target = nav_root / "工具" / "lerobot_validator"
    explicit = os.environ.get("RDP_TEST_VALIDATOR_DIR")
    if explicit:
        source = Path(explicit)
        shutil.copytree(
            source, target, ignore=shutil.ignore_patterns("tests", "__pycache__", ".venv", ".*")
        )
        # 让真实启动器使用当前项目已安装的 PyArrow 与 PyAV，联测不依赖工作站的 conda。
        (target / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        return nav_root

    bin_dir = target / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (target / "rdp-tool.toml").write_text(_FAKE_MANIFEST, encoding="utf-8")
    entry = bin_dir / "lerobot_validator"
    entry.write_text(f"#!{sys.executable}\n{_FAKE_VALIDATOR_SCRIPT}", encoding="utf-8")
    entry.chmod(0o755)
    return nav_root


@cache
def tiny_mp4() -> bytes:
    """真实 30 fps 的短视频；容器完整即可，时长与集长度独立。"""
    av = import_module("av")
    video = BytesIO()
    with av.open(video, "w", format="mp4") as container:
        stream = container.add_stream("libx264", rate=30)
        stream.width = stream.height = 16
        stream.pix_fmt = "yuv420p"
        for _ in range(4):
            frame = av.VideoFrame(16, 16, "yuv420p")
            for plane in frame.planes:
                plane.update(bytes(plane.buffer_size))
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return video.getvalue()
