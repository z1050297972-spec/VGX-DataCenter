"""在登记工具的只读沙箱解释器内对照实物；用原编码器复现有损输出的逐帧选择。"""

import hashlib
import json
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any


def _hash(path: Path) -> bytes:
    """大视频按块读，不以容器时间或文件大小代替字节一致。"""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _video(src: Path, dst: Path, kept: list[int], before: int, fps: int) -> None:
    """未裁直接核对原字节；裁剪按登记编码器重放，比较压缩视频流而非有损像素阈值。"""
    if len(kept) == before:
        if _hash(src) != _hash(dst):
            raise ValueError("未裁视频字节不一致")
        return
    av = import_module("av")
    trim = import_module("agibot2026.cleaning")._trim_video_by_kept_indices
    with TemporaryDirectory() as temporary:
        reference = Path(temporary) / "reference.mp4"
        if trim(src, reference, set(kept), fps) != len(kept):
            raise ValueError("源视频缺少冻结帧")
        with av.open(str(reference)) as expected, av.open(str(dst)) as actual:
            for a, b in zip(expected.decode(video=0), actual.decode(video=0), strict=True):
                if (
                    a.pts * a.time_base != b.pts * b.time_base
                    or not (a.to_ndarray() == b.to_ndarray()).all()
                ):
                    raise ValueError("视频原帧内容或时间顺序不符")


def _table(
    paths: tuple[Path, Path], plan: dict[str, Any], fps: int, offset: int, output_episode: int
) -> None:
    """除工具按契约重建的四个坐标列，其余所有列逐值和类型对照。"""
    pq = import_module("pyarrow.parquet")
    np = import_module("numpy")
    a, b = (pq.read_table(p) for p in paths)
    kept = plan["kept"]
    if a.schema != b.schema or len(a) != plan["before"] or len(b) != len(kept):
        raise ValueError("表结构或帧数不符")
    selected = a.take(kept)
    for key in b.column_names:
        if key not in ("index", "frame_index", "timestamp", "episode_index") and not selected[
            key
        ].equals(b[key]):
            raise ValueError(f"原帧内容或顺序不符：{key}")
    axis = np.arange(len(kept))
    for key, values in {
        "index": axis + offset,
        "episode_index": np.full(len(kept), output_episode),
        "frame_index": axis,
        "timestamp": (axis / fps).astype(np.float32)
        if len(kept) != len(a)
        else selected["timestamp"].to_numpy(),
    }.items():
        if not np.array_equal(b[key].to_numpy(), values):
            raise ValueError(f"产物坐标错误：{key}")


def _rows(root: Path, name: str) -> list[dict[str, Any]]:
    """只读取当前子集的标准逐集元数据。"""
    return [json.loads(s) for s in (root / "meta" / name).read_text().splitlines() if s.strip()]


def _image_stats(path: Path, fields: dict[str, Any]) -> dict[str, Any]:
    """按 LeRobot RGB [C,1,1] 的归一化通道统计，逐帧累计一阶和二阶矩。"""
    av = import_module("av")
    np = import_module("numpy")
    lo, hi = np.ones(3), np.zeros(3)
    total, squares = np.zeros(3), np.zeros(3)
    pixels = frames = 0
    with av.open(str(path)) as stream:
        for frame in stream.decode(video=0):
            values = frame.to_ndarray(format="rgb24").reshape(-1, 3).astype(np.float64) / 255
            lo = np.minimum(lo, values.min(axis=0))
            hi = np.maximum(hi, values.max(axis=0))
            total += values.sum(axis=0)
            squares += np.square(values).sum(axis=0)
            pixels += len(values)
            frames += 1
    if not pixels or fields.keys() - {"min", "max", "mean", "std", "count"}:
        raise ValueError("无法核验视频统计字段")
    mean = total / pixels
    stats = {
        "min": lo,
        "max": hi,
        "mean": mean,
        "std": np.sqrt(np.maximum(0, squares / pixels - mean**2)),
    }
    out: dict[str, Any] = {}
    for name, old in fields.items():
        if name == "count":
            out[name] = [frames]
        elif np.shape(old) == (3, 1, 1):
            out[name] = stats[name].reshape(3, 1, 1).tolist()
        else:
            raise ValueError("无法识别视频统计维度")
    return out


def _stats(
    root: Path,
    paths: tuple[Path, Path],
    plan: dict[str, Any],
    original: dict[str, Any],
    video_paths: dict[str, Path],
) -> dict[str, Any]:
    """只修正来源已有统计；视频非平凡统计不能由陈旧数字冒充。"""
    pq = import_module("pyarrow.parquet")
    np = import_module("numpy")
    table = pq.read_table(paths[1])
    result: dict[str, Any] = {}
    for key, fields in original.items():
        if key in table.column_names:
            arr = np.asarray(table[key].to_pylist(), dtype=np.float64).reshape(len(table), -1)
            values = {
                name: getattr(np, name)(arr, axis=0).tolist()
                for name in ("min", "max", "mean", "std")
            }
            values["count"] = [len(table)]
            if fields.keys() - values.keys() and plan["before"] != len(table):
                raise ValueError(f"无法安全更新统计：{key}")
            result[key] = {**fields, **values}
        elif plan["before"] == len(table):
            result[key] = fields
        elif set(fields) == {"count"}:
            result[key] = {"count": [len(table)]}
        elif key in video_paths:
            result[key] = _image_stats(video_paths[key], fields)
        else:
            raise ValueError(f"裁后统计没有对应模态：{root.name}/{key}")
    return result


def _identity(src: Path, dst: Path, plans: list[dict[str, Any]], features: dict[str, Any]) -> None:
    """不同模态有相同帧数时仍核验真实视频集合及每集元数据。"""
    source = _rows(src, "episodes.jsonl")
    saved = _rows(dst, "episodes.jsonl")
    for index, (old, new, plan) in enumerate(zip(source, saved, plans, strict=True)):
        if (
            new != {**old, "episode_index": index, "length": len(plan["kept"])}
            or old["episode_index"] != plan["source_episode"]
        ):
            raise ValueError("原集或每集任务映射变化")
    cameras = {key for key, f in features.items() if f["dtype"] == "video"}
    if {file.parent.name for file in (dst / "videos").rglob("*.mp4")} != cameras:
        raise ValueError("视频通道集合变化")
    annotation = "meta/annotations.json"
    if (src / annotation).exists() and _hash(src / annotation) != _hash(dst / annotation):
        raise ValueError("附加标注字典变化")


def compare(body: dict[str, Any], *, repair: bool) -> None:
    """从真实映射检验每一集，只有修正阶段能原子更新新产物的统计。"""
    src, dst = Path(body["source"]), Path(body["output"])
    info, out = (json.loads((p / "meta/info.json").read_bytes()) for p in (src, dst))
    plans = body["episodes"]
    for plan in plans:
        plan["kept"] = [frame for first, end in plan["ranges"] for frame in range(first, end)]
    prov = json.loads((dst / "meta/cleaning_provenance.json").read_bytes())
    if prov["source_subset"] != str(src) or info["features"] != out["features"]:
        raise ValueError("源子集身份或模态特征不符")
    if _rows(src, "tasks.jsonl") != _rows(dst, "tasks.jsonl"):
        raise ValueError("子集任务词表变化")
    _identity(src, dst, plans, info["features"])
    offset = 0
    stats: list[dict[str, Any]] = []
    inputs = _rows(src, "episodes_stats.jsonl")
    for i, (plan, mapped, row) in enumerate(zip(plans, prov["episodes"], inputs, strict=True)):
        kept = plan["kept"]
        old = plan["source_episode"]
        if row["episode_index"] != old or (old, i, len(kept), plan["before"]) != (
            mapped["source_episode_index"],
            mapped["output_episode_index"],
            mapped["output_frames"],
            mapped["source_frames"],
        ):
            raise ValueError("原集身份或范围不符")
        args = [{"episode_index": n, "episode_chunk": n // info["chunks_size"]} for n in (old, i)]
        paths = (
            src / info["data_path"].format(**args[0]),
            dst / out["data_path"].format(**args[1]),
        )
        _table(paths, plan, info["fps"], offset, i)
        offset += len(kept)
        video_paths = {
            key: dst / out["video_path"].format(**args[1], video_key=key)
            for key, feature in info["features"].items()
            if feature["dtype"] == "video"
        }
        for key, video in video_paths.items():
            if not repair:
                _video(
                    src / info["video_path"].format(**args[0], video_key=key),
                    video,
                    kept,
                    plan["before"],
                    info["fps"],
                )
        stats.append(
            {"episode_index": i, "stats": _stats(src, paths, plan, row["stats"], video_paths)}
        )
    if repair:
        target = dst / "meta/episodes_stats.jsonl"
        temporary = target.with_suffix(".tmp")
        temporary.write_text("".join(json.dumps(s, allow_nan=False) + "\n" for s in stats))
        temporary.replace(target)
    elif stats != _rows(dst, "episodes_stats.jsonl"):
        raise ValueError("产物统计与实际保留帧不符")
