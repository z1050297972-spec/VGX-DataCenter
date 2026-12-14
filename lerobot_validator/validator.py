"""LeRobot v2/v3 单子集只读校验。PyArrow、PyAV 负责解析，按集同步两个行流核对跨文件约束。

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
from collections import Counter, defaultdict
from pathlib import Path
from string import Formatter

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
# 允许 0.1% 的帧率舍入（例如 29.97 和 30000/1001），时间戳另计原始浮点量化误差。
RATE_TOL = 0.001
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
)
COLUMNS = ("episode_index", "frame_index", "index", "task_index", "timestamp")


def scalar(value):
    """兼容 LeRobot 以单元素数组存储的标量。"""
    return value[0] if isinstance(value, list) and len(value) == 1 else value


def integer(value):
    value = scalar(value)
    return value if type(value) is int else None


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


class Validation:
    def __init__(self, root):
        self.root = root
        self.errors = Counter()
        self.blocked = set()
        self.samples = defaultdict(list)
        self.counts = Counter()
        self.info = {}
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

    def issue(self, number, location, reason):
        self.errors[number] += 1
        if len(self.samples[number]) < EXAMPLES:
            self.samples[number].append(f"{location} · {reason}"[:512])

    def walk(self, folder=Path("."), *, ordered=False):
        """一次遍历检查残留与权限。数据和集表留到两个生成器同步读取，目录软链不跟随。"""
        try:
            fd = open_readonly(self.root / folder, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            self.blocked.update(range(3, 12))
            self.issue(2, folder, exc)
            if folder == Path("."):
                self.issue(1, folder, "数据目录不可读")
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
                        self.blocked.update(range(3, 12))
                        self.issue(2, path, exc)
        except OSError as exc:
            self.blocked.update(range(3, 12))
            self.issue(2, folder, exc)
        finally:
            os.close(fd)

    def load_info(self):
        path = self.root / "meta/info.json"
        try:
            if self.root.is_symlink() or path.parent.is_symlink() or not path.is_file():
                raise ValueError("缺少可读取的 meta/info.json 或目录为软链")
            with open(path, "rb", opener=open_readonly) as stream:
                info = json.load(stream)
            if not isinstance(info, dict):
                raise TypeError("期望 JSON 对象")
            self.info = info
        except (OSError, ValueError, TypeError) as exc:
            self.blocked.update((4, 6, 9, 11))
            self.issue(1, "meta/info.json", exc)
            return
        version = str(info.get("codebase_version", "")).strip().lstrip("vV")
        self.v3 = version.startswith("3.")
        if not (version.startswith("2.") or self.v3):
            self.issue(1, "meta/info.json", f"无法确定 v2/v3 布局，codebase_version={version!r}")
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

    def batches(self, path):
        """解码所有列，包括辅助分片和最后一个行组，不根据 footer 推断文件完整。"""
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
        except (pa.ArrowInvalid, OSError, ValueError) as exc:
            if path.parts[0] == "data":
                self.blocked.update((4, 5, 6, 7, 8, 10, 11))
            elif path.parent == Path("meta") and path.name == "tasks.parquet":
                self.blocked.add(7)
            elif path.is_relative_to("meta/episodes"):
                self.blocked.update((4, 5, 6))
            self.issue(3, path, f"Parquet 解析失败，{exc}")

    def video(self, path):
        """每个 MP4 只打开一次，读完全部视频流。不能以包数或文件头推断实际帧数。"""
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
                        self.blocked.add(11)
        except (av.error.FFmpegError, OSError, ValueError) as exc:
            if data_stream:
                self.blocked.add(11)
            self.issue(3, path, f"MP4 解析失败，{exc}")

    def check_video_rate(self, path, track):
        """仅数据集实际视频流参与第 11 项，辅助视频只做第 3 项。"""
        rate = track.average_rate or track.guessed_rate
        if self.fps and (not rate or not math.isclose(float(rate), self.fps, rel_tol=RATE_TOL)):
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
        for camera, counts in sorted(self.camera_counts.items()):
            row = dict(counts)
            if counts["undeclared_streams"]:
                row["declared_frames"] = None
            # 数据表读全后即可记录差值，其他相机损坏不影响这一项说明。
            if 4 not in self.blocked:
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
                        self.issue(1, path, "分片缺少集元数据")
                        continue
                    yield from batch.select(selected).to_pylist()
        else:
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
                self.blocked.update((7,) if path.name == "tasks.jsonl" else (4, 5, 6))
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
                location = f"{path} 行 {offset}..{offset + batch.num_rows - 1}"
                for name, array in zip(batch.schema.names, batch.columns):
                    self.column(array, name, location)
                columns = []
                for key in COLUMNS:
                    i = batch.schema.get_field_index(key)
                    columns.append(
                        batch.column(i).to_pylist() if i >= 0 else [None] * batch.num_rows
                    )
                stamp_type = (
                    batch.schema.field("timestamp").type
                    if batch.schema.get_field_index("timestamp") >= 0
                    else None
                )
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
                            delta, 1 / self.fps, rel_tol=RATE_TOL, abs_tol=tolerance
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

    def run(self):
        """执行全部项目，数据问题写入报告，运行异常留给命令行边界处理。"""
        self.load_info()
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
        self.compare()
        if not self.v3:
            for path in self.files("meta/episodes"):
                for _ in self.batches(path):
                    pass
        for marker, name in (
            (task_file, task_file),
            ("episodes", "meta/episodes/*.parquet" if self.v3 else "meta/episodes.jsonl"),
            ("data_parquet", "data/**/*.parquet"),
        ):
            if marker not in self.core:
                self.issue(1, name, "缺少核心文件")
                self.blocked.update(
                    {
                        task_file: (7,),
                        "episodes": (4, 5, 6),
                        "data_parquet": (4, 5, 6, 7, 8, 10, 11),
                    }[marker]
                )
        expects_video = (
            any(c["dtype"] == "video" for c in cameras)
            or (integer(self.info.get("total_videos")) or 0) > 0
        )
        if expects_video and "videos" not in self.core:
            self.blocked.add(11)
            self.issue(1, "videos/", "已声明视频但目录内没有 MP4")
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
        # 直接证据优先。缺失或损坏的上游分片可能让后续项目无法完成，不能显示为通过。
        checks = []
        for i, title in enumerate(TITLES, 1):
            status, detail = "pass", "通过"
            if self.errors[i]:
                status, detail = "fail", "；".join(self.samples[i])
            elif i in self.blocked:
                status, detail = "incomplete", "所需数据缺失或不可读，未完成此项"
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
        return {
            "schema_version": 1,
            "directory": str(self.root),
            "deep": True,
            "coverage": "incomplete" if self.blocked else "full",
            "verdict": "fail" if self.errors else "pass",
            "shallow": shallow,
            "l1_checks": checks,
            "l1_fail_count": len(self.errors),
            "incomplete_count": sum(item["status"] == "incomplete" for item in checks),
            "counts": dict(self.counts),
        }


def main():
    parser = argparse.ArgumentParser(
        prog="lerobot_validator",
        description="只读校验一个 LeRobot v2/v3 数据集的 11 项内容，输出 JSON。",
    )
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--report",
        type=Path,
        metavar="FILE",
        help="在数据集外新建 JSON 报告。写出成功返回 0，数据是否合格见 verdict",
    )
    args = parser.parse_args()
    root = args.directory.absolute()
    if args.report and args.report.resolve().is_relative_to(root.resolve()):
        parser.error("报告路径必须在数据集外")
    if args.report and args.report.exists():
        parser.error(f"报告文件已经存在，请另选文件名。{args.report}")
    report = Validation(root).run()
    payload = json.dumps(
        report, ensure_ascii=False, allow_nan=False, indent=2 if args.report else None
    )
    if args.report:
        with args.report.open("x", encoding="utf-8") as output:
            output.write(payload + "\n")
        return 0
    print(payload)
    return 0 if report["verdict"] == "pass" else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as error:
        # 保留非零退出语义，不能把程序或运行环境错误伪装为一份数据失败报告。
        print(f"校验未完成，{type(error).__name__} {error}", file=sys.stderr)
        sys.exit(2)
