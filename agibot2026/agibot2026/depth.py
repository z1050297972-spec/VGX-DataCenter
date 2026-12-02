"""子命令 remove-depth：离线预览、隔离、恢复或永久删除 AgiBot LeRobot v2.1 深度视频。"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from .config import EventReporter

DATA = "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet"
VIDEO = "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4"
INFO = "info.json"
STATS = "episodes_stats.jsonl"
BACKUP_SUFFIX = ".depth-backup"
PURGE_MARKER = "purge-state"
SKIPPED_DEPTH_MARKER = ".depth-skipped"
ERRORS = (OSError, ValueError, TypeError, KeyError, ImportError)
DEPTH = re.compile(r"observation\.images\.[A-Za-z0-9_]+_depth\Z")
CAMERA = re.compile(r"observation\.images\.[A-Za-z0-9_]+\Z")
MOVE = re.compile(r"videos/chunk-[0-9]{3,}/observation\.images\.[A-Za-z0-9_]+_depth\Z")


def _require(condition, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _dir(path: Path) -> Path:
    _require(stat.S_ISDIR(path.lstat().st_mode), f"不是实体目录：{path}")
    return path


def _file(path: Path):
    result = path.lstat()
    _require(stat.S_ISREG(result.st_mode), f"不是普通文件：{path}")
    return result


def _json(path: Path):
    _file(path)
    return json.loads(path.read_bytes())


def _rows(path: Path):
    _file(path)
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def _meta(root: Path):
    meta = _dir(_dir(root) / "meta")
    info = _json(meta / INFO)
    _require(info.get("codebase_version") == "v2.1", "仅支持 LeRobot v2.1；没有修改任何文件")
    _require(
        info.get("data_path") == DATA and info.get("video_path") == VIDEO,
        "不支持自定义数据或视频路径模板",
    )
    size, total = info["chunks_size"], info["total_episodes"]
    _require(type(size) is int and size > 0 and type(total) is int and total > 0, "集数或分块大小无效")
    episodes = _rows(meta / "episodes.jsonl")
    _file(meta / "tasks.jsonl")
    _require(
        len(episodes) == total and all(type(e["episode_index"]) is int for e in episodes),
        "集数或集号无效",
    )
    indices = {e["episode_index"]: e["length"] for e in episodes}
    _require(
        indices.keys() == set(range(total)) and all(type(n) is int and n > 0 for n in indices.values()),
        "集号不连续或帧数无效",
    )
    _require(sum(indices.values()) == info["total_frames"], "集元数据与总帧数不符")
    features = info["features"]
    depth, rgb = set(), set()
    for key, spec in features.items():
        flags = [
            v
            for name in ("info", "video_info")
            for k, v in (spec.get(name) or {}).items()
            if k in ("video.is_depth_map", "is_depth_map")
        ]
        if spec["dtype"] != "video":
            _require(
                not (DEPTH.fullmatch(key) or key.endswith(".depth") or True in flags),
                f"存在非视频深度特征，拒绝修改：{key}",
            )
            continue
        _require(CAMERA.fullmatch(key), f"不支持的视频特征名：{key}")
        _require(all(type(flag) is bool for flag in flags) and len(set(flags)) <= 1, f"深度声明冲突或无效：{key}")
        if DEPTH.fullmatch(key) or True in flags:
            _require(DEPTH.fullmatch(key) and flags and flags[0] is True, f"深度名称和显式标记不一致：{key}")
            depth.add(key)
        else:
            rgb.add(key)
    _require(
        rgb and info["total_videos"] == total * (len(rgb) + len(depth)),
        "未找到 RGB 通道或总视频数不符",
    )
    return info, episodes, indices, depth, rgb


def _videos(
    root: Path,
    indices: dict[int, int],
    size: int,
    cameras: set[str],
    *,
    skipped_cameras: set[str] | frozenset[str] = frozenset(),
):
    chunks: dict[str, set[str]] = {}
    for idx in indices:
        chunks.setdefault(f"chunk-{idx // size:03d}", set()).add(f"episode_{idx:06d}.mp4")
    required_cameras = cameras - set(skipped_cameras)
    videos_dir = root / "videos"
    if not required_cameras and not os.path.lexists(videos_dir):
        return {
            f"videos/{chunk}/{camera}": (len(files), 0)
            for chunk, files in chunks.items()
            for camera in sorted(cameras)
        }
    videos = _dir(videos_dir)
    present_chunks = {p.name for p in videos.iterdir()}
    if required_cameras:
        _require(present_chunks == chunks.keys(), f"视频分块集合不符：{videos}")
    else:
        _require(present_chunks <= chunks.keys(), f"视频分块集合越界：{videos}")
    path_sizes = {}
    for chunk, files in chunks.items():
        if chunk not in present_chunks:
            for camera in sorted(cameras):
                path_sizes[f"videos/{chunk}/{camera}"] = (len(files), 0)
            continue
        folder = _dir(videos / chunk)
        present_cams = {p.name for p in folder.iterdir()}
        if skipped_cameras:
            _require(
                required_cameras <= present_cams <= cameras,
                f"相机目录集合不符：{folder}",
            )
        else:
            _require(present_cams == cameras, f"相机目录集合不符：{folder}")
        for camera in sorted(cameras):
            if camera in skipped_cameras:
                if camera in present_cams:
                    stream = _dir(folder / camera)
                    _require(not any(stream.iterdir()), f"跳过深度的相机目录残留文件：{stream}")
                path_sizes[f"videos/{chunk}/{camera}"] = (len(files), 0)
                continue
            stream = _dir(folder / camera)
            actual = {p.name: _file(p).st_size for p in stream.iterdir()}
            _require(actual.keys() == files and all(actual.values()), f"视频缺失、为空或有额外文件：{stream}")
            path_sizes[stream.relative_to(root).as_posix()] = (len(actual), sum(actual.values()))
    return path_sizes


def _parquet(root: Path, info: dict, indices: dict[int, int], forbidden: set[str]) -> None:
    import pyarrow.parquet as pq

    _dir(root / "data")
    for idx, length in indices.items():
        path = root / DATA.format(episode_chunk=idx // info["chunks_size"], episode_index=idx)
        _dir(path.parent)
        _file(path)
        with pq.ParquetFile(path) as footer:
            _require(footer.metadata.num_rows == length, f"Parquet 帧数与元数据不符：{path}")
            _require(not forbidden.intersection(footer.schema_arrow.names), f"Parquet 还含深度列，拒绝修改：{path}")


def _plan(root: Path):
    info, episodes, indices, depth, rgb = _meta(root)
    if not depth:
        return None
    size = info["chunks_size"]
    skipped = (root / SKIPPED_DEPTH_MARKER).is_file()
    skipped_set = depth if skipped else frozenset()
    if root.name == "lite_depth_patch" and not os.path.lexists(root / "data"):
        entries = {p.name for p in root.iterdir() if p.name != SKIPPED_DEPTH_MARKER}
        _require(
            entries == {"meta", "videos"} or (skipped and entries == {"meta"}),
            "补包不是预期的独立深度目录",
        )
        lite = root.with_name("lite")
        other, base_episodes, base_indices, base_depth, base_rgb = _meta(lite)
        _require(
            not base_depth and rgb == base_rgb and episodes == base_episodes,
            "补包与同级 lite 的通道或集元数据不一致",
        )
        _require(
            all(info.get(k) == other.get(k) for k in ("robot_type", "fps", "total_frames", "episode_ids")),
            "补包与同级 lite 的机器人、帧或集身份不一致",
        )
        _require(
            {k: v for k, v in info["features"].items() if k not in depth} == other["features"],
            "补包与同级 lite 的保留特征不一致",
        )
        _videos(lite, base_indices, other["chunks_size"], base_rgb)
        _parquet(lite, other, base_indices, depth)
        paths = _videos(root, indices, size, depth, skipped_cameras=skipped_set)
        return "patch", paths, {}

    paths = _videos(root, indices, size, depth | rgb, skipped_cameras=skipped_set)
    _parquet(root, info, indices, depth)
    meta = root / "meta"
    _require(not os.path.lexists(meta / "stats.json"), f"存在额外全局统计，拒绝修改：{meta / 'stats.json'}")
    rows = _rows(meta / STATS)
    _require(
        len(rows) == len(indices) and {r["episode_index"] for r in rows} == indices.keys(),
        "统计不是每集恰好一条",
    )
    for row in rows:
        row["stats"] = {k: v for k, v in row["stats"].items() if k not in depth}
    info["features"] = {k: v for k, v in info["features"].items() if k not in depth}
    info["total_videos"] = len(indices) * len(rgb)
    return (
        "dataset",
        {k: v for k, v in paths.items() if k.rsplit("/", 1)[1] in depth},
        {
            INFO: (json.dumps(info, indent=2, ensure_ascii=False) + "\n").encode(),
            STATS: "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode(),
        },
    )


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _move(source: Path, dest: Path) -> None:
    _require(not os.path.lexists(dest), f"目标已存在：{dest}")
    os.rename(source, dest)
    _sync(dest.parent)
    if source.parent != dest.parent:
        _sync(source.parent)


def _atomic(dest: Path, contents: bytes, attributes: Path | None = None) -> None:
    fd, name = tempfile.mkstemp(prefix=".depth-tmp-", dir=dest.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(contents)
            if attributes is not None:
                mode = _file(attributes)
                current = os.fstat(stream.fileno())
                if (mode.st_uid, mode.st_gid) != (current.st_uid, current.st_gid):
                    os.fchown(stream.fileno(), mode.st_uid, mode.st_gid)
                shutil.copystat(attributes, tmp)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, dest)
        _sync(dest.parent)
    finally:
        tmp.unlink(missing_ok=True)


def _stream_signature(folder: Path):
    _dir(folder)
    names = {}
    for file in sorted(folder.iterdir()):
        _require(re.fullmatch(r"episode_[0-9]{6,}\.mp4", file.name), f"不是预期深度视频：{file}")
        st = _file(file)
        names[file.name] = [st.st_ino, st.st_size, st.st_mtime_ns]
    _require(names, f"没有深度视频：{folder}")
    return names


def _apply(root: Path, backup: Path, plan) -> None:
    kind, paths, changes = plan
    skipped = (root / SKIPPED_DEPTH_MARKER).is_file()
    if skipped:
        signatures = {rel: {} for rel in paths}
        backup.mkdir(mode=0o700)
        _sync(backup.parent)
        if kind == "dataset":
            for name, contents in changes.items():
                original = root / "meta" / name
                _atomic(backup / f"old-{name}", original.read_bytes(), original)
                _atomic(backup / f"new-{name}", contents)
            (backup / "streams").mkdir()
            _sync(backup)
        manifest = {"version": 2, "root": str(root), "kind": kind, "moves": list(paths), "signatures": signatures}
        _atomic(backup / "manifest.json", json.dumps(manifest).encode())
        _atomic(backup / PURGE_MARKER, b"done\n")
        if kind == "patch":
            shutil.rmtree(root)
            _sync(backup.parent)
        else:
            for rel in paths:
                target = root / rel
                if target.is_dir():
                    target.rmdir()
                    _sync(target.parent)
            for name, contents in changes.items():
                dest = root / "meta" / name
                _atomic(dest, contents, dest)
            (root / SKIPPED_DEPTH_MARKER).unlink(missing_ok=True)
            _sync(root)
        print(f"已剔除深度元数据（解压阶段已跳过深度视频写入）。备份：{backup}", flush=True)
        return

    signatures = {rel: _stream_signature(root / rel) for rel in paths}
    backup.mkdir(mode=0o700)
    _sync(backup.parent)
    if kind == "dataset":
        for name, contents in changes.items():
            original = root / "meta" / name
            _atomic(backup / f"old-{name}", original.read_bytes(), original)
            _atomic(backup / f"new-{name}", contents)
        (backup / "streams").mkdir()
        _sync(backup)
    manifest = {"version": 2, "root": str(root), "kind": kind, "moves": list(paths), "signatures": signatures}
    _atomic(backup / "manifest.json", json.dumps(manifest).encode())
    if kind == "patch":
        _move(root, backup / "original")
    else:
        for i, rel in enumerate(paths):
            _move(root / rel, backup / "streams" / str(i))
        for name, contents in changes.items():
            dest = root / "meta" / name
            _atomic(dest, contents, dest)
    print(f"已隔离；未永久删除。备份：{backup}", flush=True)


def _restore(root: Path, backup: Path) -> None:
    _dir(backup)
    _require(not os.path.lexists(backup / PURGE_MARKER), f"已开始永久删除，不能恢复：{backup}")
    manifest = _json(backup / "manifest.json")
    _require(manifest.get("version") in (1, 2) and manifest.get("root") == str(root), "备份清单版本或子集路径不符")
    if manifest["kind"] == "patch":
        _require(root.name == "lite_depth_patch", "这不是受支持的补包目录")
        _move(_dir(backup / "original"), root)
    else:
        _require(manifest["kind"] == "dataset", "未知的备份模式")
        moves = manifest["moves"]
        _require(
            moves and len(set(moves)) == len(moves) and all(MOVE.fullmatch(m) for m in moves),
            "备份的相机目录清单无效",
        )
        _dir(root)
        _dir(root / "videos")
        streams = _dir(backup / "streams")
        meta = _dir(root / "meta")
        files = []
        for name in (INFO, STATS):
            prev = backup / f"old-{name}"
            after = backup / f"new-{name}"
            dest = meta / name
            for path in (prev, after, dest):
                _file(path)
            current, original = dest.read_bytes(), prev.read_bytes()
            _require(current in (original, after.read_bytes()), f"元数据之后已被修改，不覆盖：{dest}")
            files.append((dest, prev, original, current != original))
        pending = []
        for i, rel in enumerate(moves):
            dest = root / rel
            _dir(dest.parent)
            src = streams / str(i)
            present = os.path.lexists(src), os.path.lexists(dest)
            _require(present in ((True, False), (False, True)), f"备份和源目录冲突或均缺失：{dest}")
            _dir(src if present[0] else dest)
            if present[0]:
                pending.append((src, dest))
        for src, dest in pending:
            _move(src, dest)
        for dest, prev, original, changed in files:
            if changed:
                _atomic(dest, original, prev)
    print(f"已恢复。清单保留在：{backup}", flush=True)


@contextlib.contextmanager
def _exclusive(parent: Path):
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _backup(root: Path) -> Path:
    return root.with_name(f".{root.name}{BACKUP_SUFFIX}")


def _discover(root: Path):
    datasets, backups, blocked = set(), set(), {}
    stack = [_dir(root)]
    while stack:
        here = stack.pop()
        entries = {p.name: p for p in here.iterdir()}
        meta = entries.get("meta")
        data = entries.get("data")
        wrapped = data is not None and not data.is_symlink() and (data / "meta").exists()
        for name in entries:
            if name.startswith(".") and name.endswith(BACKUP_SUFFIX) and len(name) > len(BACKUP_SUFFIX) + 1:
                backups.add(here / name[1 : -len(BACKUP_SUFFIX)])
        if meta is not None:
            if wrapped:
                blocked[here] = "同时存在 meta 和 data/meta，不能确定子集根目录"
            elif not meta.is_symlink() and os.path.lexists(meta / INFO):
                datasets.add(here)
            else:
                blocked[here] = "缺少可确认的 meta/info.json"
            continue
        if "videos" in entries or (here.name == "lite_depth_patch" and not wrapped):
            blocked[here] = "有视频或深度补包目录，但没有 meta/info.json；未处理"
        for name, path in sorted(entries.items(), reverse=True):
            if name.startswith(".") or name in {"videos", "meta"}:
                continue
            if name == "data" and not wrapped:
                continue
            if path.is_symlink():
                if path.is_dir() or name == "lite_depth_patch":
                    blocked[path] = "不跟随目录软链接"
            elif path.is_dir():
                stack.append(path)
    return datasets, backups, blocked


def _purge_payload(root: Path, backup: Path, *, permanent: bool = True):
    _dir(backup)
    marker = backup / PURGE_MARKER
    manifest = _json(backup / "manifest.json")
    _require(manifest.get("version") in (1, 2) and manifest.get("root") == str(root), f"备份清单不匹配：{backup}")
    _require(not permanent or manifest["version"] == 2, f"旧版备份缺少文件身份记录，不执行永久删除：{backup}")
    signatures = manifest.get("signatures", {})
    moves = manifest["moves"]
    _require(
        moves and len(set(moves)) == len(moves) and all(MOVE.fullmatch(m) for m in moves),
        f"备份目录清单无效：{backup}",
    )
    if os.path.lexists(marker):
        _file(marker)
        _require(marker.read_text() == "done\n", f"此前的永久删除未完成，需人工核对：{backup}")
        if manifest["kind"] == "patch":
            _require(not os.path.lexists(root), f"深度补包在永久删除后重新出现：{root}")
        else:
            _require(all(not os.path.lexists(root / rel) for rel in moves), f"深度目录在永久删除后重新出现：{root}")
        return None
    if manifest["kind"] == "patch":
        _require(root.name == "lite_depth_patch" and not os.path.lexists(root), f"补包未完整隔离或已恢复：{root}")
        original = _dir(backup / "original")
        _require({p.name for p in original.iterdir()} == {"meta", "videos"}, f"备份不是独立补包：{backup}")
        info, _, indices, depth, _ = _meta(original)
        _require(
            _videos(original, indices, info["chunks_size"], depth).keys() == set(moves),
            f"补包深度视频与清单不一致：{backup}",
        )
        lite = root.with_name("lite")
        _file(_dir(_dir(lite) / "meta") / INFO)
        if manifest["version"] == 2:
            for rel in moves:
                _require(_stream_signature(original / rel) == signatures[rel], f"备份视频与原身份不一致：{original / rel}")
        return original / "videos"

    _require(manifest["kind"] == "dataset", f"备份模式不支持：{backup}")
    _dir(root)
    _dir(root / "videos")
    meta = _dir(root / "meta")
    for name in (INFO, STATS):
        dest, staged = meta / name, backup / f"new-{name}"
        _file(dest)
        _file(staged)
        _require(dest.read_bytes() == staged.read_bytes(), f"元数据未完成写入或已改动：{dest}")
    source = _dir(backup / "streams")
    _require(
        {p.name for p in source.iterdir()} == {str(i) for i in range(len(moves))},
        f"备份视频目录与清单不一致：{source}",
    )
    old = _json(backup / f"old-{INFO}")
    live = _json(meta / INFO)
    for i, rel in enumerate(moves):
        target = root / rel
        _dir(target.parent)
        _require(not os.path.lexists(target), f"原深度目录仍存在：{target}")
        camera = target.name
        _require(camera in old["features"] and camera not in live["features"], f"相机未从特征中移除：{camera}")
        folder = _dir(source / str(i))
        actual = _stream_signature(folder)
        if manifest["version"] == 2:
            _require(actual == signatures[rel], f"备份视频与原身份不一致：{folder}")
    return source


def _purge(root: Path, backup: Path, payload: Path, *, remove_backup_dir: bool = False) -> None:
    _require(shutil.rmtree.avoids_symlink_attacks, "当前 Python 不支持防软链接替换的目录删除")
    marker = backup / PURGE_MARKER
    _atomic(marker, b"started\n")
    shutil.rmtree(payload)
    _sync(payload.parent)
    _atomic(marker, b"done\n")
    if remove_backup_dir:
        shutil.rmtree(backup)
        _sync(backup.parent)
    print(f"[已永久删除] {root}", flush=True)


def _declares_depth(info: dict) -> bool:
    features = info["features"]
    _require(isinstance(features, dict) and features, "没有可识别的特征定义")
    return any(
        DEPTH.fullmatch(k)
        or k.endswith(".depth")
        or any(
            v is True
            for source in ("info", "video_info")
            for name, v in (f.get(source) or {}).items()
            if name in ("video.is_depth_map", "is_depth_map")
        )
        for k, f in features.items()
    )


def run_remove_depth(
    root: Path,
    *,
    batch: bool = False,
    skip_blocked: bool = False,
    apply: bool = False,
    restore: bool = False,
    purge: bool = False,
    confirm_permanent: bool = False,
    remove_backup_dir: bool = False,
    reporter: EventReporter | None = None,
) -> int:
    """执行深度剔除、恢复或永久删除。"""
    rep = reporter or EventReporter()
    _require(
        root.is_absolute() and root.name and not root.name.startswith(".") and root == root.resolve(),
        "请提供无软链接、无 .. 的绝对路径",
    )
    _require(not root.is_relative_to("/mnt/datasets"), "不允许操作 /mnt/datasets 导航层")

    if not batch:
        backup = _backup(root)
        with _exclusive(root.parent) if apply or restore else contextlib.nullcontext():
            if restore:
                _restore(root, backup)
                return 0
            _require(not os.path.lexists(backup), f"已有备份或中断现场，请先检查：{backup}")
            plan = _plan(root)
            if plan is None:
                print(f"没有需剔除的深度视频：{root}")
                return 0
            kind, paths, _ = plan
            print(f"子集：{root}\n模式：{'独立深度补包' if kind == 'patch' else '完整子集'}")
            print("深度通道：" + ", ".join(sorted({p.rsplit("/", 1)[1] for p in paths})))
            print(f"视频：{sum(n for n, _ in paths.values())} 个，{sum(b for _, b in paths.values()) / 2**30:.2f} GiB")
            print(f"备份路径：{backup}", flush=True)
            if apply:
                _apply(root, backup, plan)
            else:
                print("只预览，未写入。确认并停掉读写作业后，才加 --apply。")
            return 0

    with _exclusive(root) if apply or confirm_permanent else contextlib.nullcontext():
        datasets, backups, blocked = _discover(root)
        ready = []
        videos = size = clean = done = 0
        if purge:
            blocked = {}
            for child in sorted(backups):
                try:
                    if _purge_payload(child, _backup(child)) is not None:
                        ready.append((child, None))
                        print(f"[可永久删除深度视频] {_backup(child)}", flush=True)
                    elif remove_backup_dir and _backup(child).is_dir():
                        ready.append((child, "BACKUP_DIR_ONLY"))
                        print(f"[可清理残余备份外壳] {_backup(child)}", flush=True)
                except ERRORS as exc:
                    blocked[child] = str(exc)
        else:
            for child in sorted(datasets | backups):
                if child in blocked:
                    continue
                try:
                    if child in backups:
                        _purge_payload(child, _backup(child), permanent=False)
                        done += 1
                        continue
                    info = _json(_dir(child / "meta") / INFO)
                    if info.get("codebase_version") != "v2.1":
                        _require(
                            not _declares_depth(info),
                            f"版本 {info.get('codebase_version')} 声明深度但不支持修改",
                        )
                        clean += 1
                        continue
                    plan = _plan(child)
                    if plan is None:
                        clean += 1
                        continue
                    kind, paths, _ = plan
                    n = sum(count for count, _ in paths.values())
                    b = sum(count for _, count in paths.values())
                    ready.append((child, plan))
                    videos += n
                    size += b
                    print(f"[可处理] {child}：{n} 个深度视频（{'补包' if kind == 'patch' else '完整子集'}）", flush=True)
                except ERRORS as exc:
                    blocked[child] = str(exc)

        for child, reason in sorted(blocked.items()):
            print(f"[未处理] {child}：{reason}", flush=True)
        if purge:
            print(f"待永久删除的深度备份：{len(ready)}；受阻：{len(blocked)}。", flush=True)
        else:
            print(
                f"可处理：{len(ready)} 个子集、{videos} 个深度视频、{size / 2**30:.2f} GiB；"
                f"未声明深度：{clean}；已隔离或已删除：{done}；受阻：{len(blocked)}。",
                flush=True,
            )
        if not (apply or (purge and confirm_permanent)):
            print("仅预览，未写入。不会解压、改写归档或跟随目录链接。")
            return 2 if blocked else 0

        _require(not blocked or skip_blocked, "存在受阻子集；未写入。仅想处理可验证的子集时，加 --skip-blocked")
        _require(ready or clean or done or backups, "没有找到可操作的子集或本脚本的备份")
        count = 0
        for child, cached_plan in ready:
            backup = _backup(child)
            with _exclusive(child.parent) if child.parent != root else contextlib.nullcontext():
                if purge:
                    if cached_plan == "BACKUP_DIR_ONLY":
                        shutil.rmtree(backup)
                        _sync(backup.parent)
                        print(f"[已清理备份目录] {backup}", flush=True)
                    else:
                        payload = _purge_payload(child, backup)
                        _require(payload is not None, f"备份状态在预检后发生变化：{backup}")
                        _purge(child, backup, payload, remove_backup_dir=remove_backup_dir)
                else:
                    _require(not os.path.lexists(backup), f"备份在预检后出现：{backup}")
                    plan = cached_plan if cached_plan is not None else _plan(child)
                    _require(plan is not None, "预检后子集已发生变化")
                    _apply(child, backup, plan)
                count += 1
                rep.progress("remove-depth", count, len(ready))
        print(f"批量完成 {count}/{len(ready)} 个；受阻且保留原状 {len(blocked)} 个。", flush=True)
        return 2 if blocked else 0
