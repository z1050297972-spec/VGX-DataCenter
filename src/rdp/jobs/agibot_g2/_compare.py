"""在受管解释器内核对表格原帧、视频保真约束和统计，不复跑有损编码。"""

import errno
import hashlib
import json
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from importlib import import_module
from pathlib import Path
from typing import Any

# 绿联 NAS NFSv3 冷 LOOKUP 偶发 EACCES/ESTALE 时的短暂退避序列（秒）；沙箱内独立于 rdp 模块。
_NFS_ERRNOS = frozenset({errno.EACCES, errno.ESTALE})
_NFS_RETRY_DELAYS = (0.05, 0.2, 0.5, 1.5, 3.5, 5.0)
_HASH_WORKERS = 8
_DECODE_WORKERS = 4
_DECODE_THREADS_PER_VIDEO = 2


def _refresh_dir(directory: Path) -> None:
    """先驱逐目录页缓存再 scandir+lstat，强制全页 NFSv3 READDIRPLUS 修正绿联 NAS 0o000 权限位。"""
    # 沙箱内独立运行不导入 rdp；先调用 POSIX_FADV_DONTNEED 避免目录 mtime 未变跳过 READDIRPLUS，
    # 再交替 scandir+lstat 避免大目录（>~340 项）后续分页在 Linux NFSv3 下退化为普通 READDIR。
    with suppress(OSError):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    with suppress(OSError), os.scandir(directory) as entries:
        for entry in entries:
            with suppress(OSError):
                entry.stat(follow_symlinks=False)


class StorageReadError(OSError):
    """重试耗尽的 NAS 读取错误，供独立适配器保留确切文件而非误报坏数据。"""


def retry_read[T](action: Callable[[], T], path: Path) -> T:
    """按独立工具的退避策略重试单次只读操作。

    Args:
        action: 可安全重复的文件读取操作，不包含清洗、写入或移交。
        path: 受管沙箱已授权的文件绝对路径，用于刷新父目录和错误诊断。

    Returns:
        首次成功读取的值；不缓存上一次读取或制造替代值。

    Raises:
        OSError: 非 EACCES/ESTALE 的 I/O 错误原样传播。
        StorageReadError: 持续遇到 EACCES 或 ESTALE 时保留 errno 与具体路径。
        ValueError: 内容不符之类的业务校验错误原样传播，不重试。
        AssertionError: 内部退避循环未产生读取结果或异常。

    Side Effects:
        仅在瞬时权限或句柄错误后只读枚举出错文件的直接父目录；不遍历整树、
        不复制数据、不改权限，也不增加解码并发或读缓冲。

    Time Semantics:
        正常读取无等待。失败轮次之间分别等待 0.05、0.2、0.5、1.5、3.5、5.0 秒，
        单次读取共至多七次尝试；阻塞读取和取消仍由既有受管子进程期限控制。
    """
    for attempt in range(len(_NFS_RETRY_DELAYS) + 1):
        try:
            return action()
        except OSError as error:
            if error.errno not in _NFS_ERRNOS:
                raise
            if attempt == len(_NFS_RETRY_DELAYS):
                # PyAV/PyArrow 等库不总是保留 filename；这里总能指出出错的已授权路径。
                raise StorageReadError(
                    error.errno, error.strerror or str(error), str(path)
                ) from error
            _refresh_dir(path.parent)
            time.sleep(_NFS_RETRY_DELAYS[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


def _read_bytes(path: Path) -> bytes:
    """带 NFSv3 权限刷新重试读取字节内容。"""
    return retry_read(path.read_bytes, path)


def _read_table(path: Path) -> Any:
    """带 NFSv3 权限刷新重试读取 parquet 表格。"""
    pq = import_module("pyarrow.parquet")
    return retry_read(lambda: pq.read_table(path), path)


def _hash(path: Path) -> bytes:
    """大视频按块读，不以容器时间或文件大小代替字节一致。"""

    def _digest() -> bytes:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").digest()

    return retry_read(_digest, path)


def _count_frames(path: Path) -> int:
    """开启受限多线程解码统计裁后视频真实帧数。"""
    av = import_module("av")

    def _decode() -> int:
        with av.open(str(path)) as actual:
            vstream = actual.streams.video[0]
            vstream.thread_type = "AUTO"
            vstream.thread_count = _DECODE_THREADS_PER_VIDEO
            return sum(1 for _ in actual.decode(vstream))

    return retry_read(_decode, path)


def _video(src: Path, dst: Path, kept: list[int], before: int) -> None:
    """未裁视频（含保留深度）核对原字节；有损 RGB 只核对实际可解码帧数。"""
    if len(kept) == before:
        st_a = retry_read(src.stat, src)
        st_b = retry_read(dst.stat, dst)
        if (st_a.st_dev, st_a.st_ino) == (st_b.st_dev, st_b.st_ino):
            return
        if st_a.st_size != st_b.st_size or _hash(src) != _hash(dst):
            raise ValueError("未裁视频字节不一致")
        return
    if _count_frames(dst) != len(kept):
        raise ValueError("裁后视频实际帧数与冻结计划不符")


def _verify_videos(items: list[tuple[Path, Path, list[int], int]]) -> None:
    """先预热目录再并发核对视频字节或裁后帧数，避免上十万文件串行阻塞。"""
    if not items:
        return
    parents = dict.fromkeys(p.parent for src, dst, _, _ in items for p in (src, dst))
    for parent in parents:
        _refresh_dir(parent)
    if len(items) <= 2:
        for src, dst, kept, before in items:
            _video(src, dst, kept, before)
        return
    with ThreadPoolExecutor(max_workers=min(_HASH_WORKERS, len(items))) as pool:
        futures = [pool.submit(_video, src, dst, kept, before) for src, dst, kept, before in items]
        for future in futures:
            future.result()


def _table(
    paths: tuple[Path, Path], plan: dict[str, Any], fps: int, offset: int, output_episode: int
) -> None:
    """除工具按契约重建的四个坐标列，其余所有列逐值和类型对照。"""
    np = import_module("numpy")
    a, b = (_read_table(p) for p in paths)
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
    text = _read_bytes(root / "meta" / name).decode()
    return [json.loads(s) for s in text.splitlines() if s.strip()]


def _histogram(path: Path) -> tuple[Any, int, int]:
    """用 3x256 整型直方图逐帧累计像素分布，数学等价于 float64/255 且省 8 倍内存。"""
    av = import_module("av")
    np = import_module("numpy")

    def _run() -> tuple[Any, int, int]:
        hist = np.zeros((3, 256), dtype=np.int64)
        pixels = frames = 0
        with av.open(str(path)) as stream:
            vstream = stream.streams.video[0]
            vstream.thread_type = "AUTO"
            vstream.thread_count = _DECODE_THREADS_PER_VIDEO
            for frame in stream.decode(vstream):
                flat = frame.to_ndarray(format="rgb24").reshape(-1, 3)
                for channel in range(3):
                    hist[channel] += np.bincount(flat[:, channel], minlength=256)
                pixels += len(flat)
                frames += 1
        return hist, pixels, frames

    return retry_read(_run, path)


def _image_stats(path: Path, fields: dict[str, Any]) -> dict[str, Any]:
    """按 LeRobot RGB [C,1,1] 的归一化通道统计，基于像素直方图精确计算一阶与二阶矩。"""
    np = import_module("numpy")
    hist, pixels, frames = _histogram(path)
    if not pixels or fields.keys() - {"min", "max", "mean", "std", "count"}:
        raise ValueError("无法核验视频统计字段")
    bins = np.arange(256, dtype=np.float64)
    nonzero = hist > 0
    lo = np.array([bins[nonzero[c]][0] / 255.0 for c in range(3)])
    hi = np.array([bins[nonzero[c]][-1] / 255.0 for c in range(3)])
    mean = (hist @ bins) / (pixels * 255.0)
    second = (hist @ (bins * bins)) / (pixels * 255.0 * 255.0)
    stats = {
        "min": lo,
        "max": hi,
        "mean": mean,
        "std": np.sqrt(np.maximum(0.0, second - mean**2)),
    }
    out: dict[str, Any] = {"count": [frames]}
    for name, old in fields.items():
        if name == "count":
            continue
        if np.shape(old) == (3, 1, 1):
            out[name] = stats[name].reshape(3, 1, 1).tolist()
        else:
            raise ValueError("无法识别视频统计维度")
    return out


def _compute_image_stats(
    tasks: list[tuple[int, str, Path, dict[str, Any]]],
) -> dict[tuple[int, str], dict[str, Any]]:
    """并发计算全部裁剪集的视频像素统计（PyAV 解码与 NumPy 直方图均释放 GIL）。"""
    if not tasks:
        return {}
    for parent in dict.fromkeys(path.parent for _, _, path, _ in tasks):
        _refresh_dir(parent)
    if len(tasks) <= 1:
        idx, key, path, fields = tasks[0]
        return {(idx, key): _image_stats(path, fields)}
    results: dict[tuple[int, str], dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(_DECODE_WORKERS, len(tasks))) as pool:
        futures = [
            ((idx, key), pool.submit(_image_stats, path, fields))
            for idx, key, path, fields in tasks
        ]
        for token, future in futures:
            results[token] = future.result()
    return results


def _stats(
    table_path: Path,
    plan: dict[str, Any],
    original: dict[str, Any],
    video_stats: dict[str, dict[str, Any]],
    saved: dict[str, Any] | None,
) -> dict[str, Any]:
    """重算表格统计；裁后视频像素统计只生成一次，复核时核对模态、字段和帧数。"""
    np = import_module("numpy")
    table = _read_table(table_path)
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
        elif key in video_stats:
            result[key] = video_stats[key]
        elif saved is not None and key in saved:
            observed = saved[key]
            if set(observed) != set(fields) | {"count"} or observed["count"] != [len(table)]:
                raise ValueError(f"裁后视频统计字段或计数不符：{key}")
            result[key] = observed
        else:
            raise ValueError(f"裁后统计没有对应模态：{key}（{table_path.name}）")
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


def _saved_stats(root: Path, episodes: int, repair: bool) -> list[dict[str, Any]] | None:
    """统计阶段不依赖工具旧统计；复核读取当前产物的全体统计行。"""
    if repair:
        return None
    rows = _rows(root, "episodes_stats.jsonl")
    if len(rows) != episodes:
        raise ValueError("产物统计集数不符")
    return rows


def _collect_repair_videos(
    plans: list[dict[str, Any]],
    inputs: list[dict[str, Any]],
    dst: Path,
    out: dict[str, Any],
    video_keys: tuple[str, ...],
) -> list[tuple[int, str, Path, dict[str, Any]]]:
    """筛出裁剪集中需要重算像素统计的视频任务。"""
    tasks: list[tuple[int, str, Path, dict[str, Any]]] = []
    for i, (plan, row) in enumerate(zip(plans, inputs, strict=True)):
        if len(plan["kept"]) == plan["before"]:
            continue
        args = {"episode_index": i, "episode_chunk": i // out["chunks_size"]}
        for key, fields in row["stats"].items():
            if key in video_keys and set(fields) != {"count"}:
                video = dst / out["video_path"].format(**args, video_key=key)
                tasks.append((i, key, video, fields))
    return tasks


def compare(body: dict[str, Any], *, repair: bool) -> None:
    """从真实映射检验每一集；只有修正阶段计算视频像素统计并原子落盘。"""
    src, dst = Path(body["source"]), Path(body["output"])
    _refresh_dir(src / "meta")
    _refresh_dir(dst / "meta")
    info, out = (json.loads(_read_bytes(p / "meta/info.json")) for p in (src, dst))
    plans = body["episodes"]
    for plan in plans:
        plan["kept"] = [frame for first, end in plan["ranges"] for frame in range(first, end)]
    prov = json.loads(_read_bytes(dst / "meta/cleaning_provenance.json"))
    if prov["source_subset"] != str(src) or info["features"] != out["features"]:
        raise ValueError("源子集身份或模态特征不符")
    if _rows(src, "tasks.jsonl") != _rows(dst, "tasks.jsonl"):
        raise ValueError("子集任务词表变化")
    _identity(src, dst, plans, info["features"])
    inputs = _rows(src, "episodes_stats.jsonl")
    saved = _saved_stats(dst, len(plans), repair)
    video_keys = tuple(k for k, f in info["features"].items() if f["dtype"] == "video")
    precomputed = _compute_image_stats(
        _collect_repair_videos(plans, inputs, dst, out, video_keys) if repair else []
    )
    offset = 0
    stats: list[dict[str, Any]] = []
    video_checks: list[tuple[Path, Path, list[int], int]] = []
    for i, (plan, mapped, row) in enumerate(zip(plans, prov["episodes"], inputs, strict=True)):
        kept, old = plan["kept"], plan["source_episode"]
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
        if saved is not None:
            _table(paths, plan, info["fps"], offset, i)
            for key in video_keys:
                video_checks.append(
                    (
                        src / info["video_path"].format(**args[0], video_key=key),
                        dst / out["video_path"].format(**args[1], video_key=key),
                        kept,
                        plan["before"],
                    )
                )
        offset += len(kept)
        observed = None if saved is None else saved[i]["stats"]
        ep_vstats = {k: precomputed[i, k] for k in video_keys if (i, k) in precomputed}
        stats.append(
            {"episode_index": i, "stats": _stats(paths[1], plan, row["stats"], ep_vstats, observed)}
        )
    _verify_videos(video_checks)
    if repair:
        target = dst / "meta/episodes_stats.jsonl"
        temporary = target.with_suffix(".tmp")
        temporary.write_text("".join(json.dumps(s, allow_nan=False) + "\n" for s in stats))
        temporary.replace(target)
    elif stats != saved:
        raise ValueError("产物统计与实际保留帧不符")
