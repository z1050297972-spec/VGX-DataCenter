"""数据集、数据块和子任务编号唯一性；按数据集局部身份比较，不扫描存储路径。"""

from collections import Counter

from rdp.infra.diagnostics import DefectError
from rdp.jobs.datasets import _json
from rdp.jobs.datasets._issues import difference
from rdp.jobs.datasets.panel import NavigationRule
from rdp.jobs.datasets.types import EntrySnapshot, Finding, JsonObject, PanelGroup


def check(entries: tuple[EntrySnapshot, ...]) -> tuple[Finding, ...]:
    """核对同一批目录声明的编号和各自的内部引用。"""
    if (
        len({str(entry.location.path) for entry in entries}) != len(entries)
        or len({entry.dataset_id for entry in entries}) > 1
    ):
        raise DefectError()
    paths = tuple(str(entry.location.path) for entry in entries)
    issues = [
        difference(
            entry,
            NavigationRule.DUPLICATE_TASK_ID,
            ("dataset_id", paths, "每个数据集编号只能对应一个目录"),
        )
        for entry in entries[1:]
        if entry.dataset_id is not None
    ]
    for entry in entries:
        issues.extend(_duplicate_sources(entry))
        issues.extend(_duplicate_tasks(entry))
    return tuple(
        sorted(
            issues,
            key=lambda item: (
                item.diagnostic.rule,
                item.diagnostic.objects[0].value,
                item.diagnostic.objects[-1].value,
            ),
        )
    )


def _payload(entry: EntrySnapshot, name: str) -> JsonObject | None:
    """文件不可用时由读取层报告。"""
    return next(doc.payload for doc in entry.documents if doc.name == name)


def _duplicate_sources(entry: EntrySnapshot) -> tuple[Finding, ...]:
    """数据集记录也必须保持永久编号唯一，不能以字典最后一项冒充唯一事实。"""
    counts = Counter(source.source_id for source in entry.sources)
    return tuple(
        difference(
            entry,
            NavigationRule.DUPLICATE_SOURCE_ID,
            ("sources." + identity, f"同编号登记{count}次", "每个source_id登记一次"),
            group=PanelGroup.VIEWS,
        )
        for identity, count in sorted(counts.items())
        if count > 1
    )


def _duplicate_tasks(entry: EntrySnapshot) -> tuple[Finding, ...]:
    """规范入口task_key重复时报告原对象，不让配对字典静默覆盖其中一项。"""
    payload = _payload(entry, "子任务.json")
    if payload is None:
        return ()
    try:
        tasks = _json.objects(payload.get("tasks"), "tasks")
    except ValueError:
        return ()
    counts = Counter(
        str(task["task_key"]) for task in tasks if isinstance(task.get("task_key"), str)
    )
    return tuple(
        difference(
            entry,
            NavigationRule.DUPLICATE_TASK_KEY,
            ("tasks." + identity, f"同编号登记{count}次", "本数据集每个task_key登记一次"),
            group=PanelGroup.VIEWS,
        )
        for identity, count in sorted(counts.items())
        if count > 1
    )
