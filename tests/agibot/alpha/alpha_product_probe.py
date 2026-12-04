"""在工具环境内对临时产物作独立取样或定点变异；不接触工具仓库及真实源。"""

import io
import json
import sys
from importlib import import_module
from pathlib import Path
from typing import Any


def _mutate(path: Path, field: str, mode: str) -> None:
    pq, pa = import_module("pyarrow.parquet"), import_module("pyarrow")
    table = pq.read_table(path)
    values = table[field].to_pylist()
    if mode == "swap_frames":
        values[50], values[51] = values[51], values[50]
    elif mode == "depth_precision":
        with io.BytesIO() as buffer:
            import_module("PIL.Image").new("L", (4, 4), 1).save(buffer, format="PNG")
            values[50] = {**values[50], "bytes": buffer.getvalue()}
    elif mode == "replace_frame":
        values[50] = values[51]
    else:
        values[50] += 1
    index = table.schema.get_field_index(field)
    changed = table.set_column(
        index, table.schema.field(index), pa.array(values, type=table[field].type)
    )
    pq.write_table(changed, path)


def _mutate_video(video: Path, mode: str) -> None:
    """在沙箱内构造帧数截断、分辨率或帧率不符的真实 MP4，验证 PyAV 流核验拦截。"""
    av, np = import_module("av"), import_module("numpy")
    fps = 15 if mode == "video_wrong_fps" else 30
    size = 16 if mode == "video_wrong_resolution" else 32
    frames = 74 if mode == "video_short_frames" else 75
    with av.open(str(video), "w") as out:
        stream = out.add_stream("libx264", rate=fps)
        stream.width = stream.height = size
        stream.pix_fmt = "yuv420p"
        pixels = np.zeros((size, size, 3), dtype="uint8")
        for _ in range(frames):
            out.mux(stream.encode(av.VideoFrame.from_ndarray(pixels, format="rgb24")))
        out.mux(stream.encode())


def _probe(base: Path, mode: str) -> dict[str, Any]:
    if mode.startswith("video_"):
        _mutate_video(
            base / "videos/chunk-000/observation.images.top_head/episode_000000.mp4", mode
        )
        return {}
    pq = import_module("pyarrow.parquet")
    data = base / "data/chunk-000/episode_000000.parquet"
    sidecar = base / "meta/agibot_timestamps.parquet"
    if mode == "inspect":
        table = pq.read_table(data, columns=["observation.state", "subtask_index", "timestamp"])
        return {
            "ns": pq.read_table(sidecar)["timestamp_ns"].to_pylist()[:75],
            "clock": table["timestamp"].to_pylist(),
            "subtasks": table["subtask_index"].to_pylist(),
            "state": table["observation.state"].to_pylist(),
        }
    if mode == "swap_episodes":
        path = base / "meta/agibot_episodes.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[0]["agibot_episode_id"], rows[1]["agibot_episode_id"] = (
            rows[1]["agibot_episode_id"],
            rows[0]["agibot_episode_id"],
        )
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    elif mode in ("depth_swap", "depth_precision"):
        _mutate(
            data,
            "observation.images.cam_top_depth",
            "swap_frames" if mode == "depth_swap" else mode,
        )
    elif mode == "residual_column":
        table = pq.read_table(data)
        pq.write_table(
            table.append_column("observation.images.cam_top_depth", table["frame_index"]), data
        )
    elif mode == "timestamp_ns":
        _mutate(sidecar, mode, mode)
    else:
        _mutate(data, "observation.state", mode)
    return {}


if __name__ == "__main__":
    sys.stdout.write(json.dumps(_probe(Path(sys.argv[1]), sys.argv[2])))
