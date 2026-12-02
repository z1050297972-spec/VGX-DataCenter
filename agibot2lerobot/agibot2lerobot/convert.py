"""AgiBot World 原生格式 → LeRobot v2.1（默认）或 v3.0（一步直写，无中间格式产物）。

三个阶段：
1. 规划：给每一集做体检，剔除缺相机或帧数不符的集，定下哪些集能转、各自的序号和全局帧号。
2. 暂存：逐集并行处理（一次只在内存里放一小批帧），每集产出一个 parquet、一份真实统计和原始纳秒时间戳。
   每集做完有标记，中断后重跑只补没做完的。
3. 组装：
   - v2.1（默认）：按集放置 data/chunk-XXX/episode_XXXXXX.parquet 与 videos/chunk-XXX/<camera>/episode_XXXXXX.mp4，
     写出 meta/{info.json,tasks.jsonl,episodes.jsonl,episodes_stats.jsonl,stats.json} 及原始时间戳对照表；
   - v3.0：把暂存的 parquet 归并成数据分片，视频按相机无损拼接成视频分片，写 parquet 元数据。
   自检通过后才把目录改成正式名字。
"""

from __future__ import annotations

import collections
import errno
import hashlib
import io
import json
import math
import os
import shutil
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from multiprocessing import get_context
from pathlib import Path

import numpy as np

from . import __version__, fsio, raw, robot as robot_config, trim
from .layout import Layout
from .robot import RobotConfig
from .report import Reporter, ToolError
from .trim import TrimConfig

DATA_PATH = "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
VIDEO_PATH = "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"
EPISODES_PATH = "meta/episodes/chunk-000/file-000.parquet"
V21_DATA_PATH = "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet"
V21_VIDEO_PATH = "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4"
SPACE_MARGIN = 2 * 1024**3
_DEPTH_BYTES_PER_FRAME = 220 * 1024  # 压缩后的 float32 深度图，实测约 190 KB/帧
_BATCH = 32


@dataclass(frozen=True)
class Options:
    output_format: str = "v2.1"
    skip_depth: bool = True
    naming_mode: str = "conflict-id"
    with_subtask_index: bool = True
    trim: TrimConfig = field(default_factory=TrimConfig)
    stats_frames: int = 100
    data_file_mb: int = 100
    video_file_mb: int = 500
    chunks_size: int = 1000
    workers: int = 8
    max_episodes: int | None = None
    # 调用方（如数据中心）指定只转这些集；给了就严格：其中任何一集不能转都整体失败，不悄悄跳过
    episodes: tuple[str, ...] | None = None
    robot: RobotConfig = field(default_factory=robot_config.load)

    def fingerprint(self) -> str:
        """影响暂存内容的选项；变了就要重做暂存。"""
        trim_fp = hashlib.sha256(json.dumps(self.trim.to_dict(), sort_keys=True).encode()).hexdigest()[:12]
        return (
            f"v{__version__}|depth={not self.skip_depth}|stats={self.stats_frames}"
            f"|subtask={self.with_subtask_index}|trim={trim_fp}|robot={self.robot.sha256[:16]}"
        )

    def summary(self) -> dict:
        """写进 agibot_conversion.json 的参数（配置全文另记）。"""
        data = asdict(self)
        data.pop("robot")
        data["trim"] = self.trim.to_dict()
        data["robot_config"] = self.robot.path
        return data


def options_from_config(robot: RobotConfig, **overrides) -> Options:
    """用配置的 [output] 段生成 Options；overrides 里不是 None 的值优先（命令行参数）。"""
    output = robot.output
    trim_keys = {
        "trim_scope": output.get("trim_scope", "head-tail"),
        "long_static_s": float(output.get("long_static_s", 3.0)),
        "static_threshold": float(output.get("static_threshold", 0.001)),
        "window_s": float(output.get("window_s", 1.0)),
        "window_range_threshold": float(output.get("window_range_threshold", 0.003)),
        "segment_span_threshold": float(output.get("segment_span_threshold", 0.005)),
        "visual_sample_step": int(output.get("visual_sample_step", 3)),
        "visual_global_threshold": float(output.get("visual_global_threshold", 2.0)),
        "visual_patch_threshold": float(output.get("visual_patch_threshold", 6.0)),
        "visual_confirm_steps": int(output.get("visual_confirm_steps", 2)),
        "buffer_frames": int(output.get("buffer_frames", 15)),
        "min_delete_s": float(output.get("min_delete_s", 3.0)),
        "min_episode_frames": int(output.get("min_episode_frames", 30)),
    }
    for key in list(trim_keys):
        if key in overrides and overrides[key] is not None:
            trim_keys[key] = overrides.pop(key)
        else:
            overrides.pop(key, None)
    if trim_keys["trim_scope"] not in ("none", "head-tail", "all"):
        raise ToolError(f"不支持的裁剪范围：{trim_keys['trim_scope']}（只支持 none、head-tail 或 all）")
    trim_cfg = TrimConfig(**trim_keys)

    values = {
        "output_format": output.get("format", "v2.1"),
        "skip_depth": output.get("skip_depth", True),
        "naming_mode": output.get("naming_mode", "conflict-id"),
        "with_subtask_index": output.get("with_subtask_index", True),
        "stats_frames": output.get("stats_frames", 100),
        "data_file_mb": output.get("data_file_size_in_mb", 100),
        "video_file_mb": output.get("video_file_size_in_mb", 500),
        "workers": output.get("workers", max(1, min(8, (os.cpu_count() or 2) // 2))),
    }
    values.update({k: v for k, v in overrides.items() if v is not None})
    if values["output_format"] not in ("v2.1", "v3.0"):
        raise ToolError(f"不支持的输出格式：{values['output_format']}（只支持 v2.1 或 v3.0）")
    if values["naming_mode"] not in ("conflict-id", "always-id", "plain"):
        raise ToolError(f"不支持的命名模式：{values['naming_mode']}（只支持 conflict-id、always-id 或 plain）")
    return Options(robot=robot, trim=trim_cfg, **values)


# --------------------------------------------------------------------------- 规划


def _probe_worker(args) -> dict:
    layout, task_id, episode_id, robot, with_depth, trim_cfg = args
    probe = raw.probe_episode(layout, task_id, episode_id, robot, with_depth).to_dict()
    if not probe["problems"]:
        raw_len = probe["length"]
        if trim_cfg.trim_scope != "none":
            vectors = raw.load_vectors(probe["proprio"], robot)
            video_paths = {k: Path(v["path"]) for k, v in probe["videos"].items()}
            tplan = trim.plan_episode_trim(probe["proprio"], vectors, video_paths, robot, trim_cfg)
            probe["raw_length"] = tplan["raw_length"]
            probe["length"] = tplan["length"]
            probe["trimmed"] = tplan["trimmed"]
            probe["kept_indices"] = tplan["kept_indices"]
            probe["deleted_ranges"] = tplan["deleted_ranges"]
            probe["reported_static_ranges"] = tplan["reported_static_ranges"]
        else:
            probe["raw_length"] = raw_len
            probe["trimmed"] = False
            probe["kept_indices"] = None
            probe["deleted_ranges"] = []
            probe["reported_static_ranges"] = []
    return probe


def _signature(probe: dict) -> str:
    """同一数据集里必须一致的东西：深度图尺寸、每路视频的分辨率和编码（向量维度已由配置定死）。"""
    videos = {k: [v["height"], v["width"], v["codec"], v["pix_fmt"]] for k, v in sorted(probe["videos"].items())}
    return json.dumps([probe["depth_shape"], videos])


def build_plan(layout: Layout, task_id: str, options: Options, work_dir: Path, reporter: Reporter) -> dict:
    info = {str(entry["episode_id"]): entry for entry in layout.task_info(task_id)}
    observed = layout.observation_episode_ids(task_id)
    proprio = layout.proprio_episode_ids(task_id, reporter)
    name = layout.dataset_name(task_id, naming_mode=options.naming_mode,
                               task_name=next(iter(info.values()))["task_name"])

    skipped = []
    for episode_id in sorted(set(info) | observed | proprio, key=int):
        reasons = []
        if episode_id not in info:
            reasons.append("task_info 里没有这一集")
        if episode_id not in observed:
            reasons.append("没有观测目录")
        if episode_id not in proprio:
            reasons.append("没有本体感知文件")
        if reasons:
            skipped.append({"episode_id": episode_id, "reason": "；".join(reasons)})
    candidates = sorted(set(info) & observed & proprio, key=int)
    if options.episodes is not None:
        wanted = set(options.episodes)
        missing = [item for item in skipped if item["episode_id"] in wanted]
        unknown = sorted(wanted - set(info) - observed - proprio, key=int)
        if missing or unknown:
            first = missing[0] if missing else {"episode_id": unknown[0], "reason": "任务里没有这一集"}
            raise ToolError(f"指定的 {len(missing) + len(unknown)} 集不能转，例如 {first['episode_id']}：{first['reason']}")
        skipped = [item for item in skipped if item["episode_id"] in wanted]
        for episode_id in candidates:
            if episode_id not in wanted:
                skipped.append({"episode_id": episode_id, "reason": "调用方未选（剔除）"})
        candidates = [c for c in candidates if c in wanted]

    bad_path = work_dir / "bad_episodes.json"
    bad = fsio.read_json(bad_path) if bad_path.is_file() else {}
    for episode_id in [c for c in candidates if c in bad]:
        skipped.append({"episode_id": episode_id, "reason": f"上次处理失败：{bad[episode_id]}"})
    if options.episodes is not None and any(c in bad for c in candidates):
        first = next(c for c in candidates if c in bad)
        raise ToolError(f"指定的集 {first} 上次处理失败：{bad[first]}")
    candidates = [c for c in candidates if c not in bad]
    if options.max_episodes is not None and options.episodes is None:
        candidates = candidates[: options.max_episodes]
    if not candidates:
        raise ToolError(f"任务 {task_id} 没有可转换的 episode（观测、本体感知、task_info 三者没有交集）。"
                        "如果还没解压，先运行 extract。")

    reporter.log(f"任务 {task_id}：检查 {len(candidates)} 集 ...")
    jobs = [(layout, task_id, episode_id, options.robot, not options.skip_depth, options.trim)
            for episode_id in candidates]
    probes = []
    with ProcessPoolExecutor(options.workers, mp_context=get_context("spawn"), max_tasks_per_child=40) as pool:
        for done, probe in enumerate(pool.map(_probe_worker, jobs, chunksize=4), 1):
            probes.append(probe)
            reporter.progress("probe", done, len(jobs), task_id=task_id)

    healthy = [p for p in probes if not p["problems"]]
    for probe in probes:
        if probe["problems"]:
            skipped.append({"episode_id": probe["episode_id"], "reason": "；".join(probe["problems"])})
    if not healthy:
        raise ToolError(f"任务 {task_id} 的 {len(probes)} 集全部没通过检查，例如："
                        f"{skipped[-1]['episode_id']}：{skipped[-1]['reason']}")
    # 同一个数据集里维度、分辨率、编码必须一致；以占多数的那种为准，其余跳过。
    common = collections.Counter(_signature(p) for p in healthy).most_common(1)[0][0]
    for probe in healthy:
        if _signature(probe) != common:
            skipped.append({"episode_id": probe["episode_id"], "reason": "维度、分辨率或视频编码与本任务多数 episode 不一致"})
    healthy = [p for p in healthy if _signature(p) == common]
    if options.episodes is not None and len(healthy) != len(probes):
        failed_ids = {p["episode_id"] for p in probes} - {p["episode_id"] for p in healthy}
        first = next(item for item in skipped if item["episode_id"] in failed_ids)
        raise ToolError(f"指定的集有 {len(probes) - len(healthy)} 集没通过检查，例如 {first['episode_id']}：{first['reason']}")

    tasks: list[str] = []
    subtasks: list[dict] = []
    subtask_map: dict[str, int] = {}
    for probe in healthy:
        entry = info[probe["episode_id"]]
        raw_ac = (entry.get("label_info") or entry.get("lable_info") or {}).get("action_config") or []
        for seg in raw_ac:
            text = str(seg.get("action_text", "")).strip()
            skill = str(seg.get("skill", "")).strip()
            if text and text not in subtask_map:
                subtask_map[text] = len(subtasks)
                subtasks.append({"subtask_index": subtask_map[text], "subtask": text, "skill": skill})

    episodes = []
    index_from = 0
    for episode_index, probe in enumerate(healthy):
        entry = info[probe["episode_id"]]
        task = options.robot.instruction(entry)
        if task not in tasks:
            tasks.append(task)
        raw_ac = (entry.get("label_info") or entry.get("lable_info") or {}).get("action_config") or []
        raw_length = int(probe.get("raw_length", probe["length"]))
        kept_indices = probe.get("kept_indices")
        _, remapped_ac = trim.remap_action_config(raw_ac, raw_length, kept_indices, subtask_map)
        ep_subtasks: list[str] = []
        for seg in remapped_ac:
            if seg["action_text"] and seg["action_text"] not in ep_subtasks:
                ep_subtasks.append(seg["action_text"])
        episodes.append({
            "episode_id": probe["episode_id"], "episode_index": episode_index, "index_from": index_from,
            "raw_length": raw_length, "length": int(probe["length"]),
            "trimmed": bool(probe.get("trimmed", False)),
            "kept_indices": kept_indices,
            "deleted_ranges": probe.get("deleted_ranges", []),
            "reported_static_ranges": probe.get("reported_static_ranges", []),
            "task": task, "task_index": tasks.index(task),
            "task_name": str(entry.get("task_name", "")),
            "init_scene_text": str(entry.get("init_scene_text", "")),
            "subtasks": ep_subtasks,
            "raw_action_config": raw_ac,
            "action_config": remapped_ac,
            "proprio": probe["proprio"],
            "videos": {k: {"path": v["path"], "size": v["size"], "duration": v["duration"]}
                       for k, v in probe["videos"].items()},
        })
        index_from += int(probe["length"])

    first = healthy[0]
    return {
        "task_id": task_id, "dataset_name": name, "tasks": tasks, "subtasks": subtasks, "episodes": episodes,
        "skipped": sorted(skipped, key=lambda item: int(item["episode_id"])),
        "depth_shape": first["depth_shape"],
        "video_formats": {k: {f: v[f] for f in ("height", "width", "codec", "pix_fmt", "has_audio")}
                          for k, v in first["videos"].items()},
        "total_frames": index_from,
        "trimmed_episodes": sum(1 for e in episodes if e["trimmed"]),
        "deleted_frames": sum(e["raw_length"] - e["length"] for e in episodes),
        "options": options.summary(),
    }


def build_features(plan: dict, options: Options) -> dict:
    robot = options.robot
    features = {}
    for key, fmt in plan["video_formats"].items():
        features[key] = {
            "dtype": "video", "shape": [fmt["height"], fmt["width"], 3], "names": ["height", "width", "channels"],
            "info": {"video.height": fmt["height"], "video.width": fmt["width"], "video.codec": fmt["codec"],
                     "video.pix_fmt": fmt["pix_fmt"], "video.is_depth_map": False, "video.fps": robot.fps,
                     "video.channels": 3, "has_audio": fmt["has_audio"]},
        }
    if not options.skip_depth and robot.depth is not None:
        height, width = plan["depth_shape"]
        features[robot.depth.name] = {"dtype": "image", "shape": [height, width, 1],
                                      "names": ["height", "width", "channels"]}
    for vector in robot.vectors:
        features[vector.name] = {"dtype": "float32", "shape": [len(vector.names)], "names": vector.names}
    features["timestamp"] = {"dtype": "float32", "shape": [1], "names": None}
    for key in ("frame_index", "episode_index", "index", "task_index"):
        features[key] = {"dtype": "int64", "shape": [1], "names": None}
    if options.with_subtask_index:
        features["subtask_index"] = {"dtype": "int64", "shape": [1], "names": None}
    return features


# --------------------------------------------------------------------------- 暂存（每集一个进程任务）


def _arrow_schema(features: dict):
    import datasets

    hf = {}
    hf_meta = {}
    for key, feature in features.items():
        if feature["dtype"] == "video":
            continue
        if feature["dtype"] == "image":
            hf[key] = datasets.Image()
            hf_meta[key] = {"_type": "Image"}
        elif feature["shape"] == [1]:
            hf[key] = datasets.Value(feature["dtype"])
            hf_meta[key] = {"dtype": feature["dtype"], "_type": "Value"}
        else:
            hf[key] = datasets.Sequence(datasets.Value(feature["dtype"]), length=feature["shape"][0])
            hf_meta[key] = {
                "feature": {"dtype": feature["dtype"], "_type": "Value"},
                "length": feature["shape"][0],
                "_type": "Sequence",
            }
    schema = datasets.Features(hf).arrow_schema
    # 显式使用 _type='Sequence' 而非新版 datasets 的 _type='List'，保证 LeRobot v2 (datasets 2.x) 与 v3 均可直接读取
    meta = dict(schema.metadata or {})
    meta[b"huggingface"] = json.dumps({"info": {"features": hf_meta}}, ensure_ascii=False).encode("utf-8")
    return schema.with_metadata(meta)


def _encode_depth(depth_m: np.ndarray) -> bytes:
    """float32（米）存成无损压缩的 TIFF；读出来与未压缩时逐值相同，体积约为六分之一。"""
    from PIL import Image

    buffer = io.BytesIO()
    Image.fromarray(depth_m).save(buffer, format="TIFF", compression="tiff_adobe_deflate")
    return buffer.getvalue()


def _downsample(images: np.ndarray, target: int = 150, threshold: int = 300) -> np.ndarray:
    """(n, 通道, 高, 宽) 按 LeRobot 的做法隔点取样到约 150 像素，统计用。"""
    height, width = images.shape[-2:]
    if max(height, width) < threshold:
        return images
    factor = int(width / target) if width > height else int(height / target)
    return images[..., ::factor, ::factor]


def _image_stats(images: np.ndarray, scale: float, channels: int = 3) -> dict:
    from lerobot.datasets.compute_stats import get_feature_stats

    # 必须先转成 float64：LeRobot 内部用“平方的均值 − 均值的平方”算方差，
    # uint8 直接平方会溢出，float32 则在均值大、波动小的维度上精度不够。
    stats = get_feature_stats(images.astype(np.float64), axis=(0, 2, 3), keepdims=True)
    out = {}
    for key, value in stats.items():
        if key == "count":
            out[key] = value
            continue
        value = np.squeeze(value / scale, axis=0)
        # LeRobot 汇总统计时要求图像类特征的统计一律是 (3,1,1)；单通道深度图只能把同一组数复制三份。
        out[key] = np.repeat(value, 3, axis=0) if channels == 1 else value
    return out


def _to_lists(stats: dict) -> dict:
    return {key: {name: np.asarray(value).tolist() for name, value in item.items()} for key, item in stats.items()}


def stage_episode(job: dict) -> dict:
    """处理一集：写 <staging>/data.parquet、stats.json（及裁剪后的重编码视频），最后写 meta.json 作为完成标记。"""
    import pyarrow as pa
    import pyarrow.parquet as pq
    from lerobot.datasets.compute_stats import get_feature_stats

    episode, staging = job["episode"], Path(job["staging"])
    raw_length = int(episode.get("raw_length", episode["length"]))
    length = int(episode["length"])
    kept_indices = episode.get("kept_indices")
    trimmed = bool(episode.get("trimmed", False)) and kept_indices is not None
    marker = {
        "episode_id": episode["episode_id"], "episode_index": episode["episode_index"],
        "index_from": episode["index_from"], "task_index": episode["task_index"],
        "raw_length": raw_length, "length": length, "trimmed": trimmed,
        "deleted_ranges": episode.get("deleted_ranges", []),
        "fingerprint": job["fingerprint"],
    }
    def _stage_once() -> dict:
        if (staging / "meta.json").is_file() and fsio.read_json(staging / "meta.json") == marker:
            return {"episode_id": episode["episode_id"], "ok": True, "reused": True}
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        layout = Layout(Path(job["raw_root"]), Path(job["extracted_root"]))
        task_id, episode_id = job["task_id"], episode["episode_id"]
        features, robot = job["features"], job["robot"]
        depth_cfg = robot.depth
        with_depth = depth_cfg is not None and depth_cfg.name in features

        vectors = raw.load_vectors(episode["proprio"], robot)
        got = len(next(iter(vectors.values())))
        if got != raw_length:
            raise ValueError(f"帧数从 {raw_length} 变成了 {got}，源数据在规划之后被改过")
        raw_ts = raw.load_raw_timestamps_ns(episode["proprio"])
        if len(raw_ts) != raw_length:
            raise ValueError(f"h5 timestamp 长度 {len(raw_ts)} 与帧数 {raw_length} 不一致")

        if trimmed:
            kept_arr = np.asarray(kept_indices, dtype=np.int64)
            vectors = {k: v[kept_arr] for k, v in vectors.items()}
            raw_ts = raw_ts[kept_arr]
            source_frame_idx = kept_arr
        else:
            source_frame_idx = np.arange(length, dtype=np.int64)
        np.save(staging / "raw_timestamps.npy", raw_ts)
        np.save(staging / "source_frame_index.npy", source_frame_idx)

        columns = {
            **vectors,
            "timestamp": (np.arange(length) / robot.fps).astype(np.float32),
            "frame_index": np.arange(length, dtype=np.int64),
            "episode_index": np.full(length, episode["episode_index"], dtype=np.int64),
            "index": np.arange(episode["index_from"], episode["index_from"] + length, dtype=np.int64),
            "task_index": np.full(length, episode["task_index"], dtype=np.int64),
        }
        if "subtask_index" in features:
            subtask_col, _ = trim.remap_action_config(
                episode.get("raw_action_config", []),
                raw_length,
                kept_indices if trimmed else None,
                job.get("subtask_map") or {},
            )
            columns["subtask_index"] = subtask_col

        sample = np.unique(np.round(np.linspace(0, length - 1, min(job["stats_frames"], length))).astype(int))
        sampled = set(sample.tolist())

        schema = _arrow_schema(features)
        depth_paths = (raw.depth_files(layout.observation_dir(task_id, episode_id) / depth_cfg.dir, depth_cfg, raw_length)
                       if with_depth else [])
        depth_samples = []
        with pq.ParquetWriter(staging / "data.parquet", schema, compression="snappy") as writer:
            for start in range(0, length, _BATCH):
                stop = min(start + _BATCH, length)
                batch = {}
                if with_depth:
                    cells = []
                    for frame in range(start, stop):
                        src_frame = int(source_frame_idx[frame])
                        depth = raw.read_depth_m(depth_paths[src_frame], depth_cfg.unit_m)
                        if list(depth.shape) != features[depth_cfg.name]["shape"][:2]:
                            raise ValueError(f"第 {src_frame} 帧深度图尺寸是 {depth.shape}")
                        if frame in sampled:
                            depth_samples.append(_downsample(depth[None, None])[0])
                        cells.append({"bytes": _encode_depth(depth), "path": None})
                    batch[depth_cfg.name] = cells
                for key, values in columns.items():
                    batch[key] = values[start:stop].tolist()
                writer.write_table(pa.Table.from_pydict(batch, schema=schema))

        stats = {key: get_feature_stats(values.astype(np.float64), axis=0, keepdims=values.ndim == 1)
                 for key, values in columns.items()}
        if with_depth:
            stats[depth_cfg.name] = _image_stats(np.stack(depth_samples), scale=1.0, channels=1)

        trimmed_videos_meta = {}
        for key, video in episode["videos"].items():
            if trimmed:
                dst_video = staging / "videos" / f"{key}.mp4"
                vinfo = trim.reencode_trimmed_video(Path(video["path"]), dst_video, kept_indices, robot.fps)
                trimmed_videos_meta[key] = {"size": vinfo["size"], "duration": vinfo["duration"]}
                frames = raw.decode_frames(dst_video, sample.tolist())
            else:
                frames = raw.decode_frames(Path(video["path"]), sample.tolist())
            stats[key] = _image_stats(_downsample(frames.transpose(0, 3, 1, 2)), scale=255.0)
        if trimmed_videos_meta:
            fsio.write_json(staging / "trimmed_videos.json", trimmed_videos_meta, indent=None)
        fsio.write_json(staging / "stats.json", _to_lists(stats), indent=None)
        fsio.write_json(staging / "meta.json", marker, indent=None)
        return {"episode_id": episode["episode_id"], "ok": True, "reused": False}

    try:
        return fsio.retry_nfs(_stage_once)
    except Exception as error:  # noqa: BLE001  单集失败不拖垮整个任务，原因交回主进程记录
        shutil.rmtree(staging, ignore_errors=True)
        return {
            "episode_id": episode["episode_id"],
            "ok": False,
            "error": f"{type(error).__name__}: {error}",
            "infra_error": fsio.is_infra_io_error(error),
        }


# --------------------------------------------------------------------------- 组装


def _next_file(chunk: int, file: int, chunks_size: int) -> tuple[int, int]:
    return (chunk + 1, 0) if file + 1 == chunks_size else (chunk, file + 1)


def group_by_size(sizes: list[int], limit_bytes: int, chunks_size: int) -> list[tuple[int, int, list[int]]]:
    """把按顺序排列的条目分组，每组总大小不超过上限（单个超限的独占一组）。

    返回 [(chunk_index, file_index, [条目下标...])]；条目属于哪个文件在这里一次定死，
    写文件和写元数据都用这同一份结果。
    """
    groups: list[tuple[int, int, list[int]]] = []
    chunk = file = size = 0
    current: list[int] = []
    for position, item_size in enumerate(sizes):
        if current and size + item_size >= limit_bytes:
            groups.append((chunk, file, current))
            chunk, file = _next_file(chunk, file, chunks_size)
            current, size = [], 0
        current.append(position)
        size += item_size
    if current:
        groups.append((chunk, file, current))
    return groups


def concat_videos(inputs: list[Path], output: Path) -> dict:
    """无损拼接（只换封装、不重新编码），做法与 LeRobot 的 concatenate_video_files 相同。"""
    import av

    output.parent.mkdir(parents=True, exist_ok=True)
    listing = output.with_suffix(".ffconcat")
    partial = output.with_name(output.name + ".part.mp4")
    try:
        with listing.open("w", encoding="utf-8") as file:
            file.write("ffconcat version 1.0\n")
            for path in inputs:
                escaped = str(path.resolve()).replace("'", "'\\''")
                file.write(f"file '{escaped}'\n")
        with av.open(str(listing), mode="r", format="concat", options={"safe": "0"}) as source, \
                av.open(str(partial), mode="w", options={"movflags": "faststart"}) as target:
            streams = {}
            for stream in source.streams:
                if stream.type in ("video", "audio", "subtitle"):
                    streams[stream.index] = target.add_stream_from_template(template=stream, opaque=True)
                    streams[stream.index].time_base = stream.time_base
            for packet in source.demux():
                if packet.stream.index not in streams or packet.dts is None:
                    continue
                packet.stream = streams[packet.stream.index]
                target.mux(packet)
        info = raw.video_info(partial)
        partial.replace(output)
        return info
    finally:
        listing.unlink(missing_ok=True)
        partial.unlink(missing_ok=True)


def _place(source: Path, target: Path) -> None:
    """同盘优先硬链接、跨盘回退复制；经 .part 原子替换并带 NFS 瞬时重试。"""
    real_source = source.resolve()

    def _op() -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(f".{target.name}.{os.getpid()}.part")
        part.unlink(missing_ok=True)
        try:
            try:
                os.link(real_source, part)
            except OSError as error:
                if error.errno not in {errno.EXDEV, errno.EMLINK, errno.EPERM, errno.EOPNOTSUPP}:
                    raise
                shutil.copyfile(real_source, part)
            part.replace(target)
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    fsio.retry_nfs(_op)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    """原子写 JSONL（先写 .tmp 再替换），并对 NFS 瞬时抖动做短重试。"""
    def _op() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as file:
                for row in rows:
                    file.write(json.dumps(row, ensure_ascii=False) + "\n")
            tmp.replace(path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    fsio.retry_nfs(_op)


def _write_agibot_sidecars(plan: dict, staging_root: Path, root: Path, options: Options) -> None:
    """写出 LeRobot 标准之外的可追溯元数据、子任务词表与原始 H5 纳秒时间戳（v2.1 与 v3.0 共用）。"""
    import pyarrow as pa
    import pyarrow.parquet as pq

    episodes = plan["episodes"]
    agibot_rows = []
    ts_tables = []
    for episode in episodes:
        ep_id = str(episode["episode_id"])
        ep_idx = int(episode["episode_index"])
        length = int(episode["length"])
        ts_path = staging_root / ep_id / "raw_timestamps.npy"
        src_idx_path = staging_root / ep_id / "source_frame_index.npy"
        raw_ts = np.load(ts_path) if ts_path.is_file() else raw.load_raw_timestamps_ns(episode["proprio"])
        source_frame_idx = (np.load(src_idx_path) if src_idx_path.is_file()
                            else np.arange(length, dtype=np.int64))
        ts_tables.append(pa.table({
            "episode_index": np.full(length, ep_idx, dtype=np.int64),
            "agibot_episode_id": np.full(length, int(ep_id), dtype=np.int64),
            "frame_index": np.arange(length, dtype=np.int64),
            "source_frame_index": source_frame_idx.astype(np.int64),
            "timestamp_ns": raw_ts,
        }))
        agibot_rows.append({
            "episode_index": ep_idx,
            "agibot_episode_id": int(ep_id),
            "agibot_task_id": int(plan["task_id"]),
            "task_name": episode.get("task_name", ""),
            "init_scene_text": episode.get("init_scene_text", ""),
            "raw_length": int(episode.get("raw_length", length)),
            "length": length,
            "trimmed": bool(episode.get("trimmed", False)),
            "deleted_ranges": episode.get("deleted_ranges", []),
            "reported_static_ranges": episode.get("reported_static_ranges", []),
            "raw_timestamp_ns_start": int(raw_ts[0]),
            "raw_timestamp_ns_end": int(raw_ts[-1]),
            "subtasks": episode.get("subtasks", []),
            "action_config": episode.get("action_config", []),
        })
    _write_jsonl(root / "meta/agibot_episodes.jsonl", agibot_rows)
    if options.with_subtask_index:
        _write_jsonl(root / "meta/subtasks.jsonl", plan.get("subtasks", []))
    if ts_tables:
        merged_ts = pa.concat_tables(ts_tables)
        fsio.retry_nfs(lambda: pq.write_table(merged_ts, root / "meta/agibot_timestamps.parquet", compression="snappy"))
    depth_note = ("已禁用（skip_depth=True），仅保留 RGB 视频与本体状态/动作"
                  if options.skip_depth
                  else "深度图为 float32，单位米；统计值按 LeRobot 要求复制成 3 通道")
    fsio.write_json(root / "meta/agibot_conversion.json", {
        "tool": "agibot2lerobot", "tool_version": __version__,
        "codebase_version": options.output_format, "agibot_task_id": int(plan["task_id"]),
        "dataset_name": plan["dataset_name"], "options": plan["options"],
        "converted_episodes": len(episodes),
        "trimmed_episodes": int(plan.get("trimmed_episodes", 0)),
        "deleted_frames": int(plan.get("deleted_frames", 0)),
        "total_subtasks": len(plan.get("subtasks", [])),
        "skipped_episodes": plan["skipped"],
        "robot_config": {"path": options.robot.path, "sha256": options.robot.sha256, "text": options.robot.text},
        "notes": {
            "depth": depth_note,
            "image_stats": f"图像特征统计来自每集均匀抽取的最多 {options.stats_frames} 帧；数值特征是每集全量精确统计",
            "timestamp": (f"data parquet 内标准 timestamp 为 frame_index / {options.robot.fps}（与视频帧对齐）；"
                          "原始 H5 int64 纳秒时间戳与 source_frame_index 另存于 meta/agibot_timestamps.parquet"),
            "subtask_index": ("task_index 指向整集任务描述（meta/tasks.jsonl）；"
                              "subtask_index 指向逐帧子任务阶段（meta/subtasks.jsonl，未覆盖帧为 -1）"
                              if options.with_subtask_index else "已禁用（with_subtask_index=False）"),
            "trim": f"三层静止帧裁剪模式={options.trim.trim_scope}，默认对齐 agibot_world_2026 共识规则（首尾静止+三路工作区相机ROI+15帧缓冲+净删≥{options.trim.min_delete_s}s）",
        },
    })


def assemble_v21(plan: dict, staging_root: Path, root: Path, options: Options, reporter: Reporter) -> None:
    """组装标准 LeRobot v2.1 数据集：每集独立 parquet 与 mp4，写逐集真实统计 episodes_stats.jsonl 与汇总 stats.json。"""
    from lerobot.datasets.compute_stats import aggregate_stats

    episodes = plan["episodes"]
    features = build_features(plan, options)
    video_keys = sorted(plan["video_formats"])
    chunks_size = options.chunks_size

    episodes_jsonl = []
    episodes_stats_jsonl = []
    all_stats = []

    for done, episode in enumerate(episodes, 1):
        ep_idx = int(episode["episode_index"])
        ep_chunk = ep_idx // chunks_size
        ep_id = str(episode["episode_id"])
        length = int(episode["length"])

        staged_parquet = staging_root / ep_id / "data.parquet"
        target_parquet = root / V21_DATA_PATH.format(episode_chunk=ep_chunk, episode_index=ep_idx)
        _place(staged_parquet, target_parquet)
        reporter.progress("data", done, len(episodes), task_id=plan["task_id"])

        for key in video_keys:
            if episode.get("trimmed"):
                src_video = staging_root / ep_id / "videos" / f"{key}.mp4"
            else:
                src_video = Path(episode["videos"][key]["path"])
            dst_video = root / V21_VIDEO_PATH.format(episode_chunk=ep_chunk, video_key=key, episode_index=ep_idx)
            _place(src_video, dst_video)
        reporter.progress("videos", done, len(episodes), task_id=plan["task_id"])

        stats = fsio.read_json(staging_root / ep_id / "stats.json")
        ordered_stats = {key: stats[key] for key in features if key in stats}
        episodes_stats_jsonl.append({"episode_index": ep_idx, "stats": ordered_stats})
        all_stats.append({k: {n: np.array(v) for n, v in item.items()} for k, item in ordered_stats.items()})
        ep_row = {
            "episode_index": ep_idx,
            "tasks": [episode["task"]],
            "length": length,
            "agibot_episode_id": int(ep_id),
            "task_name": episode.get("task_name", ""),
            "init_scene_text": episode.get("init_scene_text", ""),
            "subtasks": episode.get("subtasks", []),
            "action_config": episode.get("action_config", []),
        }
        episodes_jsonl.append(ep_row)

    _write_jsonl(root / "meta/tasks.jsonl",
                 [{"task_index": idx, "task": task} for idx, task in enumerate(plan["tasks"])])
    _write_jsonl(root / "meta/episodes.jsonl", episodes_jsonl)
    _write_jsonl(root / "meta/episodes_stats.jsonl", episodes_stats_jsonl)

    aggregated = aggregate_stats(all_stats)
    fsio.write_json(root / "meta/stats.json",
                    _to_lists({k: aggregated[k] for k in features if k in aggregated}), indent=4)
    total_chunks = math.ceil(len(episodes) / chunks_size) if episodes else 0
    fsio.write_json(root / "meta/info.json", {
        "codebase_version": "v2.1", "robot_type": options.robot.robot_type,
        "total_episodes": len(episodes), "total_frames": plan["total_frames"], "total_tasks": len(plan["tasks"]),
        "total_videos": len(episodes) * len(video_keys), "total_chunks": total_chunks,
        "chunks_size": chunks_size, "fps": options.robot.fps,
        "splits": {"train": f"0:{len(episodes)}"}, "data_path": V21_DATA_PATH,
        "video_path": V21_VIDEO_PATH if video_keys else None, "features": features,
    }, indent=4)
    _write_agibot_sidecars(plan, staging_root, root, options)


def assemble(plan: dict, staging_root: Path, root: Path, options: Options, reporter: Reporter) -> None:
    if options.output_format == "v2.1":
        assemble_v21(plan, staging_root, root, options, reporter)
        return
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq
    from lerobot.datasets.compute_stats import aggregate_stats

    episodes = plan["episodes"]
    features = build_features(plan, options)
    rows = [{"episode_index": e["episode_index"]} for e in episodes]

    # 数据分片
    staged = [staging_root / e["episode_id"] / "data.parquet" for e in episodes]
    groups = group_by_size([p.stat().st_size for p in staged], options.data_file_mb * 1024**2, options.chunks_size)
    for done, (chunk, file, members) in enumerate(groups, 1):
        target = root / DATA_PATH.format(chunk_index=chunk, file_index=file)
        if len(members) == 1:
            _place(staged[members[0]], target)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(pa.concat_tables([pq.read_table(staged[m]) for m in members]), target,
                           compression="snappy")
        for member in members:
            episode = episodes[member]
            rows[member].update({"data/chunk_index": chunk, "data/file_index": file,
                                 "dataset_from_index": episode["index_from"],
                                 "dataset_to_index": episode["index_from"] + episode["length"]})
        reporter.progress("data", done, len(groups), task_id=plan["task_id"])

    # 视频分片：每路相机各自分组、拼接
    video_keys = sorted(plan["video_formats"])
    video_sources: dict[tuple[int, str], tuple[Path, int, float]] = {}
    for m, episode in enumerate(episodes):
        ep_id = str(episode["episode_id"])
        trimmed_meta_path = staging_root / ep_id / "trimmed_videos.json"
        trimmed_meta = fsio.read_json(trimmed_meta_path) if (episode.get("trimmed") and trimmed_meta_path.is_file()) else {}
        for key in video_keys:
            if episode.get("trimmed"):
                vpath = staging_root / ep_id / "videos" / f"{key}.mp4"
                vsize = int(trimmed_meta[key]["size"]) if key in trimmed_meta else vpath.stat().st_size
                vdur = float(trimmed_meta[key]["duration"]) if key in trimmed_meta else episode["length"] / options.robot.fps
            else:
                vpath = Path(episode["videos"][key]["path"])
                vsize = int(episode["videos"][key]["size"])
                vdur = float(episode["videos"][key]["duration"])
            video_sources[(m, key)] = (vpath, vsize, vdur)

    jobs = []
    for key in video_keys:
        sizes = [video_sources[(m, key)][1] for m in range(len(episodes))]
        for chunk, file, members in group_by_size(sizes, options.video_file_mb * 1024**2, options.chunks_size):
            jobs.append((key, chunk, file, members))

    def concat_job(job):
        key, chunk, file, members = job
        target = root / VIDEO_PATH.format(video_key=key, chunk_index=chunk, file_index=file)
        info = concat_videos([video_sources[(m, key)][0] for m in members], target)
        expected = sum(episodes[m]["length"] for m in members)
        if info["frames"] != expected:
            raise ToolError(f"拼接后的视频帧数不对：{target} 有 {info['frames']} 帧，应为 {expected}")
        return job

    with ThreadPoolExecutor(max(1, min(4, options.workers))) as pool:
        for done, (key, chunk, file, members) in enumerate(pool.map(concat_job, jobs), 1):
            clock = 0.0
            for member in members:
                duration = video_sources[(member, key)][2]
                rows[member].update({f"videos/{key}/chunk_index": chunk, f"videos/{key}/file_index": file,
                                     f"videos/{key}/from_timestamp": clock,
                                     f"videos/{key}/to_timestamp": clock + duration})
                clock += duration
            reporter.progress("videos", done, len(jobs), task_id=plan["task_id"])

    # 元数据
    all_stats = []
    for row, episode in zip(rows, episodes, strict=True):
        stats = fsio.read_json(staging_root / episode["episode_id"] / "stats.json")
        all_stats.append({k: {n: np.array(v) for n, v in item.items()} for k, item in stats.items()})
        ordered = {"episode_index": row["episode_index"], "data/chunk_index": row["data/chunk_index"],
                   "data/file_index": row["data/file_index"], "dataset_from_index": row["dataset_from_index"],
                   "dataset_to_index": row["dataset_to_index"]}
        ordered.update({k: v for k, v in row.items() if k.startswith("videos/")})
        ordered.update({"tasks": [episode["task"]], "length": episode["length"]})
        for key in features:
            for name, value in stats[key].items():
                ordered[f"stats/{key}/{name}"] = value
        ordered.update({"meta/episodes/chunk_index": 0, "meta/episodes/file_index": 0})
        row.clear()
        row.update(ordered)
    episodes_path = root / EPISODES_PATH
    episodes_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), episodes_path)

    pd.DataFrame({"task_index": range(len(plan["tasks"]))}, index=plan["tasks"]).to_parquet(root / "meta/tasks.parquet")
    aggregated = aggregate_stats(all_stats)
    fsio.write_json(root / "meta/stats.json", _to_lists({k: aggregated[k] for k in sorted(aggregated)}), indent=4)
    fsio.write_json(root / "meta/info.json", {
        "codebase_version": "v3.0", "robot_type": options.robot.robot_type,
        "total_episodes": len(episodes), "total_frames": plan["total_frames"], "total_tasks": len(plan["tasks"]),
        "chunks_size": options.chunks_size, "data_files_size_in_mb": options.data_file_mb,
        "video_files_size_in_mb": options.video_file_mb, "fps": options.robot.fps,
        "splits": {"train": f"0:{len(episodes)}"}, "data_path": DATA_PATH, "video_path": VIDEO_PATH,
        "features": features,
    }, indent=4)

    # LeRobot 标准之外的附加信息：序号与原始 episode ID 的对照、原始纳秒时间戳、分段动作标注、转换记录
    _write_agibot_sidecars(plan, staging_root, root, options)


# --------------------------------------------------------------------------- 入口


def convert_task(layout: Layout, task_id: str, output_root: Path | None, options: Options, reporter: Reporter,
                 work_root: Path | None = None, dataset_dir: Path | None = None) -> dict:
    """转一个任务。产物写到 dataset_dir（给了的话），否则按 naming_mode 写到 <output_root>/<任务目录名>。"""
    from . import verify

    info = layout.task_info(task_id)
    name = layout.dataset_name(task_id, naming_mode=options.naming_mode, task_name=info[0]["task_name"])
    if dataset_dir is not None:
        final = Path(dataset_dir).resolve()
        output_root = final.parent
    else:
        output_root = Path(output_root).resolve()
        final = output_root / name
    if final.exists():
        if (final / "meta/info.json").is_file():
            reporter.log(f"任务 {task_id}：{final} 已存在，跳过转换。")
            return {"task_id": task_id, "dataset": str(final), "status": "exists"}
        raise ToolError(f"{final} 已存在但不是完整的数据集，请先确认并移走它。")
    work = (Path(work_root).resolve() if work_root else output_root / ".agibot2lerobot_work") / name
    work.mkdir(parents=True, exist_ok=True)
    staging_root = work / "staging"

    plan = build_plan(layout, task_id, options, work, reporter)
    fsio.write_json(work / "plan.json", plan, indent=None)
    episodes = plan["episodes"]
    trim_msg = (f"，三层静止帧裁剪 {plan['trimmed_episodes']} 集共删 {plan['deleted_frames']} 帧"
                if plan.get("trimmed_episodes") else "")
    reporter.log(f"任务 {task_id} → {name}：可转 {len(episodes)} 集、{plan['total_frames']} 帧{trim_msg}；"
                 f"跳过 {len(plan['skipped'])} 集。")

    video_bytes = sum(v["size"] for e in episodes for v in e["videos"].values())
    need = video_bytes + (0 if options.skip_depth else plan["total_frames"] * _DEPTH_BYTES_PER_FRAME)
    free = fsio.free_bytes(output_root)
    if need + SPACE_MARGIN > free:
        raise ToolError(f"空间不够：产物预计 {fsio.human(need)}，{output_root} 只剩 {fsio.human(free)}。")
    reporter.log(f"产物预计 {fsio.human(need)}，输出位置剩余 {fsio.human(free)}。")

    features = build_features(plan, options)
    subtask_map = {item["subtask"]: int(item["subtask_index"]) for item in plan.get("subtasks", [])}
    wanted = {e["episode_id"] for e in episodes}
    for stale in [d for d in fsio.listdir(staging_root) if d not in wanted]:
        shutil.rmtree(staging_root / stale, ignore_errors=True)
    jobs = [{"episode": e, "staging": str(staging_root / e["episode_id"]), "task_id": task_id,
             "raw_root": str(layout.raw_root), "extracted_root": str(layout.extracted_root),
             "features": features, "subtask_map": subtask_map,
             "stats_frames": options.stats_frames, "fingerprint": options.fingerprint(),
             "robot": options.robot}
            for e in episodes]
    failed = {}
    infra_failed = {}
    with ProcessPoolExecutor(options.workers, mp_context=get_context("spawn"), max_tasks_per_child=20) as pool:
        futures = [pool.submit(stage_episode, job) for job in jobs]
        for done, future in enumerate(as_completed(futures), 1):
            result = future.result()
            if not result["ok"]:
                if result.get("infra_error"):
                    infra_failed[result["episode_id"]] = result["error"]
                else:
                    failed[result["episode_id"]] = result["error"]
                reporter.log(f"  episode {result['episode_id']} 失败：{result['error']}")
            reporter.progress("stage", done, len(jobs), task_id=task_id)
    if failed:
        bad_path = work / "bad_episodes.json"
        bad = fsio.read_json(bad_path) if bad_path.is_file() else {}
        bad.update(failed)
        fsio.write_json(bad_path, bad)
    if infra_failed:
        first_id, first_err = next(iter(infra_failed.items()))
        raise ToolError(
            f"任务 {task_id} 有 {len(infra_failed)} 集遇到存储/NFS I/O 异常（例如 {first_id}：{first_err}）；"
            "这些集未写入 bad_episodes.json，请排查存储后直接重跑同一条命令续跑。"
        )
    if failed:
        bad_path = work / "bad_episodes.json"
        raise ToolError(f"任务 {task_id} 有 {len(failed)} 集处理失败（原因记在 {bad_path}）。"
                        "直接重跑同一条命令即可：这些集会被跳过，已做完的不会重做，序号受影响的会自动补做。")

    partial = output_root / f".{final.name}.partial"
    shutil.rmtree(partial, ignore_errors=True)
    plan["_task_info"] = info
    try:
        assemble(plan, staging_root, partial, options, reporter)
        problems = verify.check_structure(partial)
        if problems:
            raise ToolError("组装后的自检没通过，产物没有发布：\n  " + "\n  ".join(problems[:20]))
        fsio.retry_nfs(lambda: partial.rename(final))
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    shutil.rmtree(work, ignore_errors=True)
    try:
        work.parent.rmdir()  # 没有别的任务在用就顺手删掉
    except OSError:
        pass
    digest = hashlib.sha256(fsio.read_bytes(final / "meta/info.json")).hexdigest()[:12]
    reporter.log(f"任务 {task_id} 转换完成：{final}（{fsio.human(fsio.tree_size(final))}，info {digest}）")
    return {"task_id": task_id, "dataset": str(final), "status": "converted", "episodes": len(episodes),
            "frames": plan["total_frames"], "trimmed_episodes": int(plan.get("trimmed_episodes", 0)),
            "deleted_frames": int(plan.get("deleted_frames", 0)), "skipped": plan["skipped"]}
