"""只用于临时索引联测的伪托管工具：精确输出协议，绝不代替真实像素验收。"""

import argparse
import hashlib
import json
import os
import sys
import time
from importlib import import_module
from pathlib import Path

from rdp.tools.pika_managed._spec import COLOR_NAMES, DEPTH_NAMES, POSE_NAMES, STATE_DIMS


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _episode(raw: Path, number: int) -> dict[str, object]:
    hdf = raw / f"episode{number}/data.hdf5"
    if not hdf.exists():
        return dict(
            episode_number=number,
            frame_count=None,
            input_bytes=None,
            hdf5_sha256=None,
            snapshot_sha256=None,
            issue="没有可读的 data.hdf5",
        )
    digest = _hash(hdf)
    return dict(
        episode_number=number,
        frame_count=3,
        input_bytes=hdf.stat().st_size,
        hdf5_sha256=digest,
        snapshot_sha256=digest,
        issue=None,
    )


def _emit(stage: str, done: int, total: int) -> None:
    sys.stderr.write(json.dumps(dict(event="progress", stage=stage, done=done, total=total)) + "\n")
    sys.stderr.flush()


def _features() -> dict[str, object]:
    names = [f"localization.pose.{arm}.{axis}" for arm in POSE_NAMES for axis in STATE_DIMS]
    return {
        **{
            key: {"dtype": "float32", "shape": [20], "names": names}
            for key in ("observation.state", "action")
        },
        **{
            f"observation.images.{key}": {"dtype": "video", "shape": [480, 640, 3]}
            for key in COLOR_NAMES
        },
        **{
            f"observation.depths.{key}": {
                "dtype": "image",
                "shape": [480, 640, 1],
                "info": {"is_depth_map": True, "depth_unit": "mm"},
            }
            for key in DEPTH_NAMES
        },
    }


def _convert(args: argparse.Namespace, numbers: tuple[int, ...]) -> None:
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    meta = args.output / "meta"
    sub = meta / "episodes/chunk-000"
    sub.mkdir(parents=True)
    assert all(_episode(args.root, no)["issue"] is None for no in numbers)
    mapping = [
        dict(
            source_episode=f"episode{no}",
            episode_index=i,
            frames=3,
            hdf5_sha256=_episode(args.root, no)["hdf5_sha256"],
        )
        for i, no in enumerate(numbers)
    ]
    (meta / "info.json").write_text(
        json.dumps(
            dict(
                codebase_version="v3.0",
                fps=30,
                total_episodes=len(numbers),
                total_frames=3 * len(numbers),
                data_path="data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
                features=_features(),
            )
        )
    )
    (meta / "conversion_provenance.json").write_text(
        json.dumps(
            dict(
                source_directory=str(args.root),
                config_sha256=_hash(args.config),
                converter_sha256=_hash(Path(__file__).parent / "hdf5_to_lerobot_v30.py"),
                episode_mapping=mapping,
                gripper_field="encoderAngle",
                action_mode="same_step",
                timestamp_policy="frame_index / fps",
                convert_to_pose6d=True,
                use_row_pose6d=False,
                convert_to_world_frame=False,
            )
        )
    )
    pq.write_table(
        pa.table({"episode_index": list(range(len(numbers))), "length": [3] * len(numbers)}),
        sub / "file-000.parquet",
    )
    _emit("convert", len(numbers), len(numbers))
    # 协议警告不应阻止产物验收或将已完成计数倒退。
    _emit("convert", 0, len(numbers))


def _main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["preview", "convert"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--episodes")
    parser.add_argument("--result", type=Path)
    parser.add_argument("--format")
    parser.add_argument("--output", type=Path)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    numbers = (
        tuple(sorted(int(ep.name[7:]) for ep in args.root.glob("episode*")))
        if args.episodes is None
        else tuple(map(int, args.episodes.split(",")))
    )
    if args.mode == "convert":
        _convert(args, numbers)
        return
    if (args.root / "pause").exists():
        # 只用于验证真实受管进程取消，预览不生成可读取报告。
        (args.root / "scan-started").write_text(str(os.getpid()))
        time.sleep(60)
    result = (
        {"status": "conflict", "message": "预检期间快照变化"}
        if (args.root / "conflict").exists()
        else {"status": "ok", "episodes": [_episode(args.root, no) for no in numbers]}
    )
    _emit("preview" if args.episodes is None else "scan", len(numbers), len(numbers))
    args.result.write_text(json.dumps(result))


if __name__ == "__main__":
    _main()
