"""已覆盖存储路径索引（纯内存/纯 DB 查询，无文件系统 I/O）。

供 F1 存储发现同步、数据集归并与一致性面板共用，统一判断存储根上的目录或文件是否已被
现有导航入口（链接目标或数据块路径）覆盖，以及归属哪些 dataset_id。
"""

import posixpath
from collections.abc import Iterable, Mapping
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session


def normalize_storage_path(path: str | Path) -> str:
    """对绝对 POSIX 路径做词法规范化（不 resolve 软链接、不访问磁盘）。"""
    raw = str(path).strip()
    if not raw or not raw.startswith("/") or "\x00" in raw:
        return ""
    return posixpath.normpath(raw)


def _iter_ancestors(norm_path: str) -> Iterable[str]:
    """从 norm_path 自身向上依次枚举所有 POSIX 祖先路径（含自身与 '/'）。"""
    current: str = norm_path
    while True:
        yield current
        if current == "/":
            break
        parent: str = posixpath.dirname(current)
        if parent == current:
            break
        current = parent


class CoveredPathIndex:
    """规范化已覆盖路径集合，O(路径深度) 判断覆盖关系与覆盖方 dataset_id。

    覆盖语义：
    - 若路径 P 在索引中，则 P 自身及其任意子路径 P/child 均视为被覆盖（is_covered 为 True）；
    - 同前缀兄弟路径（如 /mnt/d/foo 与 /mnt/d/foo_2）不互相覆盖；
    - has_covered_descendant(dir) 判断 dir 之下是否存在被覆盖的子路径（供扫描决定是否继续下钻）。
    """

    def __init__(
        self,
        exact_paths: frozenset[str],
        owners: Mapping[str, frozenset[str]],
        strict_ancestors: frozenset[str],
        descendant_owners: Mapping[str, frozenset[str]],
    ) -> None:
        self._exact_paths = exact_paths
        self._owners = dict(owners)
        self._strict_ancestors = strict_ancestors
        self._descendant_owners = dict(descendant_owners)

    @classmethod
    def empty(cls) -> "CoveredPathIndex":
        """构造空索引。"""
        return cls(frozenset(), {}, frozenset(), {})

    @classmethod
    def from_pairs(cls, pairs: Iterable[tuple[str | Path, str | None]]) -> "CoveredPathIndex":
        """从 (存储绝对路径, dataset_id 或 None) 序列构建不可变索引。"""
        exact_set: set[str] = set()
        owner_sets: dict[str, set[str]] = {}
        strict_ancestors: set[str] = set()
        descendant_owner_sets: dict[str, set[str]] = {}

        for raw_path, dataset_id in pairs:
            norm = normalize_storage_path(raw_path)
            if not norm:
                continue
            exact_set.add(norm)
            if dataset_id is not None and dataset_id:
                owner_sets.setdefault(norm, set()).add(dataset_id)
            parent: str = posixpath.dirname(norm)
            while parent != norm:
                strict_ancestors.add(parent)
                if dataset_id is not None and dataset_id:
                    descendant_owner_sets.setdefault(parent, set()).add(dataset_id)
                if parent == "/":
                    break
                next_parent: str = posixpath.dirname(parent)
                if next_parent == parent:
                    break
                parent = next_parent

        return cls(
            exact_paths=frozenset(exact_set),
            owners={k: frozenset(v) for k, v in owner_sets.items()},
            strict_ancestors=frozenset(strict_ancestors),
            descendant_owners={k: frozenset(v) for k, v in descendant_owner_sets.items()},
        )

    @classmethod
    def from_mapping(
        cls, dataset_to_paths: Mapping[str, Iterable[str | Path]]
    ) -> "CoveredPathIndex":
        """从 {dataset_id: [path, ...]} 映射构建不可变索引。"""
        return cls.from_pairs(
            (path, dataset_id) for dataset_id, paths in dataset_to_paths.items() for path in paths
        )

    @classmethod
    def from_session(cls, session: Session) -> "CoveredPathIndex":
        """直接从索引表（dataset_links、dataset_sources）构建当前已覆盖路径索引。

        使用原生 SQL 查询索引表，避免反向导入 rdp.jobs 破坏分层边界。
        """
        pairs: list[tuple[str, str | None]] = []
        link_rows = session.execute(
            text(
                "SELECT e.dataset_id, l.source_path, l.observed_target "
                "FROM dataset_links l "
                "JOIN dataset_entries e ON e.path = l.entry_path"
            )
        ).all()
        for dataset_id, source_path, observed_target in link_rows:
            if isinstance(source_path, str) and source_path.startswith("/"):
                pairs.append((source_path, dataset_id if isinstance(dataset_id, str) else None))
            if isinstance(observed_target, str) and observed_target.startswith("/"):
                pairs.append((observed_target, dataset_id if isinstance(dataset_id, str) else None))

        source_rows = session.execute(
            text(
                "SELECT e.dataset_id, s.direct_path "
                "FROM dataset_sources s "
                "JOIN dataset_entries e ON e.path = s.entry_path"
            )
        ).all()
        for dataset_id, direct_path in source_rows:
            if isinstance(direct_path, str) and direct_path.startswith("/"):
                pairs.append((direct_path, dataset_id if isinstance(dataset_id, str) else None))

        return cls.from_pairs(pairs)

    @property
    def paths(self) -> frozenset[str]:
        """索引中登记的全部规范化绝对路径集合。"""
        return self._exact_paths

    def is_covered(self, path: str | Path) -> bool:
        """判断 path 自身或其任意 POSIX 祖先路径是否已在覆盖索引中。"""
        norm = normalize_storage_path(path)
        if not norm:
            return False
        return any(candidate in self._exact_paths for candidate in _iter_ancestors(norm))

    def covering_dataset_ids(self, path: str | Path) -> frozenset[str]:
        """返回覆盖 path（自身或任一祖先）的全部 dataset_id 集合；未覆盖返回空集。"""
        norm = normalize_storage_path(path)
        if not norm:
            return frozenset()
        found: set[str] = set()
        for candidate in _iter_ancestors(norm):
            owners = self._owners.get(candidate)
            if owners:
                found.update(owners)
        return frozenset(found)

    def has_covered_descendant(self, path: str | Path) -> bool:
        """判断 path 严格之下是否存在被覆盖的子路径。"""
        norm = normalize_storage_path(path)
        if not norm:
            return False
        return norm in self._strict_ancestors

    def descendant_dataset_ids(self, path: str | Path) -> frozenset[str]:
        """返回 path 严格之下所有已覆盖子路径所属的 dataset_id 集合。"""
        norm = normalize_storage_path(path)
        if not norm:
            return frozenset()
        return self._descendant_owners.get(norm, frozenset())

    def __len__(self) -> int:
        return len(self._exact_paths)

    def __bool__(self) -> bool:
        return bool(self._exact_paths)
