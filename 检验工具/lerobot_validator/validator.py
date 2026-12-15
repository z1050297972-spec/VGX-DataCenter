"""LeRobot v2/v3 单子集 12 项校验。PyArrow、PyAV 负责解析，按集同步两个行流核对跨文件约束。

只对 data 和 episodes 按分片编号排序，其他目录逐项处理。内存中仅保留当前目录、
Arrow 批次、任务编号及文本有效性和当集状态，不缓存视频、整张帧表或全库 episode 元数据。
"""

import argparse
import errno
import json
import math
import os
import re
import stat
import sys
import traceback
from collections import Counter, defaultdict
from pathlib import Path
from string import Formatter
from tempfile import NamedTemporaryFile

import av
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

# 每批最多 1024 行，控制嵌入图像列的瞬时内存。每项展示前三例，计数不截断。
BATCH_ROWS = 1024
EXAMPLES = 3
# LeRobot v2 默认每个 chunk 的集数，v3 从各集元数据读分片坐标。
V2_CHUNK_SIZE = 1000
V2_DATA = "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet"
V3_DATA = "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
V2_VIDEO = "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4"
V3_VIDEO = "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"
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
COLUMNS = ("episode_index", "frame_index", "index", "task_index", "timestamp")


def scalar(value):
    """兼容 LeRobot 以单元素数组存储的标量。"""
    return value[0] if isinstance(value, list) and len(value) == 1 else value


def integer(value):
    value = scalar(value)
    return value if type(value) is int else None


def contains_null(value):
    """递归检查列表或字典内部是否包含 null 元素。"""
    if value is None:
        return True
    if isinstance(value, list):
        return any(contains_null(item) for item in value)
    if isinstance(value, dict):
        return any(contains_null(item) for item in value.values())
    return False


def parse_rate_tol(raw):
    """校验并转换 --rate-tol，仅接受有限非负浮点数。"""
    if isinstance(raw, bool):
        raise TypeError(f"--rate-tol 须为有限非负浮点数，实际为布尔值 {raw!r}")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"--rate-tol 须为有限非负浮点数，实际为 {raw!r}") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"--rate-tol 须为有限非负浮点数，实际为 {raw!r}")
    return 0.0 if value == 0.0 else value


def open_readonly(path, flags):
    """避免只读扫描更新访问时间，非属主没有 O_NOATIME 权限时按普通只读打开。"""
    flags |= os.O_NOFOLLOW
    try:
        return os.open(path, flags | os.O_NOATIME)
    except PermissionError as exc:
        if exc.errno != errno.EPERM:  # EPERM 表示无法请求 O_NOATIME，EACCES 仍上报。
            raise
        return os.open(path, flags)


def shard_order(entry):
    """按数字排列，防止 chunk-1000 排到 chunk-101 之前。"""
    return [int(s) if s.isdecimal() else s for s in re.split(r"(\d+)", entry.name)]


def declared_video_pattern(template, cameras):
    """只匹配 info.json 声明的相对路径，不按文件名猜测视频用途。"""
    if not isinstance(template, str) or not template:
        return None
    keys = [re.escape(cam["key"]) for cam in cameras if cam["dtype"] == "video"]
    key_pattern = "|".join(keys) if keys else "[^/]+"
    camera_field = f"(?P<video_key>{key_pattern})"
    parts = []
    try:
        for literal, field, _, _ in Formatter().parse(Path(template).as_posix()):
            parts.append(re.escape(literal))
            if field == "video_key":
                parts.append(camera_field)
                camera_field = "(?P=video_key)"
            elif field in ("episode_chunk", "episode_index", "chunk_index", "file_index"):
                parts.append(r"[0-9]+")
            elif field is not None:
                return None
    except ValueError:
        return None
    return re.compile("".join(parts))


class ValidatorArgumentParser(argparse.ArgumentParser):
    """将 CLI 参数解析失败统一抛出 ValueError，便于打印阶段与堆栈。"""

    def error(self, message):
        raise ValueError(message)


class Validation:
    def __init__(self, root, rate_tol, *, stage_ctx=None):
        self.root = root
        self.rate_tol = parse_rate_tol(rate_tol)
        self._stage_ctx = stage_ctx if stage_ctx is not None else {}
        self.errors = Counter()
        self.samples = defaultdict(list)
        self.counts = Counter()
        self.info = {}
        self.info_ok = False
        self.fps = None
        self.video_pattern = None
        self.video_counts = Counter()
        self.camera_counts = defaultdict(Counter)
        self.mismatches = []
        self.undeclared = []
        self.v3 = False
        self.task_has_text: dict[int, bool] = {}
        self.schema = None
        self.widths = {}
        self.core = set()
        self.data_damaged = False
        self.episodes_damaged = False
        self.tasks_damaged = False
        self.videos_damaged = False
        self.missing_timestamp = False

    def _set_stage(self, stage, target):
        self._stage_ctx["stage"] = stage
        self._stage_ctx["target"] = str(target)

    def issue(self, number, location, reason):
        self.errors[number] += 1
        if len(self.samples[number]) < EXAMPLES:
            self.samples[number].append(f"{location} · {reason}"[:512])

    def _infer_v3_layout(self):
        return (self.root / "meta/episodes").is_dir() or (
            self.root / "meta/tasks.parquet"
        ).is_file()

    def _record_walk_error(self, target_path, exc):
        self.issue(2, target_path, exc)
        self.issue(3, target_path, f"目录或文件不可读，无法确认完整性：{exc}")
        if target_path == Path("data") or target_path.is_relative_to("data"):
            self.data_damaged = True
        elif target_path == Path("meta/episodes") or target_path.is_relative_to("meta/episodes"):
            self.episodes_damaged = True
        elif target_path == Path("videos") or target_path.is_relative_to("videos"):
            self.videos_damaged = True

    def walk(self, folder=Path("."), *, ordered=False):
        """一次遍历检查残留与权限。数据和集表留到两个生成器同步读取，目录软链不跟随。"""
        self._set_stage("遍历目录", self.root / folder)
        try:
            fd = open_readonly(self.root / folder, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            if folder == Path("."):
                raise
            self._record_walk_error(folder, exc)
            return
        try:
            with os.scandir(fd) as entries:
                for entry in sorted(entries, key=shard_order) if ordered else entries:
                    path = folder / entry.name
                    name = entry.name.lower()
                    if (
                        name.endswith(
                            (
                                ".tmp",
                                ".part",
                                ".aria2",
                                ".swp",
                                ".rsync-partial",
                                ".incomplete",
                                ".partial",
                            )
                        )
                        or name == ".rdp-dl-verified.json"
                    ):
                        self.issue(2, path, "存在传输或编辑残留")
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(st.st_mode):
                            if path in (Path("data"), Path("meta/episodes")):
                                self.core.add(str(path))
                            else:
                                yield from self.walk(path, ordered=ordered)
                        elif not stat.S_ISREG(st.st_mode):
                            self.issue(2, path, "无法按普通文件只读访问，未跟随软链")
                        else:
                            if not st.st_size:
                                self.issue(2, path, "空文件，0 字节")
                            if not os.access(entry.name, os.R_OK, dir_fd=fd):
                                self.issue(2, path, "无读取权限")
                            yield path
                    except OSError as exc:
                        self._record_walk_error(path, exc)
        except OSError as exc:
            self._record_walk_error(folder, exc)
        finally:
            os.close(fd)

    def load_info(self):
        path = self.root / "meta/info.json"
        self._set_stage("加载 meta/info.json", path)
        try:
            if self.root.is_symlink() or path.parent.is_symlink() or not path.is_file():
                raise ValueError("缺少可读取的 meta/info.json 或目录为软链")
            with open(path, "rb", opener=open_readonly) as stream:
                info = json.load(stream)
            if not isinstance(info, dict):
                raise TypeError("期望 JSON 对象")
            self.info = info
            self.info_ok = True
        except (OSError, ValueError, TypeError) as exc:
            self.info_ok = False
            self.v3 = self._infer_v3_layout()
            self.issue(1, "meta/info.json", exc)
            for check_no, reason in (
                (4, "前置 meta/info.json 缺失或不可读，无法核对 total_episodes/total_frames"),
                (6, "前置 meta/info.json 缺失或不可读，无法核对分片路径模板与布局"),
                (9, "前置 meta/info.json 缺失或不可读，无法核对 splits 划分区间"),
                (11, "前置 meta/info.json 缺失或不可读，无法获取 fps 基准"),
                (12, "前置 meta/info.json 缺失或不可读，无法检查 observation/action 特征的 names"),
            ):
                self.issue(check_no, "meta/info.json", reason)
            return
        version = str(info.get("codebase_version", "")).strip().lstrip("vV")
        if version.startswith("3."):
            self.v3 = True
        elif version.startswith("2."):
            self.v3 = False
        else:
            self.issue(1, "meta/info.json", f"无法确定 v2/v3 布局，codebase_version={version!r}")
            self.v3 = self._infer_v3_layout()
        fps = info.get("fps")
        if type(fps) in (int, float) and fps > 0 and math.isfinite(fps):
            self.fps = fps
        else:
            self.issue(11, "meta/info.json", f"无法计算 1/fps，fps={fps!r}")
        splits = info.get("splits")
        if not isinstance(splits, dict) or not splits:
            self.issue(9, "meta/info.json", f"splits={splits!r}，缺少区间")
            return
        total = integer(info.get("total_episodes"))
        for key, value in splits.items():
            match = re.fullmatch(r"(\d+):(\d+)", str(value))
            if not match or total is None or not 0 <= int(match[1]) <= int(match[2]) <= total:
                self.issue(
                    9, f"meta/info.json splits.{key}", f"{value!r} 不符合 0 ≤ 起点 ≤ 终点 ≤ {total}"
                )

    def check_feature_names(self):
        """第 12 项：检查 features 中键名含 observation 或 action 条目的 names 是否完整有效。"""
        if not self.info_ok:
            return
        self._set_stage("检查特征 names", self.root / "meta/info.json")
        raw_features = self.info.get("features")
        if not isinstance(raw_features, dict):
            self.issue(
                12,
                "meta/info.json",
                "缺少有效的 features 映射，无法检查 observation/action 特征的 names",
            )
            return
        for key, feat in raw_features.items():
            if "observation" not in key and "action" not in key:
                continue
            where = f"meta/info.json features.{key}"
            if not isinstance(feat, dict):
                self.issue(12, where, f"feature {key} 定义不是对象，无法检查 names")
                continue
            if "names" not in feat:
                self.issue(12, where, f"feature {key} 缺少 names 键")
                continue
            names = feat["names"]
            if names is None:
                self.issue(12, where, f"feature {key} 的 names 为 null")
            elif not isinstance(names, (list, dict)):
                self.issue(
                    12,
                    where,
                    f"feature {key} 的 names 类型应为列表或字典，实际为 {type(names).__name__}",
                )
            elif contains_null(names):
                self.issue(12, where, f"feature {key} 的 names 内部包含 null")

    def batches(self, path):
        """解码所有列，包括辅助分片和最后一个行组，不根据 footer 推断文件完整。"""
        self._set_stage("读取 Parquet", self.root / path)
        self.counts["parquet"] += 1
        try:
            with open(self.root / path, "rb", opener=open_readonly) as stream:
                parquet = pq.ParquetFile(stream, page_checksum_verification=True)
                if path.parts[0] == "data":
                    schema = {f.name: f.type for f in parquet.schema_arrow}
                    if self.schema is None:
                        self.schema = schema
                    if schema != self.schema or len(schema) != len(parquet.schema_arrow):
                        self.issue(8, path, f"列名或类型不一致，实际 {schema}，首片 {self.schema}")
                yield from parquet.iter_batches(batch_size=BATCH_ROWS)
        except (pa.ArrowException, OSError, ValueError) as exc:
            if path.parts[0] == "data":
                self.data_damaged = True
            elif path.parent == Path("meta") and path.name == "tasks.parquet":
                self.tasks_damaged = True
            elif path.is_relative_to("meta/episodes"):
                self.episodes_damaged = True
            self.issue(3, path, f"Parquet 解析失败，{exc}")

    def video(self, path):
        """每个 MP4 只打开一次，读完全部视频流。不能以包数或文件头推断实际帧数。"""
        self._set_stage("解码视频", self.root / path)
        self.counts["mp4"] += 1
        match = self.video_pattern.fullmatch(path.as_posix()) if self.video_pattern else None
        camera = match.groupdict().get("video_key") if match else None
        data_stream = path.parts[0] == "videos" or match is not None
        if data_stream:
            self.core.add("videos")
        try:
            with (
                open(self.root / path, "rb", opener=open_readonly) as stream,
                av.open(stream, format="mp4") as movie,
            ):
                tracks = list(movie.streams.video)
                if not tracks:
                    raise ValueError("无视频流")
                # 先保存容器声明值。demux 末尾的空包也必须交给解码器，才能取出延迟输出的 B 帧。
                declared = {track.index: track.frames for track in tracks}
                decoded = Counter()
                damage = None
                try:
                    for packet in movie.demux():
                        if packet.is_corrupt:
                            damage = f"损坏数据包，位置 {packet.pos}"
                            continue
                        if packet.stream.type != "video":
                            continue
                        for frame in packet.decode():
                            if frame.is_corrupt:
                                damage = f"解码帧损坏，流 {packet.stream.index}"
                            else:
                                decoded[packet.stream.index] += 1
                except av.error.FFmpegError as exc:
                    # 即使在中途遇到损坏，也保留截至出错位置已解码的数量。
                    damage = str(exc)

                for track in tracks:
                    actual = decoded[track.index]
                    expected = declared[track.index]
                    self.record_video_counts(camera, expected, actual)
                    if not expected and len(self.undeclared) < EXAMPLES:
                        self.undeclared.append(
                            {
                                "path": path.as_posix(),
                                "stream_index": track.index,
                                "declared_frames": None,
                                "decoded_frames": actual,
                            }
                        )
                    if expected and actual != expected:
                        self.video_counts["mismatched_streams"] += 1
                        if len(self.mismatches) < EXAMPLES:
                            self.mismatches.append(
                                {
                                    "path": path.as_posix(),
                                    "stream_index": track.index,
                                    "declared_frames": expected,
                                    "decoded_frames": actual,
                                }
                            )
                        self.issue(
                            3,
                            path,
                            f"流 {track.index} 实际解码 {actual} 帧，文件声明 {expected} 帧",
                        )
                    elif not actual or damage is not None:
                        self.issue(
                            3, path, f"流 {track.index} 已解码 {actual} 帧，{damage or '无可读帧'}"
                        )
                    else:
                        if data_stream:
                            self.check_video_rate(path, track)
                        continue
                    if data_stream:
                        self.issue(
                            11,
                            path,
                            f"前置视频流 {track.index} 损坏或帧数异常，无法完整核对视频帧率",
                        )
        except (av.error.FFmpegError, OSError, ValueError) as exc:
            if data_stream:
                self.issue(11, path, f"前置视频流损坏或不可读，无法核对视频帧率（{exc}）")
            self.issue(3, path, f"MP4 解析失败，{exc}")

    def check_video_rate(self, path, track):
        """仅数据集实际视频流参与第 11 项，辅助视频只做第 3 项。"""
        rate = track.average_rate or track.guessed_rate
        if self.fps and (
            not rate or not math.isclose(float(rate), self.fps, rel_tol=self.rate_tol)
        ):
            self.issue(11, path, f"视频流 {track.index} 帧率 {rate}，声明 {self.fps} fps")

    def record_video_counts(self, camera, expected, actual):
        """逐流核对与按相机汇总分开，防止某个文件的富余帧抵消另一个文件的缺帧。"""
        totals = [self.video_counts]
        if camera is not None:
            totals.append(self.camera_counts[camera])
        for counts in totals:
            counts["decoded_frames"] += actual
            if expected:
                counts["declared_frames"] += expected
                counts["compared_streams"] += 1
            else:
                # 分段 MP4 的帧数未声明时 PyAV 返回 0，不能当作文件声明了零帧。
                counts["undeclared_streams"] += 1

    def video_summary(self):
        """富余帧是相机实际解码总数减去数据表行数的正差，仅说明，不判定引用关系。"""
        summary = {
            "compared_streams": 0,
            "undeclared_streams": 0,
            "mismatched_streams": 0,
            "declared_frames": 0,
            "decoded_frames": 0,
            **self.video_counts,
            "mismatches": self.mismatches,
            "undeclared_examples": self.undeclared,
            "cameras": {},
        }
        notes = []
        data_complete = "data_parquet" in self.core and not self.data_damaged
        for camera, counts in sorted(self.camera_counts.items()):
            row = dict(counts)
            if counts["undeclared_streams"]:
                row["declared_frames"] = None
            # 数据表读全后即可记录差值，其他相机损坏不影响这一项说明。
            if data_complete:
                difference = counts["decoded_frames"] - self.counts["frames"]
                row["difference_from_data"] = difference
                if difference > 0:
                    notes.append(f"{camera} 比数据表富余 {difference} 帧（仅记录）")
            summary["cameras"][camera] = row
        if summary["undeclared_streams"]:
            # 部分分片没有声明值时，已知的局部和不能当作全部文件的声明总数。
            summary["declared_frames"] = None
            notes.insert(0, f"{summary['undeclared_streams']} 路视频未声明帧数，仅记录实际解码帧数")
        return summary, notes

    def metadata(self, path):
        """JSONL 按行读取，Parquet 按批次读取。任务文本可以是具名或匿名字符串索引。"""
        if path.suffix.lower() == ".parquet":
            for batch in self.batches(path):
                # 所有列已经由 Arrow 解码，只将核对所需的字段转为 Python 对象。
                if path == Path("meta/tasks.parquet"):
                    names = batch.schema.names
                    known = ("task", "__index_level_0__", "task_description", "instruction")
                    key = next((k for k in known if k in names), None)
                    if key is None:
                        key = next(
                            (
                                f.name
                                for f in batch.schema
                                if f.name != "task_index"
                                and (pa.types.is_string(f.type) or pa.types.is_large_string(f.type))
                            ),
                            None,
                        )
                    fields = [name for name in (key, "task_index") if name in names]
                    for row in batch.select(fields).to_pylist():
                        yield {**row, "task": row.get(key)}
                else:
                    fields = (
                        "episode_index",
                        "length",
                        "dataset_from_index",
                        "dataset_to_index",
                        "data/chunk_index",
                        "data/file_index",
                        "meta/episodes/chunk_index",
                        "meta/episodes/file_index",
                    )
                    selected = [key for key in fields if key in batch.schema.names]
                    if not selected:
                        self.episodes_damaged = True
                        self.issue(1, path, "分片缺少集元数据")
                        continue
                    yield from batch.select(selected).to_pylist()
        else:
            self._set_stage("读取 JSONL 元数据", self.root / path)
            try:
                with open(
                    self.root / path, "r", encoding="utf-8-sig", opener=open_readonly
                ) as stream:
                    for line_no, line in enumerate(stream, 1):
                        if not line.strip():
                            continue
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise TypeError(f"第 {line_no} 行应为 JSON 对象")
                        yield row
            except (OSError, ValueError, TypeError) as exc:
                if path.name == "tasks.jsonl":
                    self.tasks_damaged = True
                else:
                    self.episodes_damaged = True
                self.issue(1, path, f"元数据读取失败，{exc}")

    def read_tasks(self, path):
        """任务表只读一遍，仅记录编号和文本有效性。未被帧引用的占位行不影响第 7 项。"""
        for pos, row in enumerate(self.metadata(path)):
            idx = integer(row.get("task_index", pos))
            if idx is not None and idx >= 0:
                text = row.get("task")
                self.task_has_text[idx] = isinstance(text, str) and bool(text.strip())

    def files(self, folder):
        if folder not in self.core:
            return
        for path in self.walk(Path(folder), ordered=True):
            if path.suffix.lower() == ".parquet":
                yield path
            elif path.suffix.lower() == ".mp4":
                self.video(path)

    def episodes(self):
        paths = (
            self.files("meta/episodes")
            if self.v3
            else [Path("meta/episodes.jsonl")]
            if "meta/episodes.jsonl" in self.core
            else []
        )
        for path in paths:
            self.core.add("episodes")
            for pos, row in enumerate(self.metadata(path)):
                location = f"{path} 行 {pos}"
                if self.v3 and (
                    "meta/episodes/chunk_index" in row or "meta/episodes/file_index" in row
                ):
                    chunk = integer(row.get("meta/episodes/chunk_index"))
                    file = integer(row.get("meta/episodes/file_index"))
                    if (
                        chunk is None
                        or file is None
                        or path != Path(f"meta/episodes/chunk-{chunk:03d}/file-{file:03d}.parquet")
                    ):
                        self.issue(6, location, f"meta/episodes 分片坐标为 ({chunk}, {file})")
                idx = integer(row.get("episode_index"))
                expected = self.counts["meta_episodes"]
                if idx != expected:
                    self.issue(5, location, f"episode_index={idx}，期望 {expected}")
                self.counts["meta_episodes"] += 1
                length = integer(row.get("length"))
                if length is None or length < 0:
                    self.issue(4, location, f"length={row.get('length')!r}")
                else:
                    self.counts["meta_frames"] += length
                yield row, location

    def check_span(self, row, location, path, episode, start, stop):
        if integer(row.get("length")) != stop - start:
            self.issue(
                4, location, f"集 {episode} length={row.get('length')}，实际 {stop - start} 帧"
            )
        if self.v3 or "dataset_from_index" in row or "dataset_to_index" in row:
            span = (integer(row.get("dataset_from_index")), integer(row.get("dataset_to_index")))
            if span != (start, stop):
                self.issue(
                    6,
                    location,
                    f"集 {episode} dataset_from/to_index={span}，实际 [{start}, {stop})",
                )
        try:
            fields = {"episode_index": episode}
            if not self.v3:
                size = integer(self.info.get("chunks_size", V2_CHUNK_SIZE))
                fields["episode_chunk"] = episode // size
            if self.v3:
                for key in ("chunk_index", "file_index"):
                    coord = integer(row.get(f"data/{key}"))
                    if coord is None or coord < 0:
                        raise ValueError(f"data/{key}={row.get('data/' + key)!r}")
                    fields[key] = coord
            pattern = self.info.get("data_path") or (V3_DATA if self.v3 else V2_DATA)
            expected = str(pattern).format_map(fields)
            if Path(expected) != path:
                self.issue(6, location, f"集 {episode} 指向 {expected}，实际 {path}")
        except (
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            ZeroDivisionError,
            AttributeError,
        ) as exc:
            self.issue(6, location, f"集 {episode} 无法定位分片，{exc}")

    def column(self, array, name, location):
        """用 Arrow 内核检查嵌套空值与维度，无需将图像或向量展开为 Python 行。"""
        if array.null_count:
            self.issue(8, location, f"{name} 有 {array.null_count} 个 null")
        dtype = array.type
        if (
            pa.types.is_list(dtype)
            or pa.types.is_large_list(dtype)
            or pa.types.is_fixed_size_list(dtype)
        ):
            edges = pc.min_max(pc.list_value_length(array)).as_py()
            width = self.widths.setdefault(name, edges["min"])
            if edges["min"] != width or edges["max"] != width:
                self.issue(8, location, f"{name} 长度范围 {edges}，期望 {width}")
            self.column(pc.list_flatten(array), name + "[]", location)
        elif pa.types.is_struct(dtype):
            for field in dtype:
                self.column(array.field(field.name), f"{name}.{field.name}", location)

    def frames(self):
        for path in self.files("data"):
            self.core.add("data_parquet")
            offset = 0
            for batch in self.batches(path):
                self._set_stage("检查帧批次", self.root / path)
                location = f"{path} 行 {offset}..{offset + batch.num_rows - 1}"
                for name, array in zip(batch.schema.names, batch.columns):
                    self.column(array, name, location)
                columns = []
                for key in COLUMNS:
                    i = batch.schema.get_field_index(key)
                    columns.append(
                        batch.column(i).to_pylist() if i >= 0 else [None] * batch.num_rows
                    )
                stamp_idx = batch.schema.get_field_index("timestamp")
                if stamp_idx < 0:
                    self.missing_timestamp = True
                stamp_type = batch.schema.field("timestamp").type if stamp_idx >= 0 else None
                if stamp_type is not None and hasattr(stamp_type, "value_type"):
                    stamp_type = stamp_type.value_type
                for pos, values in enumerate(zip(*columns), offset):
                    yield path, pos, values, stamp_type == pa.float32()
                offset += batch.num_rows

    def compare(self):
        # 不能在分片或批次边界重置当集状态，否则会漏掉交错和跨批次的时间跳变。
        metadata = self.episodes()
        episode = previous = None
        start = 0
        current = None
        first_path = None
        for path, pos, values, single_precision in self.frames():
            idx, frame, index, task, stamp = map(scalar, values)
            n = self.counts["frames"]
            where = f"{path} 行 {pos} 集 {idx}"
            if n == 0 or integer(idx) is None or idx != episode:
                if current is not None:
                    self.check_span(*current, first_path, episode, start, n)
                current = next(metadata, None)
                if integer(idx) != self.counts["episodes"]:
                    self.issue(5, where, f"episode_index={idx}，期望 {self.counts['episodes']}")
                episode = idx
                first_path = path
                start = n
                previous = None
                self.counts["episodes"] += 1
            if path != first_path or integer(frame) != n - start or integer(index) != n:
                self.issue(
                    6,
                    where,
                    f"frame_index={frame}，index={index}，期望 {n - start}、{n}，首片 {first_path}",
                )
            has_text = self.task_has_text.get(integer(task))
            if not has_text:
                reason = "任务编号不存在" if has_text is None else "任务文本为空或无效"
                self.issue(7, where, f"task_index={task}，{reason}")
            if type(stamp) not in (int, float) or not math.isfinite(stamp):
                self.issue(10, where, f"timestamp={stamp!r}，无法比较")
                previous = None
            else:
                if previous is not None:
                    delta = stamp - previous
                    if delta <= 0:
                        self.issue(10, where, f"timestamp 从 {previous} 到 {stamp} 未递增")
                    elif self.fps:
                        # float32 的相邻差分会放大长集末尾的舍入误差，按两端时间量级计算一个 ULP。
                        scale = max(abs(stamp), abs(previous))
                        tolerance = (
                            2.0 ** (math.frexp(scale)[1] - 24)
                            if single_precision
                            else math.ulp(scale)
                        )
                        if not math.isclose(
                            delta, 1 / self.fps, rel_tol=self.rate_tol, abs_tol=tolerance
                        ):
                            self.issue(
                                11, where, f"步长 {delta:.9g} 秒，期望 {1 / self.fps:.9g} 秒"
                            )
                previous = stamp
            self.counts["frames"] += 1
        if current is not None:
            self.check_span(*current, first_path, episode, start, self.counts["frames"])
        for _ in metadata:
            pass
        for key in ("episodes", "frames"):
            actual = self.counts[key]
            meta = self.counts["meta_" + key]
            declared = integer(self.info.get("total_" + key))
            if declared != meta or meta != actual:
                self.issue(
                    4,
                    "meta/info.json",
                    f"total_{key}={declared}，episodes 表 {meta}，data 实际 {actual}",
                )

    def _record_upstream_warnings(self, task_file, expects_video):
        """为因前置核心数据缺失或损坏而受影响的关联项补齐明确告警原因，永不跳过或标为 incomplete。"""
        ep_label = "meta/episodes/*.parquet" if self.v3 else "meta/episodes.jsonl"
        if "episodes" not in self.core or self.episodes_damaged:
            if "episodes" not in self.core:
                self.issue(1, ep_label, "缺少核心文件")
            for check_no, reason in (
                (4, f"前置 {ep_label} 缺失或损坏，无法完整核对总集数与总帧数"),
                (5, f"前置 {ep_label} 缺失或损坏，无法完整核对集编号与连续性"),
                (6, f"前置 {ep_label} 缺失或损坏，无法核对集区间与分片位置"),
            ):
                self.issue(check_no, ep_label, reason)

        if "data_parquet" not in self.core or self.data_damaged:
            if "data_parquet" not in self.core:
                self.issue(1, "data/**/*.parquet", "缺少核心文件")
            for check_no, reason in (
                (4, "前置 data Parquet 分片缺失或损坏，无法完整核对总集数与总帧数"),
                (5, "前置 data Parquet 分片缺失或损坏，无法完整核对集编号与连续性"),
                (6, "前置 data Parquet 分片缺失或损坏，无法完整核对帧编号与全局索引"),
                (7, "前置 data Parquet 分片缺失或损坏，无法完整核对任务引用"),
                (8, "前置 data Parquet 分片缺失或损坏，无法完整检查列类型、维度与空值"),
                (10, "前置 data Parquet 分片缺失或损坏，无法完整检查集内时间戳递增"),
                (11, "前置 data Parquet 分片缺失或损坏，无法完整核对数据时间步长"),
            ):
                self.issue(check_no, "data/", reason)

        if self.missing_timestamp:
            self.issue(11, "data/", "data 缺少 timestamp 列，无法核对时间步长")

        if expects_video and "videos" not in self.core:
            self.issue(1, "videos/", "已声明视频但目录内没有 MP4")
            self.issue(11, "videos/", "前置视频文件缺失，无法核对视频流帧率")
        elif self.videos_damaged:
            self.issue(11, "videos/", "前置视频目录不可读，无法完整核对视频流帧率")

        if task_file not in self.core:
            self.issue(1, task_file, "缺少核心文件")

    def run(self):
        """执行全部 12 项校验，数据问题写入报告，致命环境/参数异常留给入口边界处理。"""
        self._set_stage("打开数据目录", self.root)
        fd = open_readonly(self.root, os.O_RDONLY | os.O_DIRECTORY)
        os.close(fd)

        self.load_info()
        self.check_feature_names()
        features = self.info.get("features")
        features = (
            {k: v for k, v in features.items() if isinstance(v, dict)}
            if isinstance(features, dict)
            else {}
        )
        cameras = [
            {"key": k, "dtype": f["dtype"], "shape": f.get("shape", [])}
            for k, f in features.items()
            if f.get("dtype") in ("video", "image")
        ]
        template = self.info.get("video_path") or (V3_VIDEO if self.v3 else V2_VIDEO)
        self.video_pattern = declared_video_pattern(template, cameras)
        task_file = "meta/tasks.parquet" if self.v3 else "meta/tasks.jsonl"
        for path in self.walk():
            if str(path) == task_file:
                self.core.add(task_file)
                self.read_tasks(path)
            elif str(path) == "meta/episodes.jsonl":
                self.core.add(str(path))
            elif path.suffix.lower() == ".mp4":
                self.video(path)
            elif path.suffix.lower() == ".parquet":
                for _ in self.batches(path):
                    pass
        if task_file not in self.core or self.tasks_damaged:
            self.issue(7, task_file, f"前置 {task_file} 缺失或损坏，无法完整核对任务引用")
        self.compare()
        if not self.v3:
            for path in self.files("meta/episodes"):
                for _ in self.batches(path):
                    pass
        expects_video = (
            any(c["dtype"] == "video" for c in cameras)
            or (integer(self.info.get("total_videos")) or 0) > 0
        )
        self._record_upstream_warnings(task_file, expects_video)

        self._set_stage("生成报告", self.root)
        version = self.info.get("codebase_version")
        shallow = {
            k: self.info.get(k)
            for k in (
                "codebase_version",
                "robot_type",
                "total_episodes",
                "total_frames",
                "total_tasks",
            )
        }
        shallow.update(
            normalized_version=str(version).strip().lstrip("vV") if version else None,
            fps=self.fps,
            cameras=cameras,
            state_shape=features.get("observation.state", {}).get("shape"),
            action_shape=features.get("action", {}).get("shape"),
            has_lerobot_06_features="tools" in self.info
            or any(f.get("dtype") == "language" for f in features.values()),
        )
        checks = []
        for i, title in enumerate(TITLES, 1):
            status, detail = (
                ("warn", "；".join(self.samples[i]))
                if self.errors[i]
                else (
                    "pass",
                    "通过",
                )
            )
            evidence = {"count": self.errors[i], "examples": self.samples[i]}
            if i == 3 and self.counts["mp4"]:
                evidence["video_frames"], notes = self.video_summary()
                if notes:
                    detail += "；" + "；".join(notes[:EXAMPLES])
            checks.append(
                {
                    "number": i,
                    "code": f"lerobot_{i:02d}",
                    "title": f"{i}. {title}",
                    "status": status,
                    "detail": detail,
                    "evidence": evidence,
                }
            )
        overall = "warn" if self.errors else "pass"
        return {
            "schema_version": 1,
            "directory": str(self.root),
            "deep": True,
            "coverage": "full",
            "status": overall,
            "verdict": overall,
            "shallow": shallow,
            "l1_checks": checks,
            "l1_warn_count": sum(item["status"] == "warn" for item in checks),
            "incomplete_count": 0,
            "counts": dict(self.counts),
        }


def main(argv=None, *, stage_ctx=None):
    ctx = stage_ctx if stage_ctx is not None else {}
    ctx["stage"] = "参数解析"
    ctx["target"] = " ".join(argv) if argv is not None else " ".join(sys.argv[1:])
    parser = ValidatorArgumentParser(
        prog="lerobot_validator",
        description="校验一个 LeRobot v2/v3 数据集的 12 项内容，默认向标准输出写入 JSON。",
    )
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--rate-tol",
        required=True,
        help="时间步长（对比 1/fps）与数据集视频流帧率（对比 fps）的相对误差容限（必填，有限非负浮点数）",
    )
    parser.add_argument(
        "--report",
        type=Path,
        metavar="FILE",
        help="全部 12 项校验结束后原子写入或覆盖 JSON 报告。写出成功返回 0，数据结论见 status/verdict",
    )
    args = parser.parse_args(argv)
    ctx["stage"] = "参数校验"
    ctx["target"] = "--rate-tol"
    rate_tol = parse_rate_tol(args.rate_tol)
    root = args.directory.absolute()
    if args.report:
        ctx["stage"] = "检查报告输出路径"
        ctx["target"] = str(args.report)
        if not args.report.parent.is_dir():
            raise FileNotFoundError(f"报告输出目录不存在: {args.report.parent}")
        if args.report.exists() and args.report.is_dir():
            raise IsADirectoryError(f"报告输出路径是目录: {args.report}")
    report = Validation(root, rate_tol=rate_tol, stage_ctx=ctx).run()
    ctx["stage"] = "序列化报告"
    ctx["target"] = str(args.report or "stdout")
    payload = json.dumps(
        report, ensure_ascii=False, allow_nan=False, indent=2 if args.report else None
    )
    if args.report:
        ctx["stage"] = "写入报告"
        ctx["target"] = str(args.report)
        with NamedTemporaryFile(
            "w", dir=args.report.parent, suffix=".tmp", encoding="utf-8", delete_on_close=False
        ) as output:
            output.write(payload + "\n")
            output.flush()
            os.replace(output.name, args.report)
        return 0
    print(payload)
    return 0 if report["verdict"] == "pass" else 1


def cli_main(argv=None):
    stage_ctx = {"stage": "启动", "target": ""}
    try:
        return main(argv, stage_ctx=stage_ctx)
    except Exception as error:  # noqa: BLE001 - CLI 入口统一捕获致命异常并输出完整堆栈后返回 2。
        # 保留非零退出语义，输出异常类型、出错阶段/目标路径与完整堆栈，绝不伪造成功或数据报告。
        print(
            f"校验未完成：阶段={stage_ctx['stage']}，目标={stage_ctx['target']}，"
            f"异常类型={type(error).__name__}，原因={error}",
            file=sys.stderr,
        )
        print(traceback.format_exc(), file=sys.stderr, end="")
        return 2


if __name__ == "__main__":
    sys.exit(cli_main())
