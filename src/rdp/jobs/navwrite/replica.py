"""存储同步移除数据块时，清除子任务中相应的引用。"""

import copy
from typing import cast

from rdp.jobs.datasets.types import JsonObject, JsonValue
from rdp.jobs.navwrite.errors import nav_input_error

_RULE = "NAV_SUBTASKS"


def filter_subtasks(
    subtasks: JsonObject, kept_source_ids: frozenset[str]
) -> tuple[JsonObject, int, tuple[str, ...]]:
    """只保留引用到入选数据块的子任务，任务内部的数据引用同样筛（L8）。

    Args:
        subtasks: 数据集记录的 子任务.json 内容；`tasks[].sources[]` 的每一项以 `source_id` 指向一个数据块。
        kept_source_ids: 入选数据块的 source_id 集合，可为空。

    Returns:
        (新对象, 被筛掉的引用条数, 整体去掉的任务的 task_key)。任务的 `sources[]` 筛完为空则整个任务去掉；
        `task_count` 随之重算，其余键（含 `shared_source_roots`）原样保留，未知键不丢。
        没有 `source_id` 的引用项判断不了该不该留，保守起见保留、不计入被筛掉的条数；
        该规则是否合适，以验收 1 的真实样本对拍结果为准。

    Raises:
        InputError: tasks 或其 sources 的结构不是约定的数组。

    Side Effects:
        无；返回新对象，不改输入。

    Time Semantics:
        同步纯函数，无时钟、无 I/O。
    """
    tasks = subtasks.get("tasks")
    if not isinstance(tasks, list) or not all(isinstance(task, dict) for task in tasks):
        problem = nav_input_error(_RULE, "子任务.json 的 tasks 不是对象数组")
        raise problem
    result: JsonObject = dict(subtasks)
    kept_tasks: list[JsonValue] = []
    omitted = 0
    dropped: list[str] = []
    for task in cast(list[JsonObject], tasks):
        references = task.get("sources")
        if not isinstance(references, list) or not all(isinstance(ref, dict) for ref in references):
            problem = nav_input_error(_RULE, "子任务的 sources 不是对象数组")
            raise problem
        kept_refs: list[JsonValue] = []
        for reference in cast(list[JsonObject], references):
            source_id = reference.get("source_id")
            # 没有 source_id 的引用判断不了该不该留，保守起见保留，不凭空丢数据。
            if not isinstance(source_id, str) or source_id in kept_source_ids:
                kept_refs.append(copy.deepcopy(reference))
            else:
                omitted += 1
        if references and not kept_refs:
            dropped.append(str(task.get("task_key")))
            continue
        kept_tasks.append({**copy.deepcopy(task), "sources": kept_refs})
    result["tasks"] = kept_tasks
    result["task_count"] = len(kept_tasks)
    return result, omitted, tuple(dropped)
