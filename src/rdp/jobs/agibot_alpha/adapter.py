"""沙箱内的独立脚本契约：由工具解释器按文件启动，只用标准库及只读 agibot2lerobot。

平台必须自己传递计划，因为原 convert-episodes 会再次规划；不复制三层算法，不做 monkey patch。
沙箱和宿主仅交换作业暂存中的请求及结果文件；此模块不导入平台、数据库、Web 或平台依赖。
"""

import copy
import errno
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import time
import tomllib
from bisect import bisect_left
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from importlib import import_module
from pathlib import Path
from threading import BoundedSemaphore, Event
from types import ModuleType
from typing import Any, Literal, cast

# 16 MiB 分块对齐机械盘顺序预读与 NFS 1 MiB wsize，减少大视频落盘往返。
_EXTRACT_CHUNK_BYTES = 16 * 1024 * 1024
# 异步写队列仅缓存不超过 64 MiB 的普通视频；超限成员改走同步流写以保证内存有界（规范 2.7）。
_INLINE_MEMBER_MAX_BYTES = 64 * 1024 * 1024
# 4 线程重叠本地机械盘顺序读与 NFS 落盘，在途成员由信号量限制在 6 个以内。
_ASYNC_WRITE_WORKERS = 4
_ASYNC_WRITE_INFLIGHT = 6
# NFSv3 瞬时权限/句柄抖动错误码；仅对瞬时 I/O 做短退避重试，避免偶发抖动导致整任务报废。
_TRANSIENT_ERRNOS = frozenset({errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR})
_RETRY_DELAYS = (0.1, 0.25, 0.5, 1.0)
# 深度保留时每集多帧 float32 深度数组占内存高，限制单集暂存并发上限为 2；纯 RGB 放宽至 4。
_STAGE_WORKER_CAP_KEEP = 2
_STAGE_WORKER_CAP_REMOVE = 4
# 编码器名/FourCC 到标准解码器名的归一映射，使配置或容器标称值与 PyAV codec_context.name 一致可比。
_VIDEO_CODEC_ALIASES: dict[str, str] = {
    "libx264": "h264",
    "avc1": "h264",
    "libx265": "hevc",
    "hvc1": "hevc",
    "hev1": "hevc",
    "libsvtav1": "av1",
    "libaom-av1": "av1",
    "av01": "av1",
}
# 视频帧率有理数比较容差（Hz），吸收容器时间基对整数帧率的细微舍入，同时拦截错帧率或裁后时钟漂移。
_FPS_TOLERANCE = 1e-2


def _retry_nfs[T](op: Callable[[], T]) -> T:
    """对 NFS 瞬时 EACCES/ESTALE/EAGAIN/EINTR 做有界短退避重试，永久错误立即抛出。"""
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            return op()
        except OSError as error:
            if error.errno not in _TRANSIENT_ERRNOS or attempt >= len(_RETRY_DELAYS):
                raise
            time.sleep(_RETRY_DELAYS[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


@dataclass(frozen=True)
class AlphaInputs:
    """由 worker 构造的沙箱数据视图，不能从用户请求注入路径。

    Attributes:
        raw_root: 根据全部登记数据块形成的只读布局；不能把未登记兄弟目录带入巡检。
        prepared_root: 受当前预览作业管控的解压目录，执行时只读挂载。
        work_dir: 当前阶段独立暂存根，不能覆盖准备产物或冻结件。
        recipe_dir: 服务端绑定的逐任务配置、规则与工具身份文件所在只读目录。
        depth: 明确映射为提取与转换的 skip_depth，不能使用工具默认值。
        cache_root: 可选同存储根跨作业受管准备缓存，仅 prepare 阶段可写挂载，用于硬链接复用已解压归档。
    """

    raw_root: Path
    prepared_root: Path
    work_dir: Path
    recipe_dir: Path
    depth: Literal["keep", "remove"]
    cache_root: Path | None = None


def _tool(name: str) -> ModuleType:
    """仅在沙箱工具解释器中延迟加载已核验的模块，不污染平台解释器。"""
    return import_module("agibot2lerobot." + name)


def _layout(inputs: AlphaInputs) -> Any:
    """用本阶段索引和受管解压位置构造原生工具布局。"""
    index = inputs.prepared_root / ".tar_index"
    return _tool("layout").Layout.create(
        inputs.raw_root,
        inputs.prepared_root,
        index if index.is_dir() else inputs.work_dir / "index",
    )


def _reporter() -> Any:
    """建立供工具阶段写入受管日志的报告器；受管调用同时向 stderr 输出结构化进度事件。"""
    reporter = _tool("report").Reporter()
    if os.environ.get("RDP_ALPHA_EVENTS") == "1":
        reporter._events = sys.stderr
    return reporter


def _open_archive(path: Path) -> Any:
    """优先用 16 MiB 顺序缓冲打开未压缩 tar，测试替身未提供时回退 open_ro。"""
    fsio = _tool("fsio")
    opener = getattr(fsio, "open_ro_seq", fsio.open_ro)
    return opener(path)


def _id(text: str) -> str:
    """拒绝不能安全作为工具路径分量的任务及原集编号。"""
    if not text.isascii() or not text.isdecimal():
        raise ValueError("任务或集编号不是十进制标识")
    return text


def _names(path: Path) -> list[str]:
    """通过工具的不更新访问时间接口枚举目录。"""
    return _tool("fsio").listdir(path)


def _walk(path: Path) -> Iterator[Path]:
    """遍历登记视图；无 bwrap 时宿主通过符号链接装配视图，源树本身的符号链接已由宿主清单核验。"""
    if path.is_file():
        yield path
    elif path.is_dir():
        for name in _names(path):
            yield from _walk(path / name)
    else:
        raise ValueError(f"输入不是文件或目录：{path}")


def _read_ro_bytes(path: Path) -> bytes:
    """经工具只读接口读取字节并对瞬时 NFS 权限抖动做有界重试。"""

    def _read() -> bytes:
        with _tool("fsio").open_ro(path) as stream:
            return cast(bytes, stream.read())

    return _retry_nfs(_read)


def _sha(path: Path) -> str:
    """计算文件内容身份且保持源访问时间，遇到瞬时 NFS 抖动自动短重试。"""

    def _digest() -> str:
        with _tool("fsio").open_ro(path) as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    return _retry_nfs(_digest)


def _save(path: Path, data: Any) -> Path:
    """先生成完整临时文件，读端不会看到半份计划或回执；对瞬时 NFS 抖动重试。"""

    def _write() -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=path.parent, delete=False, mode="w", encoding="utf-8"
        ) as out:
            try:
                json.dump(data, out, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            except BaseException:
                Path(out.name).unlink(missing_ok=True)
                raise
        Path(out.name).replace(path)
        return path

    return _retry_nfs(_write)


def _recipes(inputs: AlphaInputs, task_id: str) -> tuple[Path, Path]:
    """按任务选择同名配置与清洗规则快照。"""
    stem = "agibot_g1_dexhand" if task_id == "475" else "agibot_g1"
    return inputs.recipe_dir / (stem + ".toml"), inputs.recipe_dir / (stem + ".cleaning.toml")


def _load_recipe_pair(inputs: AlphaInputs, task_id: str) -> tuple[Path, Path, bytes, bytes]:
    """阶段入口一次性读取并缓存配置与规则原字节，避免耗时操作后再重读 NFS 触发权限抖动。"""
    config, rules = _recipes(inputs, task_id)
    return config, rules, _read_ro_bytes(config), _read_ro_bytes(rules)


def _options(inputs: AlphaInputs, task_id: str, *, config_text: str | None = None) -> Any:
    """使预览、实际裁帧和输出共用冻结的型号与深度动作。"""
    config, _ = _recipes(inputs, task_id)
    robot_mod = _tool("robot")
    if config_text is not None and hasattr(robot_mod, "parse"):
        robot = robot_mod.parse(config_text, path=str(config))
    else:
        robot = _retry_nfs(lambda: robot_mod.load(str(config)))
    # preview 从 robot.output 取深度而 build_plan 从 Options 取；两者必须同时覆盖。
    robot = replace(robot, output={**robot.output, "skip_depth": inputs.depth == "remove"})
    return _tool("convert").options_from_config(
        robot,
        skip_depth=inputs.depth == "remove",
        output_format="v2.1",
        naming_mode="conflict-id",
        with_subtask_index=True,
        workers=min(8, max(1, os.cpu_count() or 1)),
    )


def _identity(path: Path) -> tuple[str, int, int, None]:
    """准备凭据只绑定数据文件元信息，保留旧凭据的第四项结构。"""
    st = _retry_nfs(path.stat)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"准备成员不是普通文件：{path}")
    return str(path), st.st_size, st.st_mtime_ns, None


def _validate_obs_member(
    inputs: AlphaInputs, task: str, member: tarfile.TarInfo, seen: set[Path]
) -> Path | None:
    """统一校验观测 tar 成员路径安全性与目录层级；被跳过的目录或深度成员返回 None。"""
    path = Path(member.name)
    if not _tool("archive").safe_member(member) or path in seen:
        raise ValueError(f"不安全或重复的归档成员：{task}/{path}")
    seen.add(path)
    if member.isdir():
        return None
    if len(path.parts) < 3 or member.size < 0:
        raise ValueError(f"不支持的观测成员：{path}")
    _id(path.parts[0])
    if inputs.depth == "remove" and path.parts[1] == "depth":
        return None
    return path


def archive_member_sizes(inputs: AlphaInputs, task: str, archive: Path) -> dict[str, int]:
    """从原生观测 tar 的成员头取得解压校验所需的路径与字节数。

    Args:
        inputs: 受管沙箱内的登记只读视图和本次深度选项。
        task: 当前数字任务标识，仅用于身份诊断。
        archive: 已授权的原生未压缩 tar 绝对路径。

    Returns:
        相对成员路径到非负字节数的映射；remove 不包含深度成员。

    Raises:
        ValueError: 归档含路径逃逸、重复成员、链接、特殊节点或非法观测成员路径。
        OSError: 无法只读打开或读取归档头。
        tarfile.TarError: tar 布局不可解析。

    Side Effects:
        只读取 tar 头及格式必要元数据，不为生成准备快照打开或哈希任何成员的载荷。

    Time Semantics:
        逐成员验证，包括会被跳过的深度成员的路径安全性；数据解压仍由独立原生阶段完成。
        被跳过的成员不参与后续对解出文件的路径、大小与纳秒 mtime 核验。
    """
    expected: dict[str, int] = {}
    seen: set[Path] = set()
    with _open_archive(archive) as raw, tarfile.open(fileobj=raw, mode="r:") as tar:
        for member in tar:
            kept = _validate_obs_member(inputs, task, member, seen)
            if kept is not None:
                expected[str(kept)] = member.size
    return expected


def _obs_cache_name(task: str, archive: Path, depth: str) -> str:
    """按任务、归档名、字节数、纳秒 mtime 与深度生成跨作业一致的成员索引文件名。"""
    st = _retry_nfs(archive.stat)
    raw_key = f"obs|{task}|{archive.name}|{st.st_size}|{st.st_mtime_ns}|{depth}".encode()
    digest = hashlib.sha256(raw_key).hexdigest()[:16]
    return f"obs-{task}-{archive.stem}.{digest}.json"


def _obs_cache_path(inputs: AlphaInputs, task: str, archive: Path) -> Path:
    """返回本作业 .tar_index 下的观测归档成员索引缓存路径。"""
    return inputs.prepared_root / ".tar_index" / _obs_cache_name(task, archive, inputs.depth)


def _load_member_cache(cache: Path) -> dict[str, int] | None:
    """读取并校验观测 tar 成员索引映射，路径越界、类型不合法或读取失败时返回 None。"""
    if not cache.is_file():
        return None
    try:
        loaded: object = json.loads(_retry_nfs(cache.read_bytes))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    entries = cast(dict[object, object], loaded)
    validated: dict[str, int] = {}
    for key, val in entries.items():
        if not isinstance(key, str) or type(val) is not int or val < 0:
            return None
        rel = Path(key)
        if (
            rel.is_absolute()
            or ".." in rel.parts
            or len(rel.parts) < 3
            or not rel.parts[0].isdecimal()
        ):
            return None
        validated[key] = val
    return validated


def _cached_member_sizes(inputs: AlphaInputs, task: str, archive: Path) -> dict[str, int]:
    """优先复用已核验的观测 tar 成员索引，避免中断恢复或复核时重扫大包头。"""
    cache = _obs_cache_path(inputs, task, archive)
    cached = _load_member_cache(cache)
    if cached is not None:
        return cached
    members = archive_member_sizes(inputs, task, archive)
    _save(cache, members)
    return members


def _atomic_write_bytes(target: Path, payload: bytes, mtime: int) -> None:
    """以 .part 临时文件原子落盘单个观测成员并保留归档秒级 mtime，对瞬时 NFS 抖动重试。"""

    def _write() -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        try:
            part.write_bytes(payload)
            os.utime(part, (mtime, mtime))
            part.replace(target)
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    _retry_nfs(_write)


def _stream_large_member(source: Any, target: Path, expected_size: int, mtime: int) -> None:
    """对超过内存内联上限的大成员分块流式落盘，避免无界内存占用。"""
    _retry_nfs(lambda: target.parent.mkdir(parents=True, exist_ok=True))
    part = target.with_name(target.name + ".part")
    written = 0
    try:
        with source, _retry_nfs(lambda: part.open("wb")) as out:
            while chunk := source.read(_EXTRACT_CHUNK_BYTES):
                out.write(chunk)
                written += len(chunk)
        if written != expected_size:
            raise ValueError(f"归档成员不完整：{target}")
        _retry_nfs(lambda: os.utime(part, (mtime, mtime)))
        _retry_nfs(lambda: part.replace(target))
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def _link_or_copy(src: Path, dst: Path, expected_size: int | None = None) -> None:
    """优先同盘原子硬链接复用已验证文件（零额外空间）；跨设备回退原子拷贝。"""

    def _place() -> None:
        try:
            st = dst.lstat()
            if stat.S_ISREG(st.st_mode) and (expected_size is None or st.st_size == expected_size):
                return
        except FileNotFoundError:
            pass
        dst.parent.mkdir(parents=True, exist_ok=True)
        part = dst.with_name(f".{dst.name}.{os.getpid()}.part")
        part.unlink(missing_ok=True)
        try:
            try:
                os.link(src, part)
            except OSError as error:
                if error.errno not in {errno.EXDEV, errno.EMLINK, errno.EPERM, errno.EOPNOTSUPP}:
                    raise
                shutil.copy2(src, part)
            part.replace(dst)
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    _retry_nfs(_place)


def _sync_proprio_cache(inputs: AlphaInputs, layout: Any, archive: Path, reporter: Any) -> None:
    """复用跨作业共享的共用本体归档索引，避免每次新建预览重扫 45 GB 归档。"""
    if inputs.cache_root is None:
        _tool("archive").proprio_index(archive, layout.index_dir, reporter)
        return
    st = _retry_nfs(archive.stat)
    # 缓存键算法需与 agibot2lerobot.archive.proprio_index 对齐，不用于安全校验。
    key = hashlib.sha1(
        f"{archive.name}|{st.st_size}|{st.st_mtime_ns}".encode(),
        usedforsecurity=False,
    ).hexdigest()[:16]
    fname = f"{archive.stem}.{key}.json"
    local_cache = Path(layout.index_dir) / fname
    shared_cache = inputs.cache_root / ".tar_index" / fname
    if not local_cache.is_file() and shared_cache.is_file():
        try:
            if isinstance(json.loads(_retry_nfs(shared_cache.read_bytes)), dict):
                _link_or_copy(shared_cache, local_cache)
        except (OSError, ValueError):
            pass
    _tool("archive").proprio_index(archive, layout.index_dir, reporter)
    if local_cache.is_file() and not shared_cache.is_file():
        _link_or_copy(local_cache, shared_cache)


class _AsyncWriter:
    """限制在途成员数的并发落盘器，使机械盘顺序读取与 NFS 写入重叠执行。"""

    def __init__(self) -> None:
        """初始化固定工作线程池与在途信号量。"""
        self._sem = BoundedSemaphore(_ASYNC_WRITE_INFLIGHT)
        self._pool = ThreadPoolExecutor(max_workers=_ASYNC_WRITE_WORKERS)
        self._futures: list[Future[None]] = []

    def __enter__(self) -> "_AsyncWriter":
        """进入上下文管理。"""
        return self

    def __exit__(self, *_: object) -> None:
        """确保异常或正常退出时均关闭线程池。"""
        self._pool.shutdown(wait=True, cancel_futures=True)

    def submit(self, target: Path, payload: bytes, mtime: int) -> None:
        """提交一次有界异步写并在提交前检查既有写线程错误。"""
        self._reap_finished()
        self._sem.acquire()
        try:
            fut = self._pool.submit(self._run_one, target, payload, mtime)
        except BaseException:
            self._sem.release()
            raise
        self._futures.append(fut)

    def _run_one(self, target: Path, payload: bytes, mtime: int) -> None:
        """执行单文件原子落盘并在完成后归还信号量配额。"""
        try:
            _atomic_write_bytes(target, payload, mtime)
        finally:
            self._sem.release()

    def _reap_finished(self) -> None:
        """及时回收已完成 Future 并尽早传播后台落盘异常。"""
        still_pending: list[Future[None]] = []
        for fut in self._futures:
            if fut.done():
                fut.result()
            else:
                still_pending.append(fut)
        self._futures = still_pending

    def drain(self) -> None:
        """等待全部在途成员落盘完成并传播首个异常。"""
        for fut in self._futures:
            fut.result()
        self._futures.clear()


@dataclass(frozen=True)
class _ExtractBatch:
    """单任务观测归档单遍校验与解压所需的共享参数。

    Attributes:
        inputs: 沙箱只读输入与暂存目录。
        task: 十进制任务标识。
        raw_episodes: 原生目录下已存在的集目录集合，用于免重复落盘。
        reporter: 受管进度与日志报告器。
        writer: 有界并发落盘器。
    """

    inputs: AlphaInputs
    task: str
    raw_episodes: frozenset[str]
    reporter: Any
    writer: _AsyncWriter


def _member_already_ready(batch: _ExtractBatch, path: Path, size: int) -> Path | None:
    """若源目录或暂存目录已有大小相符的普通文件则返回 None 表示跳过，否则返回待写路径。"""
    if path.parts[0] in batch.raw_episodes:
        raw_candidate = (batch.inputs.raw_root / "observations" / batch.task).joinpath(*path.parts)
        try:
            st = _retry_nfs(raw_candidate.stat)
            if stat.S_ISREG(st.st_mode) and st.st_size == size:
                return None
        except FileNotFoundError:
            pass
    target = (batch.inputs.prepared_root / "observations" / batch.task).joinpath(*path.parts)
    try:
        st = _retry_nfs(target.lstat)
        if stat.S_ISREG(st.st_mode) and st.st_size == size:
            return None
    except FileNotFoundError:
        pass
    return target


def _try_reuse_cached_archive(
    batch: _ExtractBatch, archive: Path, index: int, total: int
) -> tuple[dict[str, int], set[str]] | None:
    """若跨作业共享缓存中该归档的全部成员已逐项校验完好，硬链接复用到当前暂存并跳过重解。"""
    if batch.inputs.cache_root is None:
        return None
    cache_dir = batch.inputs.cache_root / batch.inputs.depth
    cache_name = _obs_cache_name(batch.task, archive, batch.inputs.depth)
    members = _load_member_cache(cache_dir / ".tar_index" / cache_name)
    if members is None:
        return None
    to_link: list[tuple[Path, Path, int]] = []
    for rel_str, size in members.items():
        rel = Path(rel_str)
        target = _member_already_ready(batch, rel, size)
        if target is None:
            continue
        cached_file = (cache_dir / "observations" / batch.task).joinpath(*rel.parts)
        try:
            st = _retry_nfs(cached_file.lstat)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_size != size:
            return None
        to_link.append((cached_file, target, size))
    episodes: set[str] = set()
    for src, dst, size in to_link:
        _link_or_copy(src, dst, size)
        episodes.add(
            dst.relative_to(batch.inputs.prepared_root / "observations" / batch.task).parts[0]
        )
    _save(_obs_cache_path(batch.inputs, batch.task, archive), members)
    batch.reporter.log(
        f"复用缓存归档 {index}/{total}：{archive.name}（任务 {batch.task}，跳过重解）"
    )
    return members, episodes


def _publish_archive_to_cache(batch: _ExtractBatch, archive: Path, members: dict[str, int]) -> None:
    """将当前已校验落盘的观测归档成员与索引原子发布到跨作业共享缓存，供后续预览零拷贝复用。"""
    if batch.inputs.cache_root is None:
        return
    cache_dir = batch.inputs.cache_root / batch.inputs.depth
    prep_task = batch.inputs.prepared_root / "observations" / batch.task
    cache_task = cache_dir / "observations" / batch.task
    for rel_str, size in members.items():
        rel = Path(rel_str)
        src = prep_task.joinpath(*rel.parts)
        try:
            st = _retry_nfs(src.lstat)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_size == size:
            _link_or_copy(src, cache_task.joinpath(*rel.parts), size)
    cache_name = _obs_cache_name(batch.task, archive, batch.inputs.depth)
    _save(cache_dir / ".tar_index" / cache_name, members)


def _extract_single_archive(
    batch: _ExtractBatch, archive: Path, index: int, total: int
) -> tuple[dict[str, int], set[str]]:
    """单遍完成单个观测 tar 的成员头校验、深度跳过与缺失成员提取。"""
    archive_bytes = archive.stat().st_size
    batch.reporter.log(f"解压 {index}/{total}：{archive.name}（任务 {batch.task}，observations）")
    members: dict[str, int] = {}
    episodes: set[str] = set()
    seen: set[Path] = set()
    done_bytes = 0
    with _open_archive(archive) as raw, tarfile.open(fileobj=raw, mode="r:") as tar:
        for member in tar:
            kept = _validate_obs_member(batch.inputs, batch.task, member, seen)
            if kept is None:
                done_bytes += max(0, member.size)
                batch.reporter.progress(
                    "extract", min(done_bytes, archive_bytes), archive_bytes, task_id=batch.task
                )
                continue
            members[str(kept)] = member.size
            target = _member_already_ready(batch, kept, member.size)
            if target is not None:
                source = tar.extractfile(member)
                if source is None:
                    raise ValueError(f"读不出归档成员：{member.name}")
                if member.size <= _INLINE_MEMBER_MAX_BYTES:
                    with source:
                        payload = source.read()
                    if len(payload) != member.size:
                        raise ValueError(f"归档成员不完整：{member.name}")
                    batch.writer.submit(target, payload, int(member.mtime))
                else:
                    _stream_large_member(source, target, member.size, int(member.mtime))
                episodes.add(kept.parts[0])
            done_bytes += member.size
            batch.reporter.progress(
                "extract", min(done_bytes, archive_bytes), archive_bytes, task_id=batch.task
            )
    # 必须先等待当前归档的所有异步写落盘并传播错误，再保存成员索引缓存。
    batch.writer.drain()
    _save(_obs_cache_path(batch.inputs, batch.task, archive), members)
    return members, episodes


def _check_prepare_space(inputs: AlphaInputs, archives: tuple[Path, ...], reporter: Any) -> None:
    """单遍解压前按原工具同一余量规则核对目标盘剩余空间。"""
    if not archives:
        reporter.log("没有需要解压的观测归档（已展开或该任务无归档）。")
        return
    fsio = _tool("fsio")
    margin = _tool("extract").SPACE_MARGIN
    need = sum(a.stat().st_size for a in archives)
    free = fsio.free_bytes(inputs.prepared_root)
    estimated = int(need * 0.4) if inputs.depth == "remove" else need
    if estimated + margin > free:
        raise ValueError(
            f"空间不够：需要约 {fsio.human(estimated)}（另留 {fsio.human(margin)}），"
            f"只剩 {fsio.human(free)}"
        )


def _prepare_observation_archives(
    inputs: AlphaInputs, layout: Any, task: str, archives: tuple[Path, ...], reporter: Any
) -> dict[str, int]:
    """一次遍历完成全任务观测归档的成员校验、按需提取、索引缓存与工具清单落盘。"""
    extract_mod = _tool("extract")
    extract_mod.manifest_path(layout, task).unlink(missing_ok=True)
    _check_prepare_space(inputs, archives, reporter)
    if not archives:
        return {}
    raw_episodes = frozenset(
        n for n in _names(inputs.raw_root / "observations" / task) if n.isascii() and n.isdecimal()
    )
    expected: dict[str, int] = {}
    extracted_eps: set[str] = set()
    reporter.event("progress", stage="archive_list", done=0, total=len(archives), task_id=task)
    with _AsyncWriter() as writer:
        batch = _ExtractBatch(inputs, task, raw_episodes, reporter, writer)
        for idx, archive in enumerate(archives, 1):
            reused = _try_reuse_cached_archive(batch, archive, idx, len(archives))
            if reused is not None:
                members, eps = reused
            else:
                members, eps = _extract_single_archive(batch, archive, idx, len(archives))
                _publish_archive_to_cache(batch, archive, members)
            if expected.keys() & members.keys():
                raise ValueError("观测归档成员重叠")
            expected.update(members)
            extracted_eps.update(eps)
            writer.drain()
            reporter.event(
                "progress", stage="archive_list", done=idx, total=len(archives), task_id=task
            )
    manifest = {
        "task_id": task,
        "observation_tars_done": [a.name for a in archives],
        "proprio_tars_done": [],
        "episodes": sorted(extracted_eps, key=int),
    }
    _tool("fsio").write_json(extract_mod.manifest_path(layout, task), manifest, indent=None)
    return expected


def _prepared_members(
    layout: Any, task: str, expected: dict[str, int]
) -> list[tuple[str, int, int, None]]:
    """核对解出的普通成员与归档头的字节数，续跑再比对纳秒 mtime。"""
    rows: list[tuple[str, int, int, None]] = []
    for name, identity in sorted(expected.items()):
        episode, *parts = Path(name).parts
        path = layout.observation_dir(task, episode).joinpath(*parts)
        row = _identity(path)
        if row[1] != identity:
            raise ValueError(f"准备成员大小不符：{path}")
        rows.append(row)
    return rows


def _preview_blocked(row: Any) -> bool:
    """区分必须阻断整任务的缺陷和可执行的诊断项。"""
    return bool(row["problems"]) or any(
        issue["check"] in {"non_finite", "entire_static"} for issue in row["issues"]
    )


@dataclass(frozen=True)
class _StageContext:
    """同任务多集共享的只读转换不变量，避免在逐集热路径重复构造特征或映射。

    Attributes:
        task_id: 十进制源任务编号。
        raw_root: 只读源视图根目录路径字符串。
        extracted_root: 只读准备目录路径字符串。
        staging: 按冻结计划摘要隔离的本任务共享暂存父目录。
        features: 预先构建的全任务特征定义基准字典；下发单集前深拷贝以隔离可变状态。
        subtask_map: 子任务文本到非负整数索引的只读映射。
        stats_frames: 单集图像抽样统计帧数上限，正整数。
        robot: 冻结的机器人型号配置对象。
    """

    task_id: str
    raw_root: str
    extracted_root: str
    staging: Path
    features: dict[str, Any]
    subtask_map: dict[str, int]
    stats_frames: int
    robot: Any


def _build_stage_context(
    inputs: AlphaInputs, native: Mapping[str, Any], options: Any, staging: Path
) -> _StageContext:
    """在单集循环外一次性构造任务级特征字典与子任务索引映射。"""
    convert = _tool("convert")
    features = cast(dict[str, Any], convert.build_features(native, options))
    subtask_map = {str(row["subtask"]): int(row["subtask_index"]) for row in native["subtasks"]}
    return _StageContext(
        task_id=_id(str(native["task_id"])),
        raw_root=str(inputs.raw_root),
        extracted_root=str(inputs.prepared_root),
        staging=staging,
        features=features,
        subtask_map=subtask_map,
        stats_frames=int(options.stats_frames),
        robot=options.robot,
    )


def _compute_stage_workers(
    depth: Literal["keep", "remove"], requested_workers: int, episode_count: int
) -> int:
    """按深度策略计算内存安全的单集暂存并发度（keep 限 2 防深度帧 OOM，remove 限 4）。"""
    worker_cap = _STAGE_WORKER_CAP_KEEP if depth == "keep" else _STAGE_WORKER_CAP_REMOVE
    return max(1, min(int(requested_workers), episode_count, worker_cap))


def _stage_one(
    ctx: _StageContext, ep: Mapping[str, Any], cancel_event: Event | None = None
) -> None:
    """将冻结的单集计划用独立深拷贝参数交给原工具暂存阶段，按原集子目录严格隔离。"""
    if cancel_event is not None and cancel_event.is_set():
        return
    episode_copy = copy.deepcopy(dict(ep))
    eid = _id(str(episode_copy["episode_id"]))
    result = _tool("convert").stage_episode(
        {
            "episode": episode_copy,
            "staging": str(ctx.staging / eid),
            "task_id": ctx.task_id,
            "raw_root": ctx.raw_root,
            "extracted_root": ctx.extracted_root,
            "features": copy.deepcopy(ctx.features),
            "subtask_map": dict(ctx.subtask_map),
            "stats_frames": ctx.stats_frames,
            "fingerprint": ctx.staging.name,
            "robot": ctx.robot,
        }
    )
    if not result["ok"]:
        raise ValueError(f"单集转换失败：{result}")


def _stage_episodes(
    ctx: _StageContext,
    episodes: Sequence[Mapping[str, Any]],
    actual_workers: int,
    *,
    cancel_event: Event | None = None,
) -> None:
    """预建共享暂存根并按分级有界并发暂存各集；单并发零线程直跑，异常或取消时滑窗快速收敛。"""
    episode_ids = [_id(str(ep["episode_id"])) for ep in episodes]
    episode_indices = [int(ep["episode_index"]) for ep in episodes]
    if len(set(episode_ids)) != len(episode_ids) or len(set(episode_indices)) != len(
        episode_indices
    ):
        raise ValueError("冻结计划含重复的原集编号或输出集序号")
    # 并发启动前由主线程预建共享暂存父目录，消除多线程首次 mkdir 的目录创建竞态。
    ctx.staging.mkdir(parents=True, exist_ok=True)
    if actual_workers <= 1:
        for ep in episodes:
            if cancel_event is not None and cancel_event.is_set():
                raise ValueError("转换已取消")
            _stage_one(ctx, ep, cancel_event)
        return

    stop_event = cancel_event if cancel_event is not None else Event()
    max_inflight = actual_workers * 2
    pending_iter = iter(enumerate(episodes))
    inflight: dict[Future[None], int] = {}
    pool = ThreadPoolExecutor(max_workers=actual_workers)
    try:
        while len(inflight) < max_inflight:
            if stop_event.is_set():
                raise ValueError("转换已取消")
            nxt = next(pending_iter, None)
            if nxt is None:
                break
            idx, ep = nxt
            inflight[pool.submit(_stage_one, ctx, ep, stop_event)] = idx

        while inflight:
            done, _ = wait(inflight.keys(), return_when=FIRST_COMPLETED)
            for fut in sorted(done, key=inflight.__getitem__):
                inflight.pop(fut)
                fut.result()
            while len(inflight) < max_inflight:
                if stop_event.is_set():
                    raise ValueError("转换已取消")
                nxt = next(pending_iter, None)
                if nxt is None:
                    break
                idx, ep = nxt
                inflight[pool.submit(_stage_one, ctx, ep, stop_event)] = idx
    except BaseException:
        stop_event.set()
        for fut in inflight:
            fut.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)


def discover_tasks(
    inputs: AlphaInputs, selected_task_ids: tuple[str, ...] | None = None
) -> tuple[str, ...]:
    """巡检完整登记范围，不从已解压集目录推断全部任务。

    Args:
        inputs: worker 划定的只读输入和当前作业暂存。
        selected_task_ids: 经登记校验的任务号；None 返回全部，指定时须在标注与观测中存在。

    Returns:
        由 survey、Layout、标注、原生观测、观测归档、H5 及本体归档共同发现的任务编号。

    Raises:
        ValueError: 登记范围不能安全表示为工具支持的布局，或路径逃逸。

    Side Effects:
        只读巡检源，禁止更新 atime，不改布局，不解压。

    Time Semantics:
        针对本轮预览快照；确认前重枚举以识别新增任务。
    """
    layout = _layout(inputs)
    annotated = set(layout.task_ids())
    observed = {
        n for n in _names(inputs.raw_root / "observations") if n.isascii() and n.isdecimal()
    }
    proprio = {
        n for n in _names(inputs.raw_root / "proprio_stats") if n.isascii() and n.isdecimal()
    }
    ids = annotated | observed | proprio
    if selected_task_ids is not None:
        ids = {_id(tid) for tid in selected_task_ids}
        if not ids or len(ids) != len(selected_task_ids) or not ids <= annotated & observed:
            raise ValueError("选定任务缺少登记观测或 task_info 标注")
    # 只核对可见组件和任务的直接子项。递归的链接/特殊节点检查由宿主冻结清单完成。
    for directory in (
        inputs.raw_root,
        inputs.raw_root / "task_info",
        inputs.raw_root / "proprio_stats",
        *(inputs.raw_root / "observations" / tid for tid in ids),
    ):
        for name in _names(directory):
            mode = (directory / name).stat().st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValueError(f"输入含链接或特殊文件：{directory / name}")
    return tuple(sorted(ids, key=int))


def prepare_task(inputs: AlphaInputs, task_id: str) -> Path:
    """复用 extract 按需准备观测，原生 H5 及可按偏移读的本体归档直接读取。

    Args:
        inputs: 经登记验证的源、深度策略和作业暂存。
        task_id: 本次全量巡检发现的单个源任务编号。

    Returns:
        准备回执文件，列出直接读取项、归档来源、准备成员及身份绑定的完成标记。

    Raises:
        ValueError: 身份不匹配、深度要求无法满足、成员越界或已准备文件不完整。
        OSError: 准备空间不可用或读取失败。

    Side Effects:
        已解压源不写不重解；其余仅写本作业暂存。keep 解压深度，remove 跳过深度。

    Time Semantics:
        完整验证后才原子记录完成；中断后仅复用身份和成员均重新核验的完成项。
    """
    task = _id(task_id)
    # 阶段入口先一次性读取并缓存配置与规则摘要，避免漫长解压结束后再读 NFS 触发偶发权限报错。
    _, _, cfg_bytes, rules_bytes = _load_recipe_pair(inputs, task)
    recipe_digests = [
        hashlib.sha256(cfg_bytes).hexdigest(),
        hashlib.sha256(rules_bytes).hexdigest(),
    ]
    # 只有准备阶段可写共享索引；后续阶段的 bwrap 只读绑定也约束工具自身。
    (inputs.prepared_root / ".tar_index").mkdir(exist_ok=True)
    reporter = _reporter()
    layout = _layout(inputs)
    for archive in layout.proprio_tars():
        _sync_proprio_cache(inputs, layout, archive, reporter)
    archives = tuple(layout.observation_tars(task))
    marker = inputs.prepared_root / f"complete-{task}.json"
    if marker.exists():
        expected: dict[str, int] = {}
        for archive in archives:
            members = _cached_member_sizes(inputs, task, archive)
            if expected.keys() & members.keys():
                raise ValueError("观测归档成员重叠")
            expected.update(members)
    else:
        # 未完成准备时单遍流式完成包头安全校验与按需提取，消除双遍扫包与静默寻道。
        expected = _prepare_observation_archives(inputs, layout, task, archives, reporter)
    identity = {
        "owner": str(inputs.prepared_root),
        "raw": str(inputs.raw_root),
        "task": task,
        "depth": inputs.depth,
        "recipe": recipe_digests,
        "archives": [_identity(a) for a in archives],
        "members": _prepared_members(layout, task, expected),
    }
    if marker.exists():
        if json.loads(_retry_nfs(marker.read_bytes)) != json.loads(json.dumps(identity)):
            raise ValueError("准备身份已变化，请重新预览")
        return marker
    return _save(marker, identity)


def _assert_planned_episodes(
    plan: dict[str, Any], healthy_ids: list[str], excluded_ids: list[str]
) -> None:
    """严格核对 build_plan 输出的集集合与预期健康集逐项一致，禁止静默丢集。"""
    planned_ids = {str(ep["episode_id"]) for ep in plan["episodes"]}
    if planned_ids != set(healthy_ids):
        raise ValueError("规划结果集集合与体检完好集不符")
    excluded_set = set(excluded_ids)
    unexpected = [item for item in plan["skipped"] if str(item["episode_id"]) not in excluded_set]
    if unexpected:
        raise ValueError(f"工具意外跳过了健康集：{unexpected[0]}")


def plan_task(inputs: AlphaInputs, task_id: str) -> Path:
    """生成一次实际工具计划和只读报告投影；缺失或坏集自动剔除，仅无完好集时阻断整任务。

    Args:
        inputs: 含已验证准备结果和已登记逐任务规则的沙箱视图。
        task_id: 自动发现的任务编号；475 用 agibot_g1_dexhand，其余用 agibot_g1。

    Returns:
        任务预览清单路径，绑定原生 build_plan 全文、组装所需 task_info 和配置规则；
        按 conflict-id 拟名，输出固定 v2.1。缺失/坏集留在 preview 与 excluded_episodes 中
        明确展示并自动剔除，剩余完好集按严格集清单生成冻结计划。

    Raises:
        ValueError: 工具布局、回执不可解析，或规划意外跳过健康集。

    Side Effects:
        仅写当前作业暂存。先用 preview_task 体检，再用 convert.build_plan 调用
        trim.plan_episode_trim；使用登记规则的缓冲、最少余帧及事件保护，对未裁集投影完整原帧序列。保留原始区间和仅报告诊断。

    Time Semantics:
        区间绑定源帧时钟，不使用裁后时间；预览前后快照不符时不得封存。
    """
    task = _id(task_id)
    _, _, cfg_bytes, rules_bytes = _load_recipe_pair(inputs, task)
    cfg_text, rules_text = cfg_bytes.decode("utf-8"), rules_bytes.decode("utf-8")
    layout, reporter = _layout(inputs), _reporter()
    options = _options(inputs, task, config_text=cfg_text)
    inspection = _tool("survey").inspect(layout, [task], reporter)
    preview = _tool("preview").preview_task(
        layout, task, tomllib.loads(rules_text), options.robot, options.workers, reporter
    )
    path = inputs.work_dir / f"plan-{task}.json"
    evidence = {
        "task_id": task,
        "preview": preview,
        "inspection": inspection,
        "depth": inputs.depth,
        "config": cfg_text,
        "rules": rules_text,
        "_task_info": layout.task_info(task),
    }
    healthy_ids = [row["episode_id"] for row in preview["episodes"] if not _preview_blocked(row)]
    excluded_ids = [row["episode_id"] for row in preview["episodes"] if _preview_blocked(row)]
    if not healthy_ids:
        return _save(path, {**evidence, "blocked": True, "excluded_episodes": excluded_ids})
    plan_options = replace(options, episodes=tuple(healthy_ids)) if excluded_ids else options
    plan = _tool("convert").build_plan(layout, task, plan_options, inputs.work_dir, reporter)
    _assert_planned_episodes(plan, healthy_ids, excluded_ids)
    for ep in plan["episodes"]:
        if ep["kept_indices"] is None:
            ep["kept_indices"] = list(range(ep["raw_length"]))
        ns = _tool("raw").load_raw_timestamps_ns(ep["proprio"])
        ep["intervals"] = [
            {
                "action": action,
                "first": a,
                "last": b,
                "start_ns": int(ns[a]) - int(ns[0]),
                "end_ns": int(ns[b]) - int(ns[0]),
            }
            for action, key in (("cut", "deleted_ranges"), ("report", "reported_static_ranges"))
            for a, b in ep[key]
        ]
    return _save(path, {**plan, **evidence, "blocked": False, "excluded_episodes": excluded_ids})


def apply_edits(
    inputs: AlphaInputs, plan: Path, cuts: dict[str, tuple[tuple[int, int], ...]]
) -> Path:
    """在沙箱中基于原集时间轴重建任务计划。

    Args:
        inputs: 冻结的只读源、准备目录、配置规则及本次编辑的私有工作目录。
        plan: 当前可执行任务的原生计划文件，已由 worker 校验摘要。
        cuts: 原集号到完整裁剪闭区间的映射；端点为零基整数原帧，空序列表示全保留。

    Returns:
        新的候选计划文件，含全任务连续的 index_from 与 total_frames。

    Raises:
        ValueError: 目标不存在、区间越界或重叠、保留帧不足、原动作被裁空或无法重映射。

    Side Effects:
        只写本次编辑作业的候选文件；失败时原计划和源数据仍可读取。

    Time Semantics:
        用原始 int64 源纳秒时间重算所有区间，偏移以该原集首帧为零。
    """
    native = json.loads(_retry_nfs(plan.read_bytes))
    task = _id(native["task_id"])
    _, _, cfg_bytes, rules_bytes = _load_recipe_pair(inputs, task)
    if (
        native["blocked"]
        or cfg_bytes.decode("utf-8") != native["config"]
        or rules_bytes.decode("utf-8") != native["rules"]
    ):
        raise ValueError("任务已阻断或冻结规则不符")
    thresholds = tomllib.loads(native["rules"])
    # v0.4 的最少保留帧在型号配置的 output 段，清洗规则显式提供时取冻结规则值。
    minimum = thresholds.get("trim", thresholds).get(
        "min_episode_frames", native["options"]["trim"]["min_episode_frames"]
    )
    subtasks = {row["subtask"]: row["subtask_index"] for row in native["subtasks"]}
    episodes = {ep["episode_id"]: ep for ep in native["episodes"]}
    if not cuts or not cuts.keys() <= episodes.keys():
        raise ValueError("编辑目标不属于当前可执行任务")
    for eid, ranges in cuts.items():
        _edit_episode(episodes[eid], ranges, minimum, subtasks)
    total = 0
    for ep in native["episodes"]:
        ep["index_from"] = total
        total += ep["length"]
    native["total_frames"] = total
    return _save(inputs.work_dir / f"{task}.json", native)


def _edit_episode(
    ep: Any, ranges: tuple[tuple[int, int], ...], minimum: int, subtasks: dict[str, int]
) -> None:
    """重算单集所有依赖裁剪的字段，动作证据始终取自原集。"""
    length = ep["raw_length"]
    kept: list[int] = []
    cursor = 0
    for first, last in ranges:
        if type(first) is not int or type(last) is not int or not cursor <= first <= last < length:
            raise ValueError(f"原集 {ep['episode_id']} 裁剪区间越界、无序或重叠：{first} 至 {last}")
        kept.extend(range(cursor, first))
        cursor = last + 1
    kept.extend(range(cursor, length))
    if ranges and len(kept) < minimum:
        raise ValueError(
            f"原集 {ep['episode_id']} 裁后仅 {len(kept)} 帧，少于最少保留 {minimum} 帧"
        )
    for action in ep["raw_action_config"]:
        # 原工具忽略无有效动作标签的行，不能让空标注额外阻断编辑。
        if str(action.get("action_text", "")).strip() not in subtasks:
            continue
        first = max(0, int(action.get("start_frame", 0)))
        last = min(length - 1, int(action.get("end_frame", first)))
        if first <= last:
            pos = bisect_left(kept, first)
            if pos == len(kept) or kept[pos] > last:
                raise ValueError(f"动作区间 {first} 至 {last} 被裁空")
    try:
        _, actions = _tool("trim").remap_action_config(
            ep["raw_action_config"], length, kept, subtasks
        )
    except (ValueError, KeyError, IndexError, TypeError) as error:
        raise ValueError(f"动作区间重映射失败：{error}") from error
    old = {(i["first"], i["last"]): i for i in ep["intervals"] if i["action"] == "cut"}
    intervals = [
        {**old.get((a, b), {"reason": "人工调整裁剪区间"}), "action": "cut", "first": a, "last": b}
        for a, b in ranges
    ]
    intervals.extend(i for i in ep["intervals"] if i["action"] == "report")
    ns = _tool("raw").load_raw_timestamps_ns(ep["proprio"])
    for interval in intervals:
        interval["start_ns"] = int(ns[interval["first"]]) - int(ns[0])
        interval["end_ns"] = int(ns[interval["last"]]) - int(ns[0])
    ep.update(
        deleted_ranges=ranges,
        kept_indices=kept,
        trimmed=bool(ranges),
        length=len(kept),
        action_config=actions,
        intervals=intervals,
    )


def convert_frozen(inputs: AlphaInputs, plan: Path, plan_sha256: str) -> Path:
    """仅消费经核验的原生计划，不再调用 build_plan、convert_task 或 convert-episodes。

    Args:
        inputs: 已重新核验身份的只读源、准备视图与全新任务输出暂存。
        plan: 服务端已封存、绑定 task_info 的原生计划，只读挂载。
        plan_sha256: 来自已确认报告的 SHA-256，不从计划文件自身采信。

    Returns:
        该任务独立 v2.1 产物目录，未发布。

    Raises:
        ValueError: 摘要、集顺序、深度或原帧序列不符，或任一集未完整转换。

    Side Effects:
        按原计划调用 build_features、stage_episode、assemble；续跑只复用绑定计划摘要的
        暂存。未裁视频不重编码，可变副本不可回写源。禁止调用 run、publish、源清理。

    Time Semantics:
        标准播放时间独立生成，原 int64 纳秒从源保留于 meta/agibot_timestamps.parquet，不经浮点转换。
    """
    payload = _retry_nfs(plan.read_bytes)
    if hashlib.sha256(payload).hexdigest() != plan_sha256:
        raise ValueError("原生计划摘要不符，请重新预览")
    native = json.loads(payload)
    if native["blocked"] or native["depth"] != inputs.depth:
        raise ValueError("深度不符或任务已阻断")
    task = _id(native["task_id"])
    _, _, cfg_bytes, _ = _load_recipe_pair(inputs, task)
    cfg_text = cfg_bytes.decode("utf-8")
    options = _options(inputs, task, config_text=cfg_text)
    planned_episodes = (
        tuple(str(ep["episode_id"]) for ep in native["episodes"])
        if native["options"].get("episodes") is not None
        else None
    )
    # 并发数与自动剔除后的完好集清单均取自冻结计划，执行阶段逐项核验防止篡改。
    options = replace(options, workers=native["options"]["workers"], episodes=planned_episodes)
    if options.robot.text != native["config"] or native["options"] != json.loads(
        json.dumps(options.summary())
    ):
        raise ValueError("配置已变化，请重新预览")
    staging = inputs.work_dir / plan_sha256
    name = native["dataset_name"]
    if Path(name).name != name or name in {"", ".", ".."}:
        raise ValueError("拟名越界")
    product = inputs.work_dir / name
    product.mkdir(exist_ok=False)
    episodes = cast(list[dict[str, Any]], native["episodes"])
    stage_ctx = _build_stage_context(inputs, native, options, staging)
    actual_workers = _compute_stage_workers(inputs.depth, int(options.workers), len(episodes))
    _stage_episodes(stage_ctx, episodes, actual_workers)
    # 汇总装配件在主线程按冻结计划原 episodes 顺序单线程写入，保证元数据与字节顺序严格确定。
    _tool("convert").assemble(native, staging, product, options, _reporter())
    return product


@dataclass
class _Verification:
    """只在沙箱内传递可信计划与当前核验资源；路径模板由程序固定。

    Attributes:
        output: 已转换的 v2.1 暂存目录。
        inputs: 只读原始及已准备数据的受管视图。
        native: 生成该产物的冻结工具计划。
        options: 从冻结配置还原的工具选项。
        timestamps: 含原始 int64 纳秒时间与原帧索引的表。
        layout: 当前任务共享的只读原生工具布局。
        features: 预先构建的任务级期望特征字典。
        schema: 预先构建的逐集 Parquet 期望物理 schema。
        video_specs: 按相机名缓存的期望编码、宽、高与目标帧率元组。
    """

    output: Path
    inputs: AlphaInputs
    native: Any
    options: Any
    timestamps: Any
    layout: Any
    features: dict[str, Any]
    schema: Any
    video_specs: dict[str, tuple[str | None, int | None, int | None, float]] = field(
        default_factory=dict
    )


def _equal(actual: Any, expected: Any, label: str) -> None:
    """核对结构化元数据，差异保留字段名称。"""
    if actual != expected:
        raise ValueError(f"产物与冻结来源不符：{label}")


def _array(actual: Any, expected: Any, label: str) -> None:
    """逐元素核对原帧映射和向量值。"""
    if not import_module("numpy").array_equal(actual, expected):
        raise ValueError(f"产物与逐帧源内容不符：{label}")


def _rows(path: Path) -> list[Any]:
    """保留顺序读取逐集 JSONL 元数据。"""
    with path.open("rb") as stream:
        return [json.loads(line) for line in stream]


def _columns(v: _Verification, ep: Any) -> dict[str, Any]:
    """从原始 H5 与冻结计划求期望列，独立核验时间与原集映射。"""
    np, raw = import_module("numpy"), _tool("raw")
    robot, kept = v.options.robot, ep["kept_indices"]
    length, index = len(kept), ep["episode_index"]
    ref = v.layout.proprio_ref(v.native["task_id"], ep["episode_id"])
    source = raw.load_vectors(ref, robot)
    values = {str(name): arr[kept] for name, arr in source.items()}
    frame = np.arange(length, dtype="int64")
    values.update(
        timestamp=(frame / robot.fps).astype("float32"),
        frame_index=frame,
        episode_index=np.full(length, index, dtype="int64"),
        index=frame + ep["index_from"],
        task_index=np.full(length, ep["task_index"], dtype="int64"),
    )
    subtasks = {row["subtask"]: row["subtask_index"] for row in v.native["subtasks"]}
    values["subtask_index"], actions = _tool("trim").remap_action_config(
        ep["raw_action_config"], ep["raw_length"], kept, subtasks
    )
    _equal(actions, ep["action_config"], "动作区间")
    sidecar = v.timestamps.slice(ep["index_from"], length)
    for name, expected in {
        "episode_index": values["episode_index"],
        "frame_index": frame,
        "agibot_episode_id": np.full(length, int(ep["episode_id"])),
        "source_frame_index": kept,
        "timestamp_ns": raw.load_raw_timestamps_ns(ref)[kept],
    }.items():
        _equal(str(sidecar[name].type), "int64", name)
        _array(sidecar[name].to_numpy(), expected, name)
    return values


def _normalize_codec(name: str) -> str:
    """将编码器或容器编码标识归一为标准解码器名称。"""
    lowered = name.strip().lower()
    return _VIDEO_CODEC_ALIASES.get(lowered, lowered)


def _feature_video_spec(
    features: Mapping[str, Any], camera_name: str, default_fps: float
) -> tuple[str | None, int | None, int | None, float]:
    """从冻结特征定义提取单路视频的期望编码名、像素宽高与目标帧率。"""
    raw_feat: object = features.get(camera_name)
    if not isinstance(raw_feat, dict):
        return None, None, None, float(default_fps)
    feat = cast(dict[str, Any], raw_feat)
    raw_info: object = feat.get("info")
    info_map = cast(dict[str, Any], raw_info) if isinstance(raw_info, dict) else {}
    raw_codec = info_map.get("video.codec") or info_map.get("codec")
    expected_codec = (
        _normalize_codec(raw_codec) if isinstance(raw_codec, str) and raw_codec.strip() else None
    )
    expected_w: int | None = None
    expected_h: int | None = None
    vh, vw = info_map.get("video.height"), info_map.get("video.width")
    if type(vh) is int and type(vw) is int and vh > 0 and vw > 0:
        expected_h, expected_w = vh, vw
    else:
        raw_shape: object = feat.get("shape")
        raw_names: object = feat.get("names")
        if isinstance(raw_shape, (list, tuple)):
            shape = cast(Sequence[Any], raw_shape)
            if len(shape) == 3:
                names = (
                    list(cast(Sequence[Any], raw_names))
                    if isinstance(raw_names, (list, tuple))
                    else []
                )
                if len(names) == 3 and "height" in names and "width" in names:
                    expected_h = int(shape[names.index("height")])
                    expected_w = int(shape[names.index("width")])
                elif int(shape[2]) in (1, 3, 4) and int(shape[0]) not in (1, 3, 4):
                    expected_h, expected_w = int(shape[0]), int(shape[1])
                elif int(shape[0]) in (1, 3, 4) and int(shape[2]) not in (1, 3, 4):
                    expected_h, expected_w = int(shape[1]), int(shape[2])
    raw_fps = info_map.get("video.fps") or info_map.get("fps") or default_fps
    return expected_codec, expected_w, expected_h, float(raw_fps)


def _resolve_video_spec(
    v: _Verification, camera_name: str, src: Path
) -> tuple[str | None, int | None, int | None, float]:
    """获取并缓存单路相机的期望流规格；特征定义未包含编码或尺寸时从源视频头补齐。"""
    cached = v.video_specs.get(camera_name)
    if cached is not None:
        return cached
    codec, width, height, fps = _feature_video_spec(
        v.features, camera_name, float(v.options.robot.fps)
    )
    if (codec is None or width is None or height is None) and src.is_file():
        av = import_module("av")
        with _retry_nfs(lambda: av.open(str(src), mode="r")) as src_container:
            if src_container.streams.video:
                src_stream = src_container.streams.video[0]
                if codec is None and src_stream.codec_context.name:
                    codec = _normalize_codec(str(src_stream.codec_context.name))
                if width is None and src_stream.width:
                    width = int(src_stream.width)
                if height is None and src_stream.height:
                    height = int(src_stream.height)
    spec = (codec, width, height, fps)
    v.video_specs[camera_name] = spec
    return spec


def _verify_video_stream(
    dst: Path,
    camera_name: str,
    expected_frames: int,
    spec: tuple[str | None, int | None, int | None, float],
    *,
    trimmed: bool,
) -> None:
    """用 PyAV 校验产物 MP4 容器、视频流参数、精确帧数与首帧可解码性，替代二次全量重编码。"""
    if expected_frames <= 0:
        raise ValueError(f"期望视频帧数非法（{camera_name}）：{expected_frames}")
    expected_codec, expected_w, expected_h, expected_fps = spec
    av = import_module("av")
    av_error = cast(
        type[BaseException], getattr(av, "AVError", getattr(av, "FFmpegError", Exception))
    )

    def _probe() -> None:
        st = dst.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            raise ValueError(f"产物视频缺失或为空（{camera_name}）：{dst}")
        with av.open(str(dst), mode="r") as container:
            if not container.streams.video:
                raise ValueError(f"产物视频缺少视频流（{camera_name}）：{dst}")
            stream = container.streams.video[0]
            actual_codec = _normalize_codec(str(stream.codec_context.name or ""))
            if not actual_codec or (expected_codec is not None and actual_codec != expected_codec):
                raise ValueError(
                    f"产物视频编码不符（{camera_name}）：实际 {actual_codec!r}，期望 {expected_codec!r}"
                )
            width, height = int(stream.width or 0), int(stream.height or 0)
            if width <= 0 or height <= 0:
                raise ValueError(f"产物视频分辨率非法（{camera_name}）：{width}x{height}")
            if (expected_w is not None and width != expected_w) or (
                expected_h is not None and height != expected_h
            ):
                raise ValueError(
                    f"产物视频分辨率不符（{camera_name}）：实际 {width}x{height}，"
                    f"期望 {expected_w}x{expected_h}"
                )
            rates = [
                float(r)
                for r in (stream.average_rate, stream.base_rate)
                if r is not None and float(r) > 0
            ]
            if not rates:
                raise ValueError(f"产物视频缺少有效帧率（{camera_name}）：{dst}")
            # 裁剪重编码产物的平均与基准帧率均须匹配目标 fps；未裁直拷源已核对整文件 SHA-256，保留源内轻微 PTS 偏移交由四层检查分级判定。
            fps_ok = (
                all(abs(r - expected_fps) <= _FPS_TOLERANCE for r in rates)
                if trimmed
                else any(abs(r - expected_fps) <= _FPS_TOLERANCE for r in rates)
            )
            if not fps_ok:
                raise ValueError(
                    f"产物视频帧率不符（{camera_name}）：实际 {rates}，期望 {expected_fps}"
                )
            actual_frames = int(stream.frames or 0)
            demuxed = False
            if actual_frames == 0:
                actual_frames = sum(
                    1 for packet in container.demux(stream) if packet.pts is not None
                )
                demuxed = True
            if actual_frames != expected_frames:
                raise ValueError(
                    f"产物视频帧数不符（{camera_name}）：实际 {actual_frames}，期望 {expected_frames}"
                )
            if demuxed:
                container.seek(0)
            first_frame = next(container.decode(stream), None)
            if first_frame is None or (first_frame.width, first_frame.height) != (width, height):
                raise ValueError(f"产物视频首帧解码失败（{camera_name}）：{dst}")

    try:
        _retry_nfs(_probe)
    except ValueError:
        raise
    except (OSError, EOFError, av_error) as error:
        raise ValueError(f"产物视频损坏或无法解码（{camera_name}）：{dst}") from error


def _media_stats(v: _Verification, ep: Any, samples: Any, files: set[Path]) -> dict[str, Any]:
    """核对视频容器流参数、精确帧数与未裁字节身份，并重算工具抽样 RGB 统计。"""
    stats: dict[str, Any] = {}
    convert, robot = _tool("convert"), v.options.robot
    expected_frames = int(ep["length"])
    _equal(expected_frames, len(ep["kept_indices"]), "裁后帧数")
    obs_dir = v.layout.observation_dir(v.native["task_id"], ep["episode_id"])
    for camera in robot.videos:
        src = obs_dir / camera.file
        dst = v.output / convert.V21_VIDEO_PATH.format(
            episode_chunk=ep["episode_index"] // v.options.chunks_size,
            video_key=camera.name,
            episode_index=ep["episode_index"],
        )
        files.add(dst)
        spec = _resolve_video_spec(v, camera.name, src)
        _verify_video_stream(dst, camera.name, expected_frames, spec, trimmed=bool(ep["trimmed"]))
        if not ep["trimmed"]:
            _equal(_sha(dst), _sha(src), camera.name)
        frames = _tool("raw").decode_frames(dst, samples.tolist())
        stats[camera.name] = convert._image_stats(
            convert._downsample(frames.transpose(0, 3, 1, 2)), scale=255.0
        )
    return stats


def _depth_stats(v: _Verification, ep: Any, parquet: Any, sampled: set[int]) -> Any:
    """逐帧核对浮点深度精度和原始像素，并按计划采样统计。"""
    depth = v.options.robot.depth
    folder = v.layout.observation_dir(v.native["task_id"], ep["episode_id"]) / depth.dir
    images: list[Any] = []
    np, convert = import_module("numpy"), _tool("convert")
    # 逐批解码，避免把整集的未压缩深度图驻留在内存中。
    position = 0
    for batch in parquet.iter_batches(batch_size=8, columns=[depth.name]):
        for cell in batch.column(0).to_pylist():
            with import_module("PIL.Image").open(io.BytesIO(cell["bytes"])) as image:
                actual = np.asarray(image)
            original = ep["kept_indices"][position]
            expected = _tool("raw").read_depth_m(folder / depth.filename(original), depth.unit_m)
            _equal(str(actual.dtype), "float32", "深度精度")
            _array(actual, expected, "深度米值")
            if position in sampled:
                images.append(convert._downsample(expected[None, None])[0])
            position += 1
    return convert._image_stats(np.stack(images), scale=1.0, channels=1)


def _check_episode(v: _Verification, ep: Any, files: set[Path]) -> Any:
    """按集验证原生数据列、视频与逐集统计的来源。"""
    np, convert = import_module("numpy"), _tool("convert")
    length = ep["length"]
    samples = np.unique(
        np.round(np.linspace(0, length - 1, min(length, v.options.stats_frames))).astype(int)
    )
    path = v.output / convert.V21_DATA_PATH.format(
        episode_chunk=ep["episode_index"] // v.options.chunks_size,
        episode_index=ep["episode_index"],
    )
    files.add(path)
    parquet = import_module("pyarrow.parquet").ParquetFile(path)
    _equal(parquet.schema_arrow.equals(v.schema), True, "parquet 物理类型")
    _equal(parquet.schema_arrow.metadata, v.schema.metadata, "parquet 特征")
    values = _columns(v, ep)
    table = parquet.read(columns=list(values))
    stats = _media_stats(v, ep, samples, files)
    compute = import_module("lerobot.datasets.compute_stats")
    for key, value in values.items():
        _array(table[key].to_pylist(), value, key)
        stats[key] = compute.get_feature_stats(
            value.astype(np.float64), axis=0, keepdims=value.ndim == 1
        )
    if not v.options.skip_depth:
        stats[v.options.robot.depth.name] = _depth_stats(v, ep, parquet, set(samples.tolist()))
    return stats


def _metadata(v: _Verification) -> set[Path]:
    """核对产物元数据、动作区间及原集归属并返回允许的元数据文件。"""
    meta = v.output / "meta"
    native, options = v.native, v.options
    info = json.loads((meta / "info.json").read_bytes())
    convert = _tool("convert")
    for key, expected in {
        "features": v.features,
        "data_path": convert.V21_DATA_PATH,
        "video_path": convert.V21_VIDEO_PATH,
        "codebase_version": "v2.1",
        "fps": options.robot.fps,
        "total_frames": native["total_frames"],
        "total_episodes": len(native["episodes"]),
    }.items():
        _equal(info[key], json.loads(json.dumps(expected)), key)
    conversion = json.loads((meta / "agibot_conversion.json").read_bytes())
    _equal(conversion["options"], native["options"], "转换选项")
    _equal(conversion["robot_config"]["text"], native["config"], "配置全文")
    _equal(_rows(meta / "subtasks.jsonl"), native["subtasks"], "子任务词表")
    _equal(v.timestamps.num_rows, native["total_frames"], "时间戳行数")
    rows, mapping = _rows(meta / "episodes.jsonl"), _rows(meta / "agibot_episodes.jsonl")
    for ep, row, origin in zip(native["episodes"], rows, mapping, strict=True):
        for key in ("episode_index", "task_name", "length", "subtasks", "action_config"):
            _equal((row[key], origin[key]), (ep[key], ep[key]), key)
        _equal(
            (row["agibot_episode_id"], origin["agibot_episode_id"], origin["agibot_task_id"]),
            (int(ep["episode_id"]), int(ep["episode_id"]), int(native["task_id"])),
            "源集归属",
        )
        for key in ("deleted_ranges", "reported_static_ranges", "raw_length", "trimmed"):
            _equal(origin[key], ep[key], key)
    return {
        meta / name
        for name in (
            "info.json",
            "tasks.jsonl",
            "subtasks.jsonl",
            "episodes.jsonl",
            "episodes_stats.jsonl",
            "stats.json",
            "agibot_episodes.jsonl",
            "agibot_timestamps.parquet",
            "agibot_conversion.json",
        )
    }


def _verify_exact(inputs: AlphaInputs, native: Any, output: Path, layout: Any) -> None:
    """比对冻结计划、实际媒体文件集及逐集和汇总统计。"""
    options = replace(_options(inputs, native["task_id"]), workers=native["options"]["workers"])
    _equal(inputs.depth, native["depth"], "深度策略")
    actual_files = set(_walk(output))
    timestamps = import_module("pyarrow.parquet").read_table(
        output / "meta/agibot_timestamps.parquet"
    )
    convert = _tool("convert")
    features = cast(dict[str, Any], convert.build_features(native, options))
    schema = convert._arrow_schema(features)
    v = _Verification(output, inputs, native, options, timestamps, layout, features, schema)
    files = _metadata(v)
    collected: list[Any] = []
    for ep, row in zip(
        native["episodes"], _rows(output / "meta/episodes_stats.jsonl"), strict=True
    ):
        stats = _check_episode(v, ep, files)
        _equal(
            row,
            {"episode_index": ep["episode_index"], "stats": convert._to_lists(stats)},
            "逐集统计",
        )
        collected.append(stats)
    aggregate = import_module("lerobot.datasets.compute_stats").aggregate_stats(collected)
    _equal(
        json.loads((output / "meta/stats.json").read_bytes()),
        convert._to_lists(aggregate),
        "汇总统计",
    )
    _equal(actual_files, files, "产物实际文件集合")


def verify_product(inputs: AlphaInputs, plan: Path, output: Path) -> None:
    """在工具 verify 之外逐集逐帧对照冻结计划和源内容，不以产物自报的索引为证。

    Args:
        inputs: 含原生数据、标注和可信深度策略的只读视图。
        plan: 已验摘要的原生计划，含原集身份、顺序、原帧映射与原 action_config。
        output: 当前任务独立 v2.1 暂存产物，验证时只读。

    Returns:
        无；验证通过才允许该任务进入平台四层检查。

    Raises:
        ValueError: 同数错集、错帧、视频容器/流损坏、编码/分辨率/帧率/精确帧数或首帧解码不符、
            视频与表格错位、未裁视频字节变化或状态动作损坏；
            原 ns、subtask_index、meta/subtasks.jsonl、动作区间及源证据、逐集或汇总统计不符；
            keep 的实际深度米值与源像素按配置单位换算后的 float32 值、映射、特征或统计不符，或 remove 留下数据或元数据。

    Side Effects:
        调用 verify 并只读比对实际帧内容与源证据；失败留存本任务暂存，不触发入库。

    Time Semantics:
        原集内以 kept_indices 顺序对齐；逐项核对源整型 ns 和独立标准时间轴。
    """
    native = json.loads(_retry_nfs(plan.read_bytes))
    layout = _layout(inputs)
    _verify_exact(inputs, native, output, layout)
    outcome = _tool("verify").run(
        output, layout, _reporter(), episodes_to_check=len(native["episodes"]), load=False
    )
    if not outcome["ok"]:
        raise ValueError(f"工具验证失败：{outcome}")


def run_request(request: Path, response: Path) -> None:
    """独立脚本入口；只分派上述封闭的受管阶段，不暴露通用工具 CLI。

    Args:
        request: worker 生成的只读阶段请求，含本阶段所需的登记与封存绑定。
        response: 本作业暂存的独立结果文件，未完成时不可见为成功。

    Returns:
        无。

    Raises:
        ValueError: 未知阶段、未绑定的路径、输入协议不符或工具阶段失败。

    Side Effects:
        调用受管阶段并原子写回结果；不向宿主提供任意命令或路径执行能力。

    Time Semantics:
        同步完成当前阶段，期限与取消由宿主控制。
    """
    data = json.loads(_retry_nfs(request.read_bytes))
    raw = data["inputs"]
    inputs = AlphaInputs(
        Path(raw["raw_root"]),
        Path(raw["prepared_root"]),
        Path(raw["work_dir"]),
        Path(raw["recipe_dir"]),
        raw["depth"],
        Path(raw["cache_root"]) if raw.get("cache_root") else None,
    )
    if inputs.depth not in {"keep", "remove"} or response.parent != inputs.work_dir:
        raise ValueError("深度或回执路径无效")
    match data["phase"]:
        case "discover":
            result = discover_tasks(inputs, data.get("selected_task_ids"))
        case "prepare":
            result = str(prepare_task(inputs, data["task_id"]))
        case "plan":
            result = str(plan_task(inputs, data["task_id"]))
        case "apply_edits":
            result = str(apply_edits(inputs, Path(data["plan"]), data["cuts"]))
        case "convert":
            result = str(convert_frozen(inputs, Path(data["plan"]), data["plan_sha256"]))
        case "verify":
            verify_product(inputs, Path(data["plan"]), Path(data["output"]))
            result = True
        case _:
            raise ValueError("未知受管阶段")
    _save(response, result)


if __name__ == "__main__":
    run_request(Path(sys.argv[1]), Path(sys.argv[2]))
