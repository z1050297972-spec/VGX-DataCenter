"""预览位置记录与写入分配检查（领域层）。

历史状态模型继续兼容已保存的预览，但不再计算或核验逐文件内容指纹。
写锁内只检查导航根、路径边界和新增数据集的分配冲突；不访问存储根。
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from rdp.infra.diagnostics import InputError
from rdp.jobs.datasets import fingerprint as dataset_fingerprint
from rdp.jobs.datasets.fingerprint import DatasetFingerprint, EntryFingerprint
from rdp.jobs.navwrite.allocation import scan_max_dataset_number
from rdp.jobs.navwrite.errors import nav_conflict_error, nav_input_error
from rdp.jobs.navwrite.models import NewDatasetState, PreviewState

_RULE = "NAV_PREVIEW_STATE"
# 冲突诊断里最多逐条列出的差异；总数写进 actual，列表不无限长（规范 6.6）。
_LISTED_DIFFERENCES = 20


@dataclass(frozen=True)
class StateDifference:
    """预览状态与现状的一处差异，用于冲突诊断和页面列表。

    Attributes:
        dataset_id: 所属数据集；新增数据集的"目的目录""最大编号"差异为 None。
        entry_path: 相对 nav_root 的入口路径；与入口无关的差异为 None。
        kind: 差异种类：unverifiable（无法确认编号分配）、destination_exists（新增的目的目录已出现）、
            max_number_changed（最大编号变了）、nav_root_changed（导航根与预览所用不同，整体视为差异）。
        name: 具体的文件名或链接名，没有则为 None。
        expected: 预览时的分配值或路径描述，非空。
        actual: 现在的值，非空。
    """

    dataset_id: str | None
    entry_path: str | None
    kind: str
    name: str | None
    expected: str
    actual: str


def capture_preview_state(
    nav_root: Path,
    dataset_ids: tuple[str, ...],
    new_destination: str | None,
    *,
    new_destinations: tuple[str, ...] = (),
    observed_entries: dict[str, tuple[EntryFingerprint, frozenset[str], bool]] | None = None,
    known_max_number: int | None = None,
    checkpoint: Callable[[], None],
) -> PreviewState:
    """记下受影响数据集的入口位置及新增数据集的分配状态。

    Args:
        nav_root: 导航层根目录绝对路径，不是软链接。
        dataset_ids: 受影响的永久编号，不重复；新增数据集时为空元组。
        new_destination: 单个新增数据集预计的按任务入口（相对 nav_root）；其余操作为 None。
        new_destinations: 批量新增多个数据集预计的按任务入口元组，默认空元组。
        observed_entries: 可选复用的导航入口观察字典，避免锁内重复全树扫描。
        known_max_number: 可选复用的已扫描最大编号，避免锁内重复扫描编号。
        checkpoint: 必填的有界检查点，每个入口观察之间调用。

    Returns:
        PreviewState：兼容历史模型的轻量入口位置记录，不含逐文件摘要；
        新增数据集另含"目的目录是否不存在"和 scan_max_dataset_number 的值。

    Raises:
        InputError: dataset_id 不合约、入口数越界，或某个编号在导航层里找不到入口。
        ExternalError: 导航根或视图无法枚举。
        JobCancelledError: checkpoint 检出人为取消（预览作业不持写锁，可立即响应）。
        WorkerStoppingError: checkpoint 检出 worker 停止。

    Side Effects:
        无（只读导航层，不访问链接目标）。

    Time Semantics:
        预览作业内调用，不持有导航层写锁；入口观察不是原子快照，执行前不重算内容。不读墙钟。
    """
    fingerprints: list[DatasetFingerprint] = []
    # 多输入血缘和批量编辑共用一次身份关联，避免每个编号重新读取全导航信息文件。
    observed = (
        observed_entries
        if observed_entries is not None
        else (dataset_fingerprint.collect(nav_root, checkpoint) if dataset_ids else {})
    )
    for dataset_id in sorted(dataset_ids):
        fingerprint = dataset_fingerprint.select(nav_root, dataset_id, (), observed, checkpoint)
        if not fingerprint.entries or all(
            entry.state.value == "missing" for entry in fingerprint.entries
        ):
            problem = nav_input_error(
                _RULE, "导航层里找不到这个数据集的入口", objects=(("dataset_id", dataset_id),)
            )
            raise problem
        fingerprints.append(fingerprint)
    new_dataset = None
    new_datasets: tuple[NewDatasetState, ...] = ()
    if new_destination is not None or new_destinations:
        # 批量新增共用一次最大编号扫描，保证同批计划的基线编号一致且不重复扫目录。
        max_number = (
            known_max_number
            if known_max_number is not None
            else scan_max_dataset_number(nav_root, checkpoint=checkpoint)
        )
        if new_destination is not None:
            new_dataset = NewDatasetState(
                destination_path=new_destination,
                destination_absent=not os.path.lexists(nav_root / new_destination),
                max_number=max_number,
            )
        if new_destinations:
            new_datasets = tuple(
                NewDatasetState(
                    destination_path=dest,
                    destination_absent=not os.path.lexists(nav_root / dest),
                    max_number=max_number,
                )
                for dest in new_destinations
            )
    return PreviewState(
        nav_root=str(nav_root),
        datasets=tuple(fingerprints),
        new_dataset=new_dataset,
        new_datasets=new_datasets,
    )


def diff_preview_state(
    nav_root: Path, expected: PreviewState, *, checkpoint: Callable[[], None]
) -> tuple[StateDifference, ...]:
    """检查导航根和新增分配冲突，不再重读已有数据集核验内容。

    Args:
        nav_root: 导航层根目录绝对路径；必须等于 expected.nav_root，否则整体视为差异。
        expected: 预览时记下的状态。
        checkpoint: 必填的有界检查点；写锁内由框架延后控制异常。

    Returns:
        分配差异元组，按入口路径和种类升序；为空表示允许按已确认计划写入。

    Raises:
        InputError: expected 里的路径逃逸 nav_root。
        ExternalError: 新增分配所需的导航视图无法枚举。
        JobCancelledError: 非保护段的 checkpoint 检出人为取消。
        WorkerStoppingError: 非保护段的 checkpoint 检出 worker 停止。

    Side Effects:
        无（只读导航层）。

    Time Semantics:
        写入作业在写锁内调用。不读墙钟，不重试。
    """
    if str(nav_root) != expected.nav_root:
        return (
            StateDifference(None, None, "nav_root_changed", None, expected.nav_root, str(nav_root)),
        )
    differences: list[StateDifference] = []
    for before in expected.datasets:
        for entry in before.entries:
            checkpoint()
            path = entry.path
            if ".." in Path(path).parts or Path(path).is_absolute():
                problem = nav_input_error(
                    _RULE, "预览状态里的路径逃逸导航根", objects=(("path", path),)
                )
                raise problem
    pending_new: list[NewDatasetState] = []
    if expected.new_dataset is not None:
        pending_new.append(expected.new_dataset)
    pending_new.extend(expected.new_datasets)
    if pending_new:
        for item in pending_new:
            destination = Path(item.destination_path)
            if destination.is_absolute() or ".." in destination.parts:
                problem = nav_input_error(
                    _RULE,
                    "预览目的路径逃逸导航根",
                    objects=(("path", item.destination_path),),
                )
                raise problem
        differences.extend(_diff_new_datasets(nav_root, pending_new, checkpoint=checkpoint))
    return tuple(
        sorted(
            differences,
            key=lambda d: (d.dataset_id or "", d.entry_path or "", d.kind, d.name or ""),
        )
    )


def verify_preview_state(
    nav_root: Path, expected: PreviewState, *, checkpoint: Callable[[], None]
) -> None:
    """在写入前检查路径与新增分配冲突，不逐文件核验预览内容。

    Args:
        nav_root: 导航层根目录绝对路径。
        expected: 预览时记下的状态。
        checkpoint: 必填的有界检查点。

    Returns:
        无；通过即表示 diff_preview_state 为空。

    Raises:
        ConflictError: 导航根或新增分配发生冲突。诊断列出预期与实际，
            后果写"一行都没写"，下一步写"重新预览后再提交"。
        ExternalError: 同 diff_preview_state。
        JobCancelledError: 非保护段的 checkpoint 检出人为取消。
        WorkerStoppingError: 非保护段的 checkpoint 检出 worker 停止。

    Side Effects:
        无（只读导航层）。

    Time Semantics:
        作为 ExecutionContext.write_navigation 的 verify 回调，在拿到写锁之后、落写入日志之前调用；
        顺序不能颠倒，否则核对和写入之间可能插进别的作业（规范 2.3，ADR 0005）。
    """
    differences = diff_preview_state(nav_root, expected, checkpoint=checkpoint)
    if not differences:
        return
    listed = differences[:_LISTED_DIFFERENCES]
    objects = tuple(
        (
            f"diff_{index}",
            f"{d.dataset_id or '-'} {d.entry_path or '-'} {d.kind} {d.name or '-'}："
            f"预览时 {d.expected}，现在 {d.actual}",
        )
        for index, d in enumerate(listed, start=1)
    )
    problem = nav_conflict_error(
        _RULE,
        f"预览之后导航层有 {len(differences)} 处分配冲突",
        expected="导航根一致且新增分配仍可用",
        objects=objects,
    )
    raise problem


def _diff_new_datasets(
    nav_root: Path,
    expected_items: list[NewDatasetState],
    *,
    checkpoint: Callable[[], None],
) -> list[StateDifference]:
    """核对单个或批量新增数据集的目的目录存在性与当前最大编号，共用一次目录编号扫描。"""
    result: list[StateDifference] = []
    for expected in expected_items:
        checkpoint()
        exists = os.path.lexists(nav_root / expected.destination_path)
        if exists == expected.destination_absent:
            result.append(
                StateDifference(
                    None,
                    expected.destination_path,
                    "destination_exists",
                    None,
                    "目的目录不存在" if expected.destination_absent else "目的目录存在",
                    "目的目录存在" if exists else "目的目录不存在",
                )
            )
    distinct_max = tuple(dict.fromkeys(item.max_number for item in expected_items))
    try:
        current = scan_max_dataset_number(nav_root, checkpoint=checkpoint)
    except InputError:
        # 有入口读不出编号：现在无法确认最大编号，不能证明没变。
        for expected_max in distinct_max:
            result.append(
                StateDifference(
                    None,
                    None,
                    "unverifiable",
                    None,
                    f"最大编号 {expected_max}",
                    "无法确认最大编号",
                )
            )
        return result
    for expected_max in distinct_max:
        if current != expected_max:
            result.append(
                StateDifference(
                    None,
                    None,
                    "max_number_changed",
                    None,
                    f"最大编号 {expected_max}",
                    f"最大编号 {current}",
                )
            )
    return result
