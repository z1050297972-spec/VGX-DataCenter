"""四层校验模块：结构 + 视频头（ffprobe）+ 内容/可选源 MCAP 无损像素比对 + LeRobot 实际加载。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import av
import numpy as np
import pyarrow.parquet as pq
from mcap.reader import make_reader
from mcap_protobuf.decoder import DecoderFactory

from . import convert, fsio, schema

REQUIRED_FILES: tuple[str, ...] = (
    "annotation.json",
    "bad_frame_ratio.json",
    "data/chunk-000/file-000.parquet",
    "meta/info.json",
    "meta/stats.json",
    "meta/tasks.parquet",
    "meta/episodes/chunk-000/file-000.parquet",
    "videos/observation.images.head_left/chunk-000/file-000.mp4",
    "videos/observation.images.head_right/chunk-000/file-000.mp4",
    "videos/observation.images.left_wrist/chunk-000/file-000.mp4",
    "videos/observation.images.right_wrist/chunk-000/file-000.mp4",
)


def _decode_raw_mcap_frames(mcap_path: Path, topic: str, indices: list[int]) -> dict[int, np.ndarray]:
    """仅解码指定帧号的源 MCAP 裸 H.264 帧，避免整段视频解码占内存。"""
    wanted = set(indices)
    max_idx = max(indices)
    ctx = av.CodecContext.create("h264", "r")
    decoded: dict[int, np.ndarray] = {}
    cur = 0
    with fsio.open_ro_seq(mcap_path, evict_on_close=True) as f:
        reader = make_reader(f, decoder_factories=[DecoderFactory()])
        for _, _, _, pm in reader.iter_decoded_messages(topics=[topic]):
            for frame in ctx.decode(av.Packet(pm.data)):
                if cur in wanted:
                    decoded[cur] = frame.to_ndarray(format="rgb24")
                cur += 1
            if cur > max_idx and len(decoded) == len(wanted):
                break
        if len(decoded) < len(wanted):
            for frame in ctx.decode(None):
                if cur in wanted:
                    decoded[cur] = frame.to_ndarray(format="rgb24")
                cur += 1
    if set(decoded.keys()) != wanted:
        raise RuntimeError(f"源 MCAP 裸 H.264 解码缺帧：{wanted - set(decoded.keys())}")
    return decoded


def _decode_mp4_frames(mp4_path: Path, indices: list[int]) -> dict[int, np.ndarray]:
    """仅解码 MP4 中指定帧号的 RGB 图像。"""
    wanted = set(indices)
    max_idx = max(indices)
    decoded: dict[int, np.ndarray] = {}
    with av.open(str(mp4_path)) as container:
        for idx, frame in enumerate(container.decode(video=0)):
            if idx in wanted:
                decoded[idx] = frame.to_ndarray(format="rgb24")
            if idx >= max_idx:
                break
    if set(decoded.keys()) != wanted:
        raise RuntimeError(f"MP4 解码缺帧：{wanted - set(decoded.keys())}")
    return decoded


def _check_lerobot_loadable(
    ep_dir: Path, python_bin: str, backends: list[str]
) -> dict[str, Any]:
    """在独立子进程中用真实 LeRobotDataset 加载并随机抽帧（首/次首/中/次尾/尾），避免主进程残留显存/内存。"""
    probe_code = """
import json, sys, torch
from pathlib import Path
from lerobot.datasets.lerobot_dataset import LeRobotDataset

root = Path(sys.argv[1])
backends = sys.argv[2].split(",")
out = {}
for backend in backends:
    ds = LeRobotDataset(repo_id=f"local/{root.name}", root=root, video_backend=backend)
    n = len(ds)
    idxs = sorted(set([0, min(1, n - 1), n // 2, max(0, n - 2), n - 1]))
    head_shape = None
    for idx in idxs:
        item = ds[idx]
        assert int(item["frame_index"]) == idx, f"frame_index mismatch at {idx}"
        assert int(item["episode_index"]) == 0
        for k, v in item.items():
            if isinstance(v, torch.Tensor):
                assert torch.isfinite(v).all(), f"non-finite {k} at {idx}"
        if head_shape is None:
            head_shape = list(item["observation.images.head_left"].shape)
    out[backend] = {"len": n, "fps": float(ds.fps), "head_left_shape": head_shape}
print(json.dumps(out))
"""
    out = subprocess.check_output(
        [python_bin, "-B", "-c", probe_code, str(ep_dir), ",".join(backends)],
        stderr=subprocess.PIPE,
    ).decode("utf-8")
    return json.loads(out.strip().splitlines()[-1])


def verify_episode(
    ep_dir: Path,
    *,
    raw_mcap: Path | None = None,
    check_load: bool = True,
    extra_lerobot_python: Path | None = None,
) -> dict[str, Any]:
    """对单个 LeRobot v3.0 episode 目录执行四层校验。"""
    ep_dir = ep_dir.resolve()

    # 第 1 层：结构文件齐全
    missing = [
        rel
        for rel in REQUIRED_FILES
        if not fsio.retry_nfs(lambda r=rel: (ep_dir / r).is_file(), refresh_path=ep_dir / rel)
    ]
    if missing:
        raise fsio.ToolError(f"缺少必要官方文件：{missing}（{ep_dir}）")

    info = json.loads((ep_dir / "meta/info.json").read_text(encoding="utf-8"))
    if info.get("codebase_version") != "v3.0":
        raise fsio.ToolError(f"codebase_version 不是 v3.0：{info.get('codebase_version')}")
    total_frames = int(info["total_frames"])
    fps = float(info["fps"])
    if total_frames <= 0 or fps <= 0:
        raise fsio.ToolError(f"非法的 total_frames={total_frames} 或 fps={fps}")

    # 第 2 层：4 路 MP4 ffprobe 帧数、精确帧率与无 B 帧校验
    expected_frac = convert.fps_to_fraction(fps)
    expected_rate = f"{expected_frac.numerator}/{expected_frac.denominator}"
    videos_summary: dict[str, str] = {}
    for cam_name, video_key, _, _ in schema.CAMERA_SPECS:
        vp = ep_dir / "videos" / video_key / "chunk-000" / "file-000.mp4"
        st = convert.probe_video_stream(vp)
        if int(st.get("nb_frames", -1)) != total_frames:
            raise fsio.ToolError(f"{cam_name} 帧数不符：{st.get('nb_frames')} != {total_frames}")
        if st.get("r_frame_rate") != expected_rate or st.get("avg_frame_rate") != expected_rate:
            raise fsio.ToolError(
                f"{cam_name} 帧率不符：r={st.get('r_frame_rate')} avg={st.get('avg_frame_rate')} != {expected_rate}"
            )
        if int(st.get("has_b_frames", 0)) != 0:
            raise fsio.ToolError(f"{cam_name} 含 B 帧：{st.get('has_b_frames')}")
        videos_summary[cam_name] = f"{st['width']}x{st['height']}@{expected_rate}({total_frames}f)"

    # 第 3 层：Parquet 内容、坏帧 JSON 与可选源 MCAP 无损像素核对
    data_t = pq.read_table(ep_dir / "data/chunk-000/file-000.parquet")
    if data_t.num_rows != total_frames:
        raise fsio.ToolError(f"data parquet 行数不符：{data_t.num_rows} != {total_frames}")
    for col in data_t.column_names:
        arr = np.asarray(data_t[col].to_pylist())
        if not np.all(np.isfinite(arr)):
            raise fsio.ToolError(f"data parquet 列 {col} 存在 NaN/Inf")
    del data_t

    ep_t = pq.read_table(ep_dir / "meta/episodes/chunk-000/file-000.parquet")
    bfr = json.loads((ep_dir / "bad_frame_ratio.json").read_text(encoding="utf-8"))
    if int(bfr["total_frames"]) != total_frames:
        raise fsio.ToolError("bad_frame_ratio.json total_frames 与 info.json 不符")
    if int(ep_t["quality/hand_bad_frame_count"][0].as_py()) != len(bfr["hand_bad_frame_details"]):
        raise fsio.ToolError("episodes parquet hand_bad_frame_count 与 bad_frame_ratio.json 不符")
    del ep_t

    json.loads((ep_dir / "annotation.json").read_text(encoding="utf-8"))
    json.loads((ep_dir / "meta/stats.json").read_text(encoding="utf-8"))
    pq.read_table(ep_dir / "meta/tasks.parquet")

    raw_pixel_diff: int | None = None
    if raw_mcap is not None:
        check_indices = sorted(set([0, total_frames // 2, total_frames - 1]))
        raw_frames = _decode_raw_mcap_frames(raw_mcap, "/sensor/camera/head_left/video", check_indices)
        gen_frames = _decode_mp4_frames(
            ep_dir / "videos/observation.images.head_left/chunk-000/file-000.mp4", check_indices
        )
        max_diff = 0
        for idx in check_indices:
            d = int(np.max(np.abs(gen_frames[idx].astype(np.int16) - raw_frames[idx].astype(np.int16))))
            max_diff = max(max_diff, d)
            if d != 0:
                raise fsio.ToolError(f"与源 MCAP 裸 H.264 帧 {idx} 像素不一致：max_diff={d}")
        raw_pixel_diff = max_diff
        del raw_frames, gen_frames

    # 第 4 层：真实 LeRobotDataset 加载抽帧
    lerobot_res: dict[str, Any] = {}
    if check_load:
        lerobot_res["current_env"] = _check_lerobot_loadable(ep_dir, sys.executable, ["pyav"])
        if extra_lerobot_python is not None and extra_lerobot_python.is_file():
            lerobot_res["extra_env"] = _check_lerobot_loadable(
                ep_dir, str(extra_lerobot_python), ["pyav", "torchcodec"]
            )

    fsio.trim_process_memory()
    return {
        "episode_dir": str(ep_dir),
        "frames": total_frames,
        "fps": fps,
        "hand_bad_frames": len(bfr["hand_bad_frame_details"]),
        "videos": videos_summary,
        "raw_pixel_diff": raw_pixel_diff,
        "lerobot": lerobot_res,
    }


def find_episode_dirs(root: Path) -> list[Path]:
    """在目录树下定位全部单集 LeRobot v3.0 目录（含 meta/info.json）。"""
    root = root.resolve()
    if (root / "meta" / "info.json").is_file():
        return [root]
    found: list[Path] = []
    for dirpath, dirnames, _ in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        cur = Path(dirpath)
        if (cur / "meta" / "info.json").is_file():
            found.append(cur)
            dirnames.clear()
    return found
