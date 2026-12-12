"""分类候选的纯投影（M1.5-03）；词表只在 datasets.vocabulary 维护，不读取文件。"""

from collections import Counter

from rdp.jobs.dataset_browser.schemas import (
    DatasetListItem,
    FilterOption,
    SceneOption,
    VocabularyTerm,
)
from rdp.jobs.datasets import vocabulary


def options(
    values: tuple[tuple[str, ...], ...],
    terms: tuple[vocabulary.VocabularyTerm, ...],
    custom_terms: tuple[vocabulary.VocabularyTerm, ...] = (),
) -> tuple[FilterOption, ...]:
    """按数据集去重计数；合并内置词表、预建自定义词表与数据集实际出现的编码，未标注最后。"""
    counts: dict[str, int] = {}
    for row in values:
        for code in set(row):
            counts[code] = counts.get(code, 0) + 1
    builtin_codes = {term.code for term in terms}
    dedup_custom = tuple(term for term in custom_terms if term.code not in builtin_codes)
    custom_map = {term.code: term.name for term in dedup_custom}
    extra_codes = sorted((set(counts.keys()) | set(custom_map.keys())) - builtin_codes)
    return (
        tuple(
            FilterOption(value=term.code, label=term.name, count=counts.get(term.code, 0))
            for term in terms
        )
        + tuple(
            FilterOption(
                value=code,
                label=custom_map.get(code, code),
                count=counts.get(code, 0),
            )
            for code in extra_codes
        )
        + (
            FilterOption(
                value=vocabulary.UNLABELED,
                label=vocabulary.UNLABELED_NAME,
                count=sum(not row for row in values),
            ),
        )
    )


def terms(values: tuple[vocabulary.VocabularyTerm, ...]) -> tuple[VocabularyTerm, ...]:
    """把领域常量投影成 OpenAPI 响应，不让页面再维护一份编码表。"""
    return tuple(VocabularyTerm(code=term.code, name=term.name) for term in values)


_FORMAT_LABELS = {
    "mcap": "MCAP",
    "archives": "压缩归档 (tar/tar.gz)",
    "hdf5": "HDF5",
    "agibot_native": "AgiBot 原生",
    "pika_native": "Pika 原生",
}


def format_term(
    fmt: str | None, version: str | None, codebase_version: str | None
) -> VocabularyTerm | None:
    """版本是数据块属性。只有 LeRobot 允许用元信息中的代码库版本补值。"""
    fmt = (fmt or "").strip()
    if not fmt:
        return None
    if fmt in _FORMAT_LABELS:
        return VocabularyTerm(code=fmt, name=_FORMAT_LABELS[fmt])
    ver = (version or "").strip()
    label = fmt
    if fmt == "lerobot":
        label = "LeRobot"
        ver = (ver or (codebase_version or "").strip()).removeprefix("v")
    return VocabularyTerm(
        code=f"{fmt}:{ver}" if ver else fmt, name=f"{label} {ver}" if ver else label
    )


def format_options(items: tuple[DatasetListItem, ...]) -> tuple[FilterOption, ...]:
    """同一套的重复格式只计一次。无版本 LeRobot 筛选覆盖所有版本。"""
    labels = {term.code: term.name for item in items for term in item.formats}
    counts = Counter(term.code for item in items for term in item.formats)
    if "lerobot" in counts:
        counts["lerobot"] = sum(
            any(term.code == "lerobot" or term.code.startswith("lerobot:") for term in item.formats)
            for item in items
        )
    return tuple(
        FilterOption(value=code, label=labels[code], count=counts[code]) for code in sorted(labels)
    ) + (
        FilterOption(
            value=vocabulary.UNLABELED,
            label="未识别 / 其他",
            count=sum(not item.formats for item in items),
        ),
    )


def distribution(
    items: tuple[DatasetListItem, ...], custom: tuple[vocabulary.VocabularyTerm, ...]
) -> tuple[tuple[SceneOption, ...], dict[str, dict[str, int]]]:
    """在权限过滤后、分页之前汇总。稀疏表中未出现的场景和任务组合为零。"""
    scenes = options(tuple(item.scene for item in items), vocabulary.SCENES, custom)
    matrix: dict[str, dict[str, int]] = {scene.value: {} for scene in scenes}
    sizes: Counter[str] = Counter()
    for item in items:
        for scene in set(item.scene or (vocabulary.UNLABELED,)):
            sizes[scene] += item.size.size_bytes or 0
            row = matrix[scene]
            for task in set(item.tasks or (vocabulary.UNLABELED,)):
                row[task] = row.get(task, 0) + 1
    return tuple(
        SceneOption(
            value=scene.value,
            label=scene.label,
            count=scene.count,
            dataset_count=scene.count,
            known_bytes=sizes[scene.value],
        )
        for scene in scenes
    ), matrix
