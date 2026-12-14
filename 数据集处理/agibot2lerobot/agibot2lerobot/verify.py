"""校验转换出的 LeRobot v2.1 或 v3.0 数据集。

- check_structure：只看产物自身——元数据、数据文件/分片、视频文件/分片及逐集统计是否互相对得上。
- check_content：抽几集几帧，与原生数据逐值比对（状态、动作、另存的原始纳秒时间戳、深度图、视频帧）。
- check_loadable：用对应版本的 LeRobot 实际加载并取样本。
"""

from __future__ import annotations

import io
import json
import os
import random
import subprocess
import time
from pathlib import Path

import numpy as np

from . import fsio, raw
from .layout import Layout

_TOLERANCE_S = 1e-4


def _is_file(path: Path) -> bool:
    return fsio.retry_nfs(lambda p=path: p.is_file(), refresh_path=path)


def _read_text(path: Path) -> str:
    """带 NFS 瞬时重试读取 UTF-8 文本。"""
    return fsio.read_bytes(path).decode("utf-8")


def _episodes_v30(root: Path) -> list[dict]:
    import pyarrow.parquet as pq

    files = fsio.retry_nfs(lambda: sorted((root / "meta/episodes").glob("*/*.parquet")))
    rows = []
    for file in files:
        table = fsio.retry_nfs(lambda f=file: pq.read_table(io.BytesIO(fsio.read_bytes(f))))
        rows.extend(table.select([c for c in table.column_names if not c.startswith("stats/")]).to_pylist())
    return sorted(rows, key=lambda row: row["episode_index"])


def _episodes_v21(root: Path) -> list[dict]:
    path = root / "meta/episodes.jsonl"
    if not _is_file(path):
        return []
    rows = [json.loads(line) for line in _read_text(path).splitlines() if line.strip()]
    return sorted(rows, key=lambda row: row["episode_index"])


def _episodes(root: Path, version: str = "v3.0") -> list[dict]:
    return _episodes_v21(root) if version == "v2.1" else _episodes_v30(root)


def _sample_indices_for_header_check(total: int, chunks_size: int) -> set[int]:
    """超大任务抽样深度校验集号：首集、尾集、每个 chunk 边界以及均匀抽样最多 20 集。"""
    if total <= 0:
        return set()
    picks = {0, total - 1}
    for boundary in range(chunks_size, total, chunks_size):
        picks.add(boundary - 1)
        picks.add(boundary)
    for idx in np.unique(np.round(np.linspace(0, total - 1, min(20, total))).astype(int)):
        picks.add(int(idx))
    return picks


def _check_structure_v21(root: Path, info: dict, video_header_check: str = "all") -> list[str]:
    import pyarrow.parquet as pq

    problems: list[str] = []
    for required in ("meta/tasks.jsonl", "meta/episodes.jsonl", "meta/episodes_stats.jsonl", "meta/stats.json"):
        if not _is_file(root / required):
            problems.append(f"缺少 {required}")
    episodes = _episodes_v21(root)
    if not episodes:
        return problems + ["meta/episodes.jsonl 里没有 episode"]

    fps = info["fps"]
    chunks_size = info.get("chunks_size", 1000)
    features = info["features"]
    video_keys = [k for k, f in features.items() if f["dtype"] == "video"]
    expected_columns = {k for k, f in features.items() if f["dtype"] != "video"}

    if len(episodes) != info["total_episodes"]:
        problems.append(f"info 写 {info['total_episodes']} 集，episodes.jsonl 有 {len(episodes)} 集")
    if [e["episode_index"] for e in episodes] != list(range(len(episodes))):
        problems.append("episode_index 不是从 0 开始的连续编号")

    ep_stats_path = root / "meta/episodes_stats.jsonl"
    ep_stats_by_idx: dict[int, dict] = {}
    if _is_file(ep_stats_path):
        rows = [json.loads(line) for line in _read_text(ep_stats_path).splitlines() if line.strip()]
        if len(rows) != len(episodes):
            problems.append(f"episodes_stats.jsonl 有 {len(rows)} 行，应为 {len(episodes)} 行")
        for row in rows:
            ep_stats_by_idx[int(row["episode_index"])] = row.get("stats", {})
        if len(rows) >= 2 and "observation.state" in features:
            m0 = rows[0].get("stats", {}).get("observation.state", {}).get("mean")
            m1 = rows[1].get("stats", {}).get("observation.state", {}).get("mean")
            if m0 is not None and m0 == m1:
                problems.append("episode 0 与 episode 1 的 observation.state 统计完全相同，疑似全局统计复制")

    expected_data_files: set[str] = set()
    valid_subtasks: set[int] | None = None
    if "subtask_index" in features:
        subtasks_path = root / "meta/subtasks.jsonl"
        if not _is_file(subtasks_path):
            problems.append("info.json 声明了 subtask_index，但缺少 meta/subtasks.jsonl")
        else:
            st_rows = [json.loads(line) for line in _read_text(subtasks_path).splitlines() if line.strip()]
            valid_subtasks = {int(r["subtask_index"]) for r in st_rows}

    deep_check_set = (
        None if video_header_check == "all"
        else _sample_indices_for_header_check(len(episodes), chunks_size)
    )

    position = 0
    for episode in episodes:
        ep_idx = int(episode["episode_index"])
        length = int(episode["length"])
        ep_chunk = ep_idx // chunks_size
        deep_check = deep_check_set is None or ep_idx in deep_check_set

        if ep_stats_by_idx:
            st = ep_stats_by_idx.get(ep_idx)
            if st is None:
                problems.append(f"episodes_stats.jsonl 缺少 episode {ep_idx}")
            else:
                missing_ft = [k for k in features if k not in st]
                if missing_ft:
                    problems.append(f"episode {ep_idx} 的 stats 缺少特征：{', '.join(missing_ft)}")

        rel_data = info["data_path"].format(episode_chunk=ep_chunk, episode_index=ep_idx)
        expected_data_files.add(rel_data)
        data_file = root / rel_data
        if not _is_file(data_file):
            problems.append(f"episode {ep_idx} 指向的 {rel_data} 不存在")
        elif deep_check:
            # 单集 parquet 仅几百 KB，经 fsio.read_bytes 整块读入内存再解析，避免 PyArrow 在 NFS 上多次 seek 触发瞬时 EACCES
            parquet = pq.ParquetFile(io.BytesIO(fsio.read_bytes(data_file)))
            if set(parquet.schema_arrow.names) != expected_columns:
                problems.append(f"{rel_data} 的列与 info.json 的非视频特征不一致")
            else:
                cols = ["episode_index", "index", "frame_index", "timestamp"]
                if valid_subtasks is not None:
                    cols.append("subtask_index")
                table = parquet.read(columns=cols)
                got_ep = table["episode_index"].to_numpy()
                got_idx = table["index"].to_numpy()
                got_frame = table["frame_index"].to_numpy()
                got_ts = table["timestamp"].to_numpy()
                want_ep = np.full(length, ep_idx)
                want_idx = np.arange(position, position + length)
                want_frame = np.arange(length)
                if len(got_idx) != length or not (
                    np.array_equal(got_ep, want_ep)
                    and np.array_equal(got_idx, want_idx)
                    and np.array_equal(got_frame, want_frame)
                ):
                    problems.append(f"{rel_data} 里的 episode_index / index / frame_index 与元数据不符")
                elif np.abs(got_ts - want_frame / fps).max() > _TOLERANCE_S:
                    problems.append(f"{rel_data} 里的 timestamp 不等于 frame_index / fps")
                if valid_subtasks is not None:
                    got_sub = table["subtask_index"].to_numpy()
                    bad_sub = [int(v) for v in np.unique(got_sub) if int(v) != -1 and int(v) not in valid_subtasks]
                    if bad_sub:
                        problems.append(f"{rel_data} 里的 subtask_index 包含未在 meta/subtasks.jsonl 定义的值：{bad_sub}")
        elif fsio.retry_nfs(lambda p=data_file: p.stat().st_size, refresh_path=data_file) == 0:
            problems.append(f"episode {ep_idx} 指向的 {rel_data} 为空文件")
        position += length

        for key in video_keys:
            rel_video = info["video_path"].format(episode_chunk=ep_chunk, video_key=key, episode_index=ep_idx)
            video_file = root / rel_video
            if not _is_file(video_file):
                problems.append(f"episode {ep_idx} 指向的 {rel_video} 不存在")
                continue
            if not deep_check:
                if fsio.retry_nfs(lambda p=video_file: p.stat().st_size, refresh_path=video_file) == 0:
                    problems.append(f"episode {ep_idx} 指向的 {rel_video} 为空文件")
                continue
            video = raw.video_info(video_file)
            shape = features[key]["shape"]
            if [video["height"], video["width"]] != shape[:2]:
                problems.append(f"{rel_video} 是 {video['height']}×{video['width']}，info.json 写的是 {shape[0]}×{shape[1]}")
            if video["frames"] != length:
                problems.append(f"{rel_video} 有 {video['frames']} 帧，应为 {length} 帧")

    on_disk = fsio.retry_nfs(lambda: {str(p.relative_to(root)) for p in (root / "data").glob("*/*.parquet")})
    for extra in sorted(on_disk - expected_data_files):
        problems.append(f"{extra} 没有任何 episode 指向它")
    if position != info["total_frames"]:
        problems.append(f"info 写 {info['total_frames']} 帧，各集长度合计 {position} 帧")

    ts_sidecar = root / "meta/agibot_timestamps.parquet"
    if _is_file(ts_sidecar):
        ts_rows = fsio.retry_nfs(lambda p=ts_sidecar: pq.ParquetFile(p).metadata.num_rows, refresh_path=ts_sidecar)
        if ts_rows != info["total_frames"]:
            problems.append(f"meta/agibot_timestamps.parquet 有 {ts_rows} 行，应为 {info['total_frames']} 行")
    try:
        stats = json.loads(_read_text(root / "meta/stats.json"))
        missing = [k for k in features if k not in stats]
        if missing:
            problems.append(f"stats.json 缺少特征：{', '.join(missing)}")
    except FileNotFoundError:
        problems.append("缺少 meta/stats.json")
    except json.JSONDecodeError as error:
        problems.append(f"meta/stats.json 解析失败：{error}")
    return problems


def check_structure(root: str | Path, video_header_check: str = "all") -> list[str]:
    import pyarrow.parquet as pq

    root = Path(root)
    problems: list[str] = []
    try:
        info = json.loads(_read_text(root / "meta/info.json"))
    except FileNotFoundError:
        return ["缺少 meta/info.json"]
    version = info.get("codebase_version")
    if version == "v2.1":
        return _check_structure_v21(root, info, video_header_check=video_header_check)
    if version != "v3.0":
        problems.append(f"codebase_version 是 {version!r}，应为 'v2.1' 或 'v3.0'")
        return problems
    for required in ("meta/stats.json", "meta/tasks.parquet"):
        if not (root / required).is_file():
            problems.append(f"缺少 {required}")
    episodes = _episodes_v30(root)
    if not episodes:
        return problems + ["meta/episodes 里没有 episode"]
    fps = info["fps"]
    features = info["features"]
    video_keys = [k for k, f in features.items() if f["dtype"] == "video"]

    if len(episodes) != info["total_episodes"]:
        problems.append(f"info 写 {info['total_episodes']} 集，episodes 元数据有 {len(episodes)} 集")
    if [e["episode_index"] for e in episodes] != list(range(len(episodes))):
        problems.append("episode_index 不是从 0 开始的连续编号")
    position = 0
    for episode in episodes:
        if episode["dataset_from_index"] != position or \
                episode["dataset_to_index"] - episode["dataset_from_index"] != episode["length"]:
            problems.append(f"episode {episode['episode_index']} 的全局帧号范围不连续或与长度不符")
        position = episode["dataset_to_index"]
    if position != info["total_frames"]:
        problems.append(f"info 写 {info['total_frames']} 帧，各集长度合计 {position} 帧")

    # 数据分片：每一集的数据必须正好在元数据指向的文件里
    by_file: dict[str, list[dict]] = {}
    for episode in episodes:
        path = info["data_path"].format(chunk_index=episode["data/chunk_index"], file_index=episode["data/file_index"])
        by_file.setdefault(path, []).append(episode)
    on_disk = {str(p.relative_to(root)) for p in (root / "data").glob("*/*.parquet")}
    for extra in sorted(on_disk - by_file.keys()):
        problems.append(f"{extra} 没有任何 episode 指向它")
    expected_columns = {k for k, f in features.items() if f["dtype"] != "video"}
    for path, members in sorted(by_file.items()):
        if path not in on_disk:
            problems.append(f"episode {members[0]['episode_index']} 指向的 {path} 不存在")
            continue
        parquet = pq.ParquetFile(root / path)
        if set(parquet.schema_arrow.names) != expected_columns:
            problems.append(f"{path} 的列与 info.json 的特征不一致")
            continue
        table = parquet.read(columns=["episode_index", "index", "frame_index", "timestamp"])
        episode_index = table["episode_index"].to_numpy()
        index = table["index"].to_numpy()
        frame_index = table["frame_index"].to_numpy()
        timestamp = table["timestamp"].to_numpy()
        want_episode = np.concatenate([np.full(m["length"], m["episode_index"]) for m in members])
        want_index = np.concatenate([np.arange(m["dataset_from_index"], m["dataset_to_index"]) for m in members])
        want_frame = np.concatenate([np.arange(m["length"]) for m in members])
        if len(index) != len(want_index) or not (np.array_equal(episode_index, want_episode)
                                                 and np.array_equal(index, want_index)
                                                 and np.array_equal(frame_index, want_frame)):
            problems.append(f"{path} 里的 episode_index / index / frame_index 与元数据不符")
        elif np.abs(timestamp - want_frame / fps).max() > _TOLERANCE_S:
            problems.append(f"{path} 里的 timestamp 不等于 frame_index / fps")

    # 视频分片：文件存在，各集时间段首尾相接，时长与帧数相符
    for key in video_keys:
        by_video: dict[str, list[dict]] = {}
        for episode in episodes:
            path = info["video_path"].format(video_key=key, chunk_index=episode[f"videos/{key}/chunk_index"],
                                             file_index=episode[f"videos/{key}/file_index"])
            by_video.setdefault(path, []).append(episode)
        for path, members in sorted(by_video.items()):
            if not (root / path).is_file():
                problems.append(f"episode {members[0]['episode_index']} 指向的 {path} 不存在")
                continue
            video = raw.video_info(root / path)
            shape = features[key]["shape"]
            if [video["height"], video["width"]] != shape[:2]:
                problems.append(f"{path} 是 {video['height']}×{video['width']}，info.json 写的是 {shape[0]}×{shape[1]}")
            clock = 0.0
            for member in members:
                start, stop = member[f"videos/{key}/from_timestamp"], member[f"videos/{key}/to_timestamp"]
                if abs(start - clock) > _TOLERANCE_S or abs((stop - start) * fps - member["length"]) > 0.5:
                    problems.append(f"episode {member['episode_index']} 在 {path} 里的时间段与长度不符")
                    break
                clock = stop
            if video["frames"] != sum(m["length"] for m in members):
                problems.append(f"{path} 有 {video['frames']} 帧，对应各集合计 {sum(m['length'] for m in members)} 帧")

    try:
        stats = json.loads((root / "meta/stats.json").read_text(encoding="utf-8"))
        missing = [k for k in features if k not in stats]
        if missing:
            problems.append(f"stats.json 缺少特征：{', '.join(missing)}")
    except FileNotFoundError:
        problems.append("缺少 meta/stats.json")
    except json.JSONDecodeError as error:
        problems.append(f"meta/stats.json 解析失败：{error}")
    return problems


def _v3_frame(path: Path, time_s: float, fps: int) -> np.ndarray:
    """从拼接后的视频里取 time_s 时刻那一帧。"""
    import av

    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        container.seek(int(max(time_s - 1.0, 0) / stream.time_base), stream=stream, backward=True)
        for frame in container.decode(stream):
            if frame.time is not None and frame.time >= time_s - 0.5 / fps:
                return frame.to_ndarray(format="rgb24")
    raise ValueError(f"{path} 里取不到 {time_s:.3f}s 的帧")


def check_content(root: str | Path, layout: Layout, episodes_to_check: int = 3, seed: int = 0) -> tuple[list[str], int]:
    """返回 (问题列表, 比对过的项数)。"""
    import io

    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    from PIL import Image

    root = Path(root)
    info = json.loads((root / "meta/info.json").read_text(encoding="utf-8"))
    version = info.get("codebase_version", "v3.0")
    chunks_size = info.get("chunks_size", 1000)
    mapping_path = root / "meta/agibot_episodes.jsonl"
    if not mapping_path.is_file():
        return ["缺少 meta/agibot_episodes.jsonl，无法与原生数据对照"], 0
    mapping = [json.loads(line) for line in mapping_path.read_text(encoding="utf-8").splitlines() if line]
    robot = _robot_of(root)
    episodes = _episodes(root, version)
    fps = info["fps"]
    features = info["features"]
    ts_sidecar = root / "meta/agibot_timestamps.parquet"
    ts_table = pq.read_table(ts_sidecar) if ts_sidecar.is_file() else None
    picks = sorted({0, len(episodes) - 1,
                    *random.Random(seed).sample(range(len(episodes)), min(episodes_to_check, len(episodes)))})
    problems: list[str] = []
    checked = 0
    for position in picks:
        episode, source = episodes[position], mapping[position]
        task_id, episode_id = str(source["agibot_task_id"]), str(source["agibot_episode_id"])
        label = f"episode {position}（原 {episode_id}）"
        if source["episode_index"] != position or source["length"] != episode["length"]:
            problems.append(f"{label}：对照文件与元数据不一致")
            continue
        ref = layout.proprio_ref(task_id, episode_id)
        if ref is None:
            problems.append(f"{label}：找不到原始 proprio_stats.h5，无法比对")
            continue
        vectors = raw.load_vectors(ref, robot)
        if version == "v2.1":
            data_path = root / info["data_path"].format(episode_chunk=position // chunks_size, episode_index=position)
            table = pq.read_table(data_path)
        else:
            data_path = root / info["data_path"].format(chunk_index=episode["data/chunk_index"],
                                                        file_index=episode["data/file_index"])
            table = pq.read_table(data_path, filters=pc.field("episode_index") == position)
        length = episode["length"]
        is_trimmed = bool(source.get("trimmed", False))
        ep_ts_tbl = ts_table.filter(pc.field("episode_index") == position) if ts_table is not None else None
        if ep_ts_tbl is not None and "source_frame_index" in ep_ts_tbl.schema.names:
            src_indices = ep_ts_tbl["source_frame_index"].to_numpy().astype(np.int64)
        else:
            src_indices = np.arange(length, dtype=np.int64)
        for name, values in vectors.items():
            expected_vals = values[src_indices]
            if not np.array_equal(np.array(table[name].to_pylist(), dtype=np.float32), expected_vals):
                problems.append(f"{label}：{name} 与 h5 不一致")
            checked += 1
        if ep_ts_tbl is not None:
            ep_ts = ep_ts_tbl["timestamp_ns"].to_numpy()
            want_ts = raw.load_raw_timestamps_ns(ref)[src_indices]
            if not np.array_equal(ep_ts, want_ts):
                problems.append(f"{label}：另存的原始纳秒时间戳与 h5 不一致")
            checked += 1
        sample_frames = sorted({0, length // 2, length - 1})
        raw_sample_frames = [int(src_indices[f]) for f in sample_frames]
        for frame, raw_frame in zip(sample_frames, raw_sample_frames, strict=True):
            if robot.depth is not None and robot.depth.name in features:
                cell = table[robot.depth.name][frame].as_py()
                got = np.array(Image.open(io.BytesIO(cell["bytes"])))
                want = raw.read_depth_m(layout.observation_dir(task_id, episode_id) / robot.depth.dir
                                        / robot.depth.filename(raw_frame), robot.depth.unit_m)
                if got.dtype != np.float32 or not np.array_equal(got, want):
                    problems.append(f"{label} 第 {frame} 帧：深度图与原 PNG 不一致")
                checked += 1
        for camera in robot.videos:
            key = camera.name
            if key not in features:
                continue
            want_frames = raw.decode_frames(layout.observation_dir(task_id, episode_id) / camera.file, raw_sample_frames)
            if version == "v2.1":
                video = root / info["video_path"].format(episode_chunk=position // chunks_size, video_key=key,
                                                         episode_index=position)
                got_frames = raw.decode_frames(video, sample_frames)
                for frame, got, want in zip(sample_frames, got_frames, want_frames, strict=True):
                    if got.shape != want.shape:
                        problems.append(f"{label} 第 {frame} 帧：{key} 尺寸与原视频不一致")
                    elif is_trimmed:
                        mad = float(np.mean(np.abs(got.astype(np.float32) - want.astype(np.float32))))
                        if mad >= 8.0:
                            problems.append(f"{label} 第 {frame} 帧：{key} 裁剪重编码后偏差过大（MAE={mad:.2f}）")
                    elif not np.array_equal(got, want):
                        problems.append(f"{label} 第 {frame} 帧：{key} 与原视频不一致")
                    checked += 1
            else:
                video = root / info["video_path"].format(video_key=key, chunk_index=episode[f"videos/{key}/chunk_index"],
                                                         file_index=episode[f"videos/{key}/file_index"])
                for frame, want in zip(sample_frames, want_frames, strict=True):
                    got = _v3_frame(video, episode[f"videos/{key}/from_timestamp"] + frame / fps, fps)
                    if got.shape != want.shape:
                        problems.append(f"{label} 第 {frame} 帧：{key} 尺寸与原视频不一致")
                    elif is_trimmed:
                        mad = float(np.mean(np.abs(got.astype(np.float32) - want.astype(np.float32))))
                        if mad >= 8.0:
                            problems.append(f"{label} 第 {frame} 帧：{key} 裁剪重编码后偏差过大（MAE={mad:.2f}）")
                    elif not np.array_equal(got, want):
                        problems.append(f"{label} 第 {frame} 帧：{key} 与原视频不一致")
                    checked += 1
    return problems, checked


def _robot_of(root: Path):
    """产物转换时用的机器人配置（记在 meta/agibot_conversion.json）；旧产物没有记录时用工具自带的默认配置。"""
    from . import robot as robot_config

    record_path = root / "meta/agibot_conversion.json"
    record = json.loads(record_path.read_text(encoding="utf-8")) if record_path.is_file() else {}
    saved = record.get("robot_config")
    if saved and saved.get("text"):
        return robot_config.parse(saved["text"], saved.get("path") or str(record_path))
    return robot_config.load()


def _check_loadable_v21(root: Path, info: dict) -> tuple[list[str], str]:
    """用支持 LeRobot v2.x 的虚拟环境加载首尾两集并各取首尾帧。"""
    v2_py = Path("/mnt/dataset2/agibot_world_alpha/.venv_lerobot_v2/bin/python")
    if not v2_py.is_file():
        return [], "v2-env-absent(skipped)"
    code = """
import importlib.metadata, json, os, sys
from pathlib import Path
from lerobot.common.datasets.lerobot_dataset import LeRobotDataset, LeRobotDatasetMetadata

root = Path(sys.argv[1])
_FADV_DONTNEED = getattr(os, "POSIX_FADV_DONTNEED", None)

def _warm_dir(d: Path) -> None:
    # 驱逐目录页缓存并交替 scandir+stat，避免大目录（>~340 项）在 Linux NFSv3 下退化为普通 READDIR 导致 0o000 EACCES
    if _FADV_DONTNEED is not None and hasattr(os, "posix_fadvise"):
        try:
            fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
            try:
                os.posix_fadvise(fd, 0, 0, _FADV_DONTNEED)
            finally:
                os.close(fd)
        except OSError:
            pass
    try:
        with os.scandir(d) as entries:
            for entry in entries:
                try:
                    entry.stat(follow_symlinks=False)
                except OSError:
                    pass
    except OSError:
        pass

# 预热 NFSv3 目录 READDIRPLUS 缓存，防止绿联 NAS NFSv3 冷 LOOKUP 返回 0o000 导致 LeRobot 子进程报 EACCES
for meta_d in (root, root / "meta"):
    _warm_dir(meta_d)
info = json.loads((root / "meta/info.json").read_text(encoding="utf-8"))
version = importlib.metadata.version("lerobot")
LeRobotDatasetMetadata.pull_from_repo = lambda self, *a, **kw: None
LeRobotDataset.pull_from_repo = lambda self, *a, **kw: None

problems = []
try:
    picks = sorted({0, info["total_episodes"] - 1})
    chunks_size = info.get("chunks_size", 1000)
    video_keys = [k for k, f in info["features"].items() if f["dtype"] == "video"]
    warm_dirs = set()
    for ep_idx in picks:
        ep_chunk = ep_idx // chunks_size
        warm_dirs.add((root / info["data_path"].format(episode_chunk=ep_chunk, episode_index=ep_idx)).parent)
        for vk in video_keys:
            warm_dirs.add((root / info["video_path"].format(episode_chunk=ep_chunk, video_key=vk, episode_index=ep_idx)).parent)
    for d in warm_dirs:
        _warm_dir(d)
    repo_name = root.name.strip(".") or "dataset"
    dataset = LeRobotDataset(f"local/{repo_name}", root=root, episodes=picks, local_files_only=True)
    episodes = [json.loads(line) for line in (root / "meta/episodes.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    expected = sum(e["length"] for e in episodes if e["episode_index"] in picks)
    if len(dataset) != expected:
        problems.append(f"LeRobot 加载出 {len(dataset)} 帧，应为 {expected} 帧")
    for position in sorted({0, len(dataset) - 1}):
        item = dataset[position]
        for key, feature in info["features"].items():
            if key not in item:
                problems.append(f"加载出的样本缺少 {key}")
            elif feature["dtype"] in ("video", "image"):
                height, width, channels = feature["shape"]
                if tuple(item[key].shape) != (channels, height, width):
                    problems.append(f"{key} 加载出的形状是 {tuple(item[key].shape)}，info.json 写的是 {feature['shape']}")
            elif feature["shape"] != [1] and list(item[key].shape) != feature["shape"]:
                problems.append(f"{key} 加载出的形状是 {tuple(item[key].shape)}")
except Exception as error:
    problems.append(f"LeRobot {version} (v2) 加载失败：{type(error).__name__}: {error}")
print(json.dumps({"problems": problems, "version": f"{version} (v2)"}))
"""
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # 子进程在 NAS 上读文件时也可能撞到绿联 NAS 瞬时 EACCES/ESTALE，跨过 acregmin(3s) 重试最多 3 次
    last_problems: list[str] = []
    last_version = "v2"
    for attempt in range(3):
        proc = subprocess.run([str(v2_py), "-c", code, str(root)], capture_output=True, text=True, check=False, env=env)
        if proc.returncode != 0:
            err = proc.stderr.strip()[-500:]
            last_problems, last_version = [f"LeRobot v2 加载子进程失败：{err}"], "v2"
            transient = any(tok in err for tok in ("Permission denied", "Errno 13", "Errno 116", "Stale file handle"))
        else:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            last_problems, last_version = payload["problems"], payload["version"]
            if not last_problems:
                return last_problems, last_version
            joined = " ".join(last_problems)
            transient = any(tok in joined for tok in ("Permission denied", "Errno 13", "Errno 116", "Stale file handle"))
        if not transient or attempt >= 2:
            return last_problems, last_version
        time.sleep(4.0)
    return last_problems, last_version


def check_loadable(root: str | Path) -> tuple[list[str], str]:
    """用对应版本的 LeRobot 加载首尾两集并各取首尾帧。返回 (问题列表, LeRobot 版本)。"""
    import importlib.metadata

    root = Path(root)
    info = json.loads(_read_text(root / "meta/info.json"))
    if info.get("codebase_version") == "v2.1":
        return _check_loadable_v21(root, info)
    try:
        from lerobot.datasets.lerobot_dataset import LeRobotDataset
    except ImportError as error:
        return [f"当前环境没有 LeRobot：{error}"], "?"
    version = importlib.metadata.version("lerobot")
    problems = []
    try:
        picks = sorted({0, info["total_episodes"] - 1})
        repo_name = root.name.strip(".") or "dataset"
        dataset = LeRobotDataset(f"local/{repo_name}", root=root, episodes=picks)
        expected = sum(e["length"] for e in _episodes_v30(root) if e["episode_index"] in picks)
        if len(dataset) != expected:
            problems.append(f"LeRobot 加载出 {len(dataset)} 帧，应为 {expected} 帧")
        for position in sorted({0, len(dataset) - 1}):
            item = dataset[position]
            for key, feature in info["features"].items():
                if key not in item:
                    problems.append(f"加载出的样本缺少 {key}")
                elif feature["dtype"] in ("video", "image"):
                    height, width, channels = feature["shape"]
                    if tuple(item[key].shape) != (channels, height, width):
                        problems.append(f"{key} 加载出的形状是 {tuple(item[key].shape)}，info.json 写的是 {feature['shape']}")
                elif feature["shape"] != [1] and list(item[key].shape) != feature["shape"]:
                    problems.append(f"{key} 加载出的形状是 {tuple(item[key].shape)}")
            if not isinstance(item.get("task"), str) or not item["task"]:
                problems.append("加载出的样本没有任务文本")
    except Exception as error:  # noqa: BLE001  加载失败本身就是要报告的结果
        problems.append(f"LeRobot {version} 加载失败：{type(error).__name__}: {error}")
    return problems, version


def run(root: str | Path, layout: Layout | None, reporter, episodes_to_check: int = 3, load: bool = True) -> dict:
    root = Path(root)
    report = {"dataset": str(root), "structure": check_structure(root)}
    reporter.log(f"结构检查：{'通过' if not report['structure'] else f'{len(report['structure'])} 个问题'}")
    if layout is not None and not report["structure"]:
        report["content"], report["content_checks"] = check_content(root, layout, episodes_to_check)
        reporter.log(f"与原生数据比对 {report['content_checks']} 项："
                     f"{'全部一致' if not report['content'] else f'{len(report['content'])} 个问题'}")
    if load and not report["structure"]:
        report["load"], report["lerobot_version"] = check_loadable(root)
        reporter.log(f"LeRobot {report['lerobot_version']} 加载：{'通过' if not report['load'] else '失败'}")
    report["ok"] = not (report["structure"] or report.get("content") or report.get("load"))
    for problem in report["structure"] + report.get("content", []) + report.get("load", []):
        reporter.log(f"  问题：{problem}")
    return report
