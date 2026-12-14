"""AgiBot World 原生数据的目录约定。

    <raw_root>/task_info/task_<任务>.json
    <raw_root>/observations/<任务>/*.tar          （归档，内部是 <episode>/videos|depth/...）
    <raw_root>/proprio_stats/*.tar                （所有任务共用，内部是 <任务>/<episode>/proprio_stats.h5）
    <extracted_root>/observations/<任务>/<episode>/{videos,depth}/
    <extracted_root>/proprio_stats/<任务>/<episode>/proprio_stats.h5

extracted_root 默认等于 raw_root（就地解压）。
本体感知没解压时，直接按索引偏移读共用归档里的 h5（见 archive.py），不用解压。
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from . import fsio
from .report import ToolError


@dataclass(frozen=True)
class ProprioRef:
    """一集 h5 的位置：解压出来的文件（offset 为 None），或共用归档里的一段。"""

    path: str
    offset: int | None
    size: int

    def read(self) -> bytes:
        if self.offset is None:
            return fsio.read_bytes(self.path)
        return fsio.read_range(self.path, self.offset, self.size)

    def to_dict(self) -> dict:
        return {"path": self.path, "offset": self.offset, "size": self.size}


@dataclass(frozen=True)
class Layout:
    raw_root: Path
    extracted_root: Path
    # 共用归档索引的缓存目录；None 表示 <extracted_root>/.agibot2lerobot/tar_index
    index_cache: Path | None = None
    # 本体感知没解压时是否直接读归档
    read_archives: bool = True
    _archived: dict = field(default_factory=dict, compare=False, repr=False)

    @classmethod
    def create(cls, raw_root: str | Path, extracted_root: str | Path | None = None,
               index_cache: str | Path | None = None, read_archives: bool = True) -> "Layout":
        raw = Path(raw_root).resolve()
        if not (raw / "task_info").is_dir():
            raise ToolError(f"{raw} 下没有 task_info/，不是 AgiBot World 数据集根目录")
        return cls(raw, Path(extracted_root).resolve() if extracted_root else raw,
                   Path(index_cache).resolve() if index_cache else None, read_archives)

    @property
    def index_dir(self) -> Path:
        if self.index_cache is not None:
            return self.index_cache
        if self.extracted_root != self.raw_root:
            return self.extracted_root / ".agibot2lerobot" / "tar_index"
        cache_base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        return cache_base / "agibot2lerobot" / "tar_index"

    # ---- 任务 ----
    def task_ids(self) -> list[str]:
        ids = []
        for name in fsio.listdir(self.raw_root / "task_info"):
            match = re.fullmatch(r"task_(\d+)\.json", name)
            if match:
                ids.append(match.group(1))
        return sorted(ids, key=int)

    def resolve_tasks(self, requested: list[str]) -> list[str]:
        known = self.task_ids()
        if [r.lower() for r in requested] == ["all"]:
            return known
        unknown = [r for r in requested if r not in known]
        if unknown:
            raise ToolError(f"task_info/ 里没有这些任务：{', '.join(unknown)}")
        return sorted(set(requested), key=int)

    def task_info(self, task_id: str) -> list[dict]:
        entries = fsio.read_json(self.raw_root / "task_info" / f"task_{task_id}.json")
        if not entries:
            raise ToolError(f"task_{task_id}.json 是空的")
        return entries

    def _duplicate_slugs(self) -> set[str]:
        """扫描 raw_root/task_info 下全部任务，找出在多个任务间重复出现的 task_name slug。"""
        cached = self._archived.get("_dup_slugs")
        if cached is not None:
            return cached
        counts: dict[str, int] = {}
        for tid in self.task_ids():
            try:
                entries = self.task_info(tid)
                slug = task_slug(str(entries[0].get("task_name", "")))
                counts[slug] = counts.get(slug, 0) + 1
            except Exception as error:  # noqa: BLE001  读盘/NFS 故障不得静默吞掉导致同名消歧失效
                if fsio.is_infra_io_error(error):
                    raise
                continue
        dups = {slug for slug, count in counts.items() if count > 1}
        self._archived["_dup_slugs"] = dups
        return dups

    def dataset_name(self, task_id: str, naming_mode: str = "conflict-id",
                     task_name: str | None = None) -> str:
        """按命名策略生成任务数据集目录名。

        naming_mode:
        - "conflict-id"（默认，对齐 agibot_world_2026）：全局唯一的 task_name 直接用 <slug>；
          仅在多个任务共用同名 task_name 时追加 __task_<ID> 消歧。
        - "always-id"：所有任务一律命名为 <slug>__task_<ID>。
        - "plain"：一律只用 <slug>（若同一批转换存在重名任务，由调用方拦截报错）。
        """
        if naming_mode not in ("conflict-id", "always-id", "plain"):
            raise ToolError(f"不支持的命名模式：{naming_mode}（只支持 conflict-id、always-id、plain）")
        if task_name is None:
            task_name = str(self.task_info(task_id)[0].get("task_name", ""))
        slug = task_slug(task_name)
        if naming_mode == "always-id":
            return f"{slug}__task_{task_id}"
        if naming_mode == "plain":
            return slug
        return f"{slug}__task_{task_id}" if slug in self._duplicate_slugs() else slug

    # ---- 归档 ----
    def observation_tars(self, task_id: str) -> list[Path]:
        folder = self.raw_root / "observations" / task_id
        return [folder / n for n in fsio.listdir(folder) if n.endswith(".tar")]

    def proprio_tars(self) -> list[Path]:
        folder = self.raw_root / "proprio_stats"
        return [folder / n for n in fsio.listdir(folder) if n.endswith(".tar")]

    # ---- 已解压的 episode（extracted_root 优先，未命中时回退只读 raw_root 已展开目录） ----
    def observation_dir(self, task_id: str, episode_id: str) -> Path:
        ext = self.extracted_root / "observations" / task_id / episode_id
        if self.extracted_root != self.raw_root and not ext.is_dir():
            raw_dir = self.raw_root / "observations" / task_id / episode_id
            if raw_dir.is_dir():
                return raw_dir
        return ext

    def proprio_file(self, task_id: str, episode_id: str) -> Path:
        ext = self.extracted_root / "proprio_stats" / task_id / episode_id / "proprio_stats.h5"
        if self.extracted_root != self.raw_root and not ext.is_file():
            raw_file = self.raw_root / "proprio_stats" / task_id / episode_id / "proprio_stats.h5"
            if raw_file.is_file():
                return raw_file
        return ext

    def observation_episode_ids(self, task_id: str) -> set[str]:
        roots = (self.extracted_root, self.raw_root) if self.extracted_root != self.raw_root else (self.extracted_root,)
        return {n for r in roots for n in fsio.listdir(r / "observations" / task_id) if n.isdigit()}

    def proprio_extracted_ids(self, task_id: str) -> set[str]:
        roots = (self.extracted_root, self.raw_root) if self.extracted_root != self.raw_root else (self.extracted_root,)
        return {n for r in roots for n in fsio.listdir(r / "proprio_stats" / task_id) if n.isdigit()}

    def proprio_archived(self, task_id: str, reporter=None) -> dict:
        """{episode: (归档, 成员)}；第一次调用会读（必要时建立）索引。"""
        if not self.read_archives:
            return {}
        if task_id not in self._archived:
            from .archive import proprio_members
            from .report import Reporter

            self._archived[task_id] = proprio_members(self.proprio_tars(), self.index_dir, task_id,
                                                      reporter or Reporter())
        return self._archived[task_id]

    def proprio_episode_ids(self, task_id: str, reporter=None) -> set[str]:
        """有本体感知的集：已解压的，加上（允许且必要时）共用归档里有的。"""
        extracted = self.proprio_extracted_ids(task_id)
        observed = self.observation_episode_ids(task_id)
        if observed and observed <= extracted:
            return extracted
        return extracted | set(self.proprio_archived(task_id, reporter))

    def proprio_ref(self, task_id: str, episode_id: str) -> ProprioRef | None:
        """优先用解压出来的文件，没有再找归档；都没有返回 None。"""
        path = self.proprio_file(task_id, episode_id)
        try:
            return ProprioRef(str(path), None, os.lstat(path).st_size)
        except FileNotFoundError:
            pass
        found = self.proprio_archived(task_id).get(episode_id)
        if found is None:
            return None
        tar_path, member = found
        return ProprioRef(str(tar_path), member.offset, member.size)


def task_slug(task_name: str) -> str:
    """将 task_name 规范化为小写下划线标识符（与 agibot_world_2026 目录命名风格一致）。"""
    ascii_name = unicodedata.normalize("NFKD", task_name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", ascii_name).strip("_") or "unnamed_task"


def dataset_name(task_name: str, task_id: str | None = None, *, with_task_id: bool = True) -> str:
    """由任务名生成目录名；with_task_id=True 时带 __task_<ID>，False 时只用规范化任务名。"""
    slug = task_slug(task_name)
    if with_task_id and task_id is not None:
        return f"{slug}__task_{task_id}"
    return slug
