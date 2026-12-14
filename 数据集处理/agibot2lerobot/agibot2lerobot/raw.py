"""读取一个原生 episode：检查是否完整一致，取出向量特征、深度图和视频信息。

读哪些数据、拼成什么都由机器人配置（robot.RobotConfig，见 configs/agibot_g1.toml）决定，这里不写死。
"""

from __future__ import annotations

import io
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

from . import fsio
from .layout import Layout, ProprioRef
from .robot import Depth, RobotConfig


@dataclass
class Probe:
    """一个 episode 的体检结果；problems 非空表示这一集不能转。"""

    episode_id: str
    length: int = 0
    videos: dict[str, dict] = field(default_factory=dict)
    depth_shape: list[int] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    proprio: dict | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _h5(source: Path | ProprioRef | dict):
    import h5py

    if isinstance(source, dict):
        source = ProprioRef(**source)
    data = source.read() if isinstance(source, ProprioRef) else fsio.read_bytes(source)
    return h5py.File(io.BytesIO(data), "r")


def load_raw_timestamps_ns(source: Path | ProprioRef | dict) -> np.ndarray:
    """从 proprio_stats.h5 读取原始 int64 纳秒采集时间戳一维数组。"""
    with _h5(source) as file:
        if "timestamp" not in file:
            raise ValueError("h5 里缺少 timestamp")
        timestamps = np.asarray(file["timestamp"], dtype=np.int64).reshape(-1)
    if timestamps.size == 0:
        raise ValueError("h5 timestamp 为空")
    return timestamps


def load_vectors(source: Path | ProprioRef | dict, robot: RobotConfig) -> dict[str, np.ndarray]:
    """按配置从 h5 拼出每个向量特征（float32，[帧数, 维度]）。

    source 是解压出的 h5 路径，或 ProprioRef（可能指向共用归档里的一段）。
    数据集缺失、各数据集帧数不一致、维度与配置的 names 个数不符时抛 ValueError。
    """
    out: dict[str, np.ndarray] = {}
    lengths = set()
    with _h5(source) as file:
        for vector in robot.vectors:
            arrays = []
            for item in vector.sources:
                if item.dataset not in file:
                    raise ValueError(f"h5 里缺少 {item.dataset}")
                array = np.asarray(file[item.dataset])
                array = array.reshape(array.shape[0], -1)
                if array.shape[1] != len(item.names):
                    raise ValueError(f"{item.dataset} 有 {array.shape[1]} 维，配置的 names 有 {len(item.names)} 个"
                                     "（夹爪和灵巧手任务要用各自的配置）")
                arrays.append(array)
                lengths.add(array.shape[0])
            out[vector.name] = np.hstack(arrays).astype(np.float32)
    if len(lengths) != 1:
        raise ValueError(f"各数据集帧数不一致：{sorted(lengths)}")
    return out


def depth_files(depth_dir: Path, depth: Depth, length: int) -> list[Path]:
    """深度图必须正好是 pattern 从 0 起连续编号的 length 张（目录里同样格式的多一张、少一张都不行）。"""
    import re
    import string

    (prefix, _, _, _), *rest = string.Formatter().parse(depth.pattern)
    suffix = rest[0][0] if rest else ""
    matcher = re.compile(re.escape(prefix) + r"\d+" + re.escape(suffix))
    names = sorted(n for n in fsio.listdir(depth_dir) if matcher.fullmatch(n))
    expected = [depth.filename(i) for i in range(length)]
    if names != sorted(expected):
        raise ValueError(f"深度图有 {len(names)} 张，应为连续编号的 {length} 张")
    return [depth_dir / n for n in expected]


def read_depth_m(path: Path, unit_m: float) -> np.ndarray:
    """深度图 PNG（整数）→ float32，米。"""
    from PIL import Image

    with Image.open(io.BytesIO(fsio.read_bytes(path))) as image:
        array = np.array(image)
    if array.ndim != 2:
        raise ValueError(f"深度图不是单通道：{path.name} {array.shape}")
    divisor = 1.0 / unit_m
    if abs(divisor - round(divisor)) < 1e-9:
        # 毫米这类整数倍单位用除法，结果与 PNG ÷ 1000 逐位相同
        return array.astype(np.float32) / float(round(divisor))
    return array.astype(np.float32) * np.float32(unit_m)


def video_info(path: Path) -> dict:
    import av

    with fsio.open_ro(path) as raw, av.open(raw, mode="r") as container:
        stream = container.streams.video[0]
        frames = stream.frames
        if not frames:
            frames = sum(1 for packet in container.demux(stream) if packet.dts is not None)
        duration = (float(stream.duration * stream.time_base) if stream.duration is not None
                    else float(container.duration / av.time_base))
        rate = stream.base_rate or stream.average_rate
        return {
            "path": str(path), "size": path.stat().st_size, "frames": int(frames), "duration": duration,
            "fps": float(rate) if rate else 0.0, "height": stream.height, "width": stream.width,
            "codec": stream.codec.canonical_name, "pix_fmt": stream.pix_fmt,
            "has_audio": len(container.streams.audio) > 0,
        }


def probe_paths(episode_id: str, ref: ProprioRef | None, observation: Path, robot: RobotConfig,
                with_depth: bool = True) -> Probe:
    """给定已解析的 proprio 引用与观测目录，体检单个 episode（供批处理与流式模式共用）。"""
    probe = Probe(episode_id)
    if ref is None:
        probe.problems.append("缺少 proprio_stats.h5")
        return probe
    probe.proprio = ref.to_dict()
    try:
        vectors = load_vectors(ref, robot)
        probe.length = len(next(iter(vectors.values())))
    except FileNotFoundError:
        probe.problems.append("缺少 proprio_stats.h5")
        return probe
    except Exception as error:  # noqa: BLE001  损坏的 h5 会抛各种异常，但存储/NFS 权限或 I/O 异常必须原样抛出
        if fsio.is_infra_io_error(error):
            raise
        probe.problems.append(f"proprio_stats.h5：{error}")
        return probe
    if probe.length == 0:
        probe.problems.append("帧数为 0")
        return probe

    if with_depth and robot.depth is not None:
        try:
            files = depth_files(observation / robot.depth.dir, robot.depth, probe.length)
            probe.depth_shape = list(read_depth_m(files[0], robot.depth.unit_m).shape)
        except Exception as error:  # noqa: BLE001
            if fsio.is_infra_io_error(error):
                raise
            probe.problems.append(f"深度图：{error}")
    for video in robot.videos:
        path = observation / video.file
        try:
            info = video_info(path)
        except FileNotFoundError:
            probe.problems.append(f"缺少视频 {video.file}")
            continue
        except Exception as error:  # noqa: BLE001
            if fsio.is_infra_io_error(error):
                raise
            probe.problems.append(f"视频 {video.file} 打不开：{error}")
            continue
        probe.videos[video.name] = info
        if info["frames"] != probe.length:
            probe.problems.append(f"视频 {video.file} 有 {info['frames']} 帧，本体感知有 {probe.length} 帧")
        if abs(info["fps"] - robot.fps) > 1e-6:
            probe.problems.append(f"视频 {video.file} 帧率是 {info['fps']}，应为 {robot.fps}")
    return probe


def probe_episode(layout: Layout, task_id: str, episode_id: str, robot: RobotConfig,
                  with_depth: bool = True) -> Probe:
    return probe_paths(episode_id, layout.proprio_ref(task_id, episode_id),
                       layout.observation_dir(task_id, episode_id), robot, with_depth)


def decode_frames(path: Path, indices: list[int]) -> np.ndarray:
    """顺序解码视频，取出 indices（升序）对应的帧，返回 uint8 (n, 高, 宽, 3)。"""
    import av

    wanted = set(indices)
    frames = {}
    with fsio.open_ro(path) as raw, av.open(raw, mode="r") as container:
        stream = container.streams.video[0]
        stream.thread_type = "AUTO"
        # 限制单进程解码线程数，防止高核数主机多 worker 并发时 FFmpeg/glibc arena 膨胀触发 OOM
        stream.thread_count = 2
        for number, frame in enumerate(container.decode(stream)):
            if number in wanted:
                frames[number] = frame.to_ndarray(format="rgb24")
                if len(frames) == len(wanted):
                    break
    missing = wanted - frames.keys()
    if missing:
        raise ValueError(f"{path.name} 解码不到第 {min(missing)} 帧")
    return np.stack([frames[i] for i in indices])


def decode_resized_frames(path: Path, indices: list[int], size: tuple[int, int]) -> np.ndarray:
    """顺序解码指定帧并立即缩放到目标尺寸（宽, 高），返回 float32 (n, 高, 宽, 3)。

    供视觉静止门使用：逐帧缩放后即释放原分辨率 RGB24 帧，避免长静止段囤积数百张高清帧撑爆内存。
    """
    import av
    from PIL import Image

    wanted = set(indices)
    resized: dict[int, np.ndarray] = {}
    with fsio.open_ro(path) as raw, av.open(raw, mode="r") as container:
        stream = container.streams.video[0]
        stream.thread_type = "AUTO"
        stream.thread_count = 2
        for number, frame in enumerate(container.decode(stream)):
            if number in wanted:
                img = Image.fromarray(frame.to_ndarray(format="rgb24")).resize(size)
                resized[number] = np.asarray(img, dtype=np.float32)
                if len(resized) == len(wanted):
                    break
    missing = wanted - resized.keys()
    if missing:
        raise ValueError(f"{path.name} 解码不到第 {min(missing)} 帧")
    return np.stack([resized[i] for i in indices])
