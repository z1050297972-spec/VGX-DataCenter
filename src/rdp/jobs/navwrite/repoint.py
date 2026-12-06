"""改指向的只读 worker 预览构造（M1-09、L8/L17-L19）。

复用导航安全读取、JSON 编码、格式副本生成与入口位置记录；只产出底座计划，不自行写入。
前缀替换是本票的业务规则，标准库 re 负责匹配；不读取来源文件正文或改 source_id。
"""

import re
import time
from collections import Counter
from collections.abc import Callable
from contextvars import copy_context
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from typing import cast

from rdp.infra.config import StorageRootConfig
from rdp.infra.diagnostics import DefectError, ExternalError, InputError
from rdp.infra.storage import STORAGE_CHECKPOINT_INTERVAL_S, OfflineReason
from rdp.jobs.datasets._storage_paths import inspect_path, locate_path
from rdp.jobs.datasets.catalog import REQUIRED_DOCUMENTS
from rdp.jobs.datasets.reading import discover_entries
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.datasets.types import EntrySnapshot, JsonObject, JsonValue, View
from rdp.jobs.navwrite import _create_plan as plans
from rdp.jobs.navwrite import _create_read as reads
from rdp.jobs.navwrite.errors import nav_external_error, nav_input_error
from rdp.jobs.navwrite.jobs import PreviewBuild
from rdp.jobs.navwrite.jsonio import (
    dump_navigation_json,
    load_navigation_json,
    regenerate_derived_fields,
)
from rdp.jobs.navwrite.models import (
    CheckNote,
    CheckScope,
    FieldChangeCount,
    ListedChange,
    NavOperation,
    NavWritePlan,
    PlanReport,
    PreviewNotice,
    SetLinkStep,
)
from rdp.jobs.navwrite.policy import PREVIEW_LISTED_CHANGE_LIMIT, REPOINT_LISTED_CHANGE_LIMIT
from rdp.jobs.navwrite.preview_state import capture_preview_state, verify_preview_state
from rdp.jobs.navwrite.replica import generate_format_entry
from rdp.jobs.navwrite.repoint_models import RepointParameters
from rdp.storage_access.provider import StorageRootProvider

_TARGET_RULE = "NAV_REPOINT_TARGET"
# 正文结束字符直接来自 L17；普通字符串只认斜杠或串尾。
_PROSE_END = r"[\s`\"')\]>，。；：）」]"
# 片段两边各保留 40 个字符，避免一处替换带出整篇 Markdown。
_CONTEXT_CHARS = 40


def build_repoint_preview(
    dependencies: RescanDependencies,
    parameters: RepointParameters,
    *,
    checkpoint: Callable[[], None],
) -> PreviewBuild:
    """构造单个数据集两个视图的前缀替换计划。

    Args:
        dependencies: worker 的受管扫描依赖，导航根为绝对路径；目标只允许登记的本地或 NAS 根。
        parameters: 数据集编号及不带结尾斜杠的绝对新旧前缀。
        checkpoint: 必填取消/停止检查点，每个入口及字符串遍历间调用。

    Returns:
        operation=repoint_dataset 的 PreviewBuild；先写规范副本，再由其重新生成全部格式入口。
        三份 JSON 的字符串值适用 L17，original_path 及来源文件保持原样；
        report 给出分字段计数、Markdown/notes 逐处差异和 L9 遗漏。

    Raises:
        InputError: 无唯一规范入口、三份 JSON 无法读取、目标越界，
            或旧路径存在但任一新路径缺失、完整正文差异超预算；整批拒绝。
        ExternalError: 导航读取失败或存储根离线、身份不符、访问超时。
        ConflictError: 构造期间导航状态变化。
        JobCancelledError: 检查点收到取消。
        WorkerStoppingError: 检查点收到停止。
        DefectError: worker 依赖缺失或生成计划违反既有模型。

    Side Effects:
        无（只读导航层和登记存储根；不写导航、预览文件、数据库或数据目标）。

    Time Semantics:
        不持写锁、不读墙钟；存储检查使用登记的访问超时。
        入口位置反映预览时刻，nav_write_apply 在写锁内执行同一计划，不重复核验内容。
    """
    return _Planning(dependencies, parameters, checkpoint).build()


class _Planning:
    """一次 worker 预览的只读上下文，按规范入口到格式入口装配计划。"""

    def __init__(
        self, deps: RescanDependencies, params: RepointParameters, checkpoint: Callable[[], None]
    ) -> None:
        """先记录入口位置，再读取计划所需正文。"""
        self.deps, self.params, self.checkpoint = deps, params, checkpoint
        self.state = capture_preview_state(
            deps.nav_root, (params.dataset_id,), None, checkpoint=checkpoint
        )
        paths = {item.path for dataset in self.state.datasets for item in dataset.entries}
        self.snapshots = [
            reads.snapshot(deps.nav_root, location, self.state, checkpoint)
            for location in discover_entries(deps.nav_root).entries
            if str(location.path) in paths
        ]
        canonical = [item for item in self.snapshots if item[0].location.view is View.TASK]
        if len(canonical) != 1:
            problem = nav_input_error("NAV_REPOINT", "数据集必须有唯一按任务规范入口")
            raise problem
        self.current, _raw = canonical[0]
        self.planning = plans.Planning(deps.nav_root, self.current)
        self.text = Replacements(params.old_prefix, params.new_prefix, checkpoint)
        self.omissions: list[PreviewNotice] = []

    def build(self) -> PreviewBuild:
        """先替换规范正文，再生成全部格式入口；完成存储检查后核对路径与分配。"""
        updated = [(self._updated(original), raw) for original, raw in self.snapshots]
        canonical = next(item for item, _ in updated if item.location.view is View.TASK)
        # L8 规定规范副本必须先写，格式入口才可按它重建。
        for entry, raw in sorted(updated, key=lambda item: item[0].location.view is View.FORMAT):
            generated = self._files(canonical, entry)
            for name, content in generated:
                self.planning.write(str(entry.location.path / name), raw[name], content)
            self._links(entry)
        notices = (*check_targets(self.deps, self.text.paths, self.checkpoint), *self.omissions)
        verify_preview_state(self.deps.nav_root, self.state, checkpoint=self.checkpoint)
        plan = NavWritePlan(
            operation=NavOperation.REPOINT_DATASET,
            dataset_ids=(self.params.dataset_id,),
            steps=tuple(self.planning.steps),
            state=self.state,
        )
        return PreviewBuild(plan, self._report(plan, notices), self.params.model_dump(mode="json"))

    def _updated(self, original: EntrySnapshot) -> EntrySnapshot:
        """格式入口只取替换后的 links，报告随后按规范副本计算，避免统计被丢弃正文。"""
        files = tuple(
            dump_navigation_json(
                cast(
                    JsonObject,
                    self.text.transform(
                        plans.payload(original, index),
                        str(original.location.path / name),
                        record=original.location.view is View.TASK,
                    ),
                )
            )
            for index, name in enumerate(REQUIRED_DOCUMENTS)
        )
        return plans.with_documents(original, files)

    def _files(
        self, canonical: EntrySnapshot, entry: EntrySnapshot
    ) -> tuple[tuple[str, bytes], ...]:
        """使用 L8 唯一生成器，规范副本按 L10 重新推导字段。"""
        if entry.location.view is View.TASK:
            return tuple(
                (
                    name,
                    dump_navigation_json(
                        plans.payload(entry, index)
                        if index == 1
                        else regenerate_derived_fields(plans.payload(entry, index), entry.location)
                    ),
                )
                for index, name in enumerate(REQUIRED_DOCUMENTS)
            )
        original = next(item for item, _ in self.snapshots if item.location == entry.location)
        # 报告取 L8 生成前的规范正文，而非即将丢弃的旧格式正文。
        baseline = generate_format_entry(self.current, original)
        for file in baseline.files:
            self.text.transform(
                load_navigation_json(file.content), str(entry.location.path / file.name)
            )
        replica = generate_format_entry(canonical, entry)
        self.omissions.extend(
            PreviewNotice(
                code="source_not_reachable",
                message="按格式入口不收录链接够不着的数据块",
                objects=(("entry_path", str(entry.location.path)), ("source_id", source_id)),
            )
            for source_id in replica.omitted_source_ids
        )
        return tuple((item.name, item.content) for item in replica.files)

    def _links(self, entry: EntrySnapshot) -> None:
        """实际 readlink 前像也参加 L19，避免未登记的实际链接逃过检查。"""
        fingerprint = next(
            item
            for dataset in self.state.datasets
            for item in dataset.entries
            if item.path == str(entry.location.path)
        )
        for link in fingerprint.links:
            if link.target is None:
                raise nav_input_error(
                    "NAV_REPOINT", "链接前像无法读取", objects=(("link", link.name),)
                )
            after = self.text.path_pattern.sub(lambda _match: self.params.new_prefix, link.target)
            if after != link.target:
                self.text.paths[link.target] = after
                self.planning.steps.append(
                    SetLinkStep(
                        path=str(entry.location.path / link.name),
                        before_target=link.target,
                        after_target=after,
                    )
                )

    def _report(self, plan: NavWritePlan, notices: tuple[PreviewNotice, ...]) -> PlanReport:
        """报告计数来自同一计划，路径替换检查与执行后检查明确区分。"""
        return PlanReport(
            file_count=sum(step.op == "write_file" for step in plan.steps),
            link_count=sum(step.op == "set_link" for step in plan.steps),
            directory_count=0,
            field_counts=tuple(
                FieldChangeCount(file=file, field=field, count=count)
                for (file, field), count in self.text.counts.items()
            ),
            listed_changes=tuple(self.text.listed),
            listed_total=self.text.listed_total,
            repoint_changes=tuple(self.text.complete),
            checks=(
                CheckNote(
                    name="导航状态及替换路径",
                    scope=CheckScope.FULL,
                    detail="检查旧位置引用及实际链接的新位置，不核验导航文件摘要",
                ),
                CheckNote(
                    name="索引与大小",
                    scope=CheckScope.AFTER_EXECUTION,
                    detail="写入后更新索引并提交统计大小作业，预览不递归扫描数据",
                ),
            ),
            notices=notices,
        )


class Replacements:
    """一次预览内的替换累积器；不跨请求共享状态。"""

    def __init__(self, old: str, new: str, checkpoint: Callable[[], None]) -> None:
        """保存显式前缀、检查点和有界逐处样例。"""
        self.old = old
        self.new = new
        self.checkpoint = checkpoint
        self.path_pattern = re.compile(re.escape(old) + r"(?=/|$)")
        self.prose_pattern = re.compile(re.escape(old) + r"(?=/|$|" + _PROSE_END + ")")
        self.counts: Counter[tuple[str, str]] = Counter()
        self.listed: list[ListedChange] = []
        self.listed_total = 0
        self.complete: list[ListedChange] = []
        self.paths: dict[str, str] = {}

    def transform(
        self, value: JsonValue, file: str, path: str = "", *, record: bool = True
    ) -> JsonValue:
        """遍历所有字符串值但跳过 original_path 子树，保持键顺序和未知值。"""
        self.checkpoint()
        if isinstance(value, dict):
            return {
                key: item
                if key == "original_path"
                else self.transform(item, file, f"{path}.{key}" if path else key, record=record)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                self.transform(item, file, f"{path}[{index}]", record=record)
                for index, item in enumerate(value)
            ]
        if not isinstance(value, str):
            return value
        return self._string(value, file, path, record=record)

    def _string(self, value: str, file: str, path: str, *, record: bool) -> str:
        """同一份匹配同时驱动替换、数量、路径检查与逐处报告。"""
        group = re.sub(r"\[\d+\]", "[]", path)
        # notes 在真实文档里是字符串数组；下标不能让正文边界和逐处报告失效。
        prose = any(
            field.endswith("markdown") or field == "notes"
            for field in group.replace("[]", "").split(".")
        )
        matcher = self.prose_pattern if prose else self.path_pattern
        updated, count = matcher.subn(lambda _match: self.new, value)
        if count and record:
            self.counts[file, group] += count
            for match in matcher.finditer(value):
                old = self._path(value, match, prose=prose)
                self.paths[old] = self.new + old[len(self.old) :]
                if prose:
                    self._list(value, match, file, path)
        return updated

    def _path(self, value: str, match: re.Match[str], *, prose: bool) -> str:
        """定位被替换的完整路径；带引号或尖括号的 Markdown 路径可包含空格。"""
        end = len(value)
        if prose:
            opening = value[match.start() - 1 : match.start()] if match.start() else ""
            closing = {"`": "`", "<": ">", "'": "'", '"': '"'}.get(opening)
            if closing is not None:
                found = value.find(closing, match.end())
                end = found if found >= 0 else len(value)
            else:
                tail = re.search(_PROSE_END, value[match.end() :])
                if tail is not None:
                    end = match.end() + tail.start()
        return value[match.start() : end]

    def _list(self, value: str, match: re.Match[str], file: str, path: str) -> None:
        """完整差异有明确预算；通用样例字段保持500条，超过完整预算则拒绝预览。"""
        self.listed_total += 1
        if self.listed_total > REPOINT_LISTED_CHANGE_LIMIT:
            raise nav_input_error(
                "NAV_REPOINT_REPORT",
                "完整正文差异超过预览预算，请缩小替换前缀范围",
                objects=(("limit", str(REPOINT_LISTED_CHANGE_LIMIT)),),
            )
        start = max(0, match.start() - _CONTEXT_CHARS)
        end = min(len(value), match.end() + _CONTEXT_CHARS)
        item = ListedChange(
            file=file,
            json_path=path,
            before=value[start:end],
            after=value[start : match.start()] + self.new + value[match.end() : end],
        )
        self.complete.append(item)
        if len(self.listed) < PREVIEW_LISTED_CHANGE_LIMIT:
            self.listed.append(item)


def check_targets(
    deps: RescanDependencies, replacements: dict[str, str], checkpoint: Callable[[], None]
) -> tuple[PreviewNotice, ...]:
    """先检查全部旧位置，只对存在的旧位置要求新位置存在。"""
    old = _observe_targets(deps, tuple(replacements), checkpoint)
    # 缺失旧路径只豁免“新位置必须存在”，不豁免登记根、在线和 realpath 边界。
    new = _observe_targets(deps, tuple(replacements.values()), checkpoint)
    required = {replacements[path] for path, exists in old.items() if exists}
    for path, exists in new.items():
        if path in required and not exists:
            raise nav_input_error(
                _TARGET_RULE,
                "旧位置存在，但新位置缺失，整批拒绝",
                objects=(("new_path", path),),
            )
    return tuple(
        PreviewNotice(
            code="old_path_missing",
            message="旧位置原本就不存在，仍按前缀替换",
            objects=(("old_path", path), ("new_path", replacements[path])),
        )
        for path, exists in old.items()
        if not exists
    )


def _target_root(
    deps: RescanDependencies, active_roots: tuple[StorageRootConfig, ...], path: Path
) -> StorageRootConfig:
    """选择已登记的本地或 NAS 根，拒绝根外和导航层内部路径。"""
    roots = [root for root in active_roots if path.is_relative_to(root.path)]
    if not roots or path.is_relative_to(deps.nav_root):
        raise nav_input_error(
            _TARGET_RULE, "路径必须在登记根下且不能在导航层内", objects=(("path", str(path)),)
        )
    return max(roots, key=lambda item: len(item.path.parts))


def _observe_targets(
    deps: RescanDependencies, paths: tuple[str, ...], checkpoint: Callable[[], None]
) -> dict[str, bool]:
    """每个根在同一次总预算内只读观察，离线与读失败不得伪装成不存在。"""
    if deps.storage is None:
        raise DefectError()
    active_roots = StorageRootProvider(deps.engine, fallback_roots=deps.roots).to_config_roots()
    grouped: dict[str, tuple[StorageRootConfig, list[tuple[str, Path]]]] = {}
    for text in dict.fromkeys(paths):
        checkpoint()
        path = locate_path(Path(text), tuple(root.path for root in active_roots))
        root = _target_root(deps, active_roots, path)
        grouped.setdefault(root.name, (root, []))[1].append((text, path))
    result: dict[str, bool] = {}
    for root, candidates in grouped.values():
        result.update(_observe_target_root(deps, active_roots, root, candidates, checkpoint))
    return result


def _observe_target_root(
    deps: RescanDependencies,
    active_roots: tuple[StorageRootConfig, ...],
    root: StorageRootConfig,
    candidates: list[tuple[str, Path]],
    checkpoint: Callable[[], None],
) -> dict[str, bool]:
    """先校验挂载身份，再按单次候选脉冲停滞计时逐条检查路径并触发检查点，消除多路径累积 10s 误超时。"""
    if deps.storage is None:
        raise DefectError()
    checkpoint()
    base_checker = replace(
        deps.storage,
        mounts=replace(deps.storage.mounts, roots=active_roots),
    )
    status = base_checker.check(root.name, checkpoint=checkpoint)
    if not status.online:
        raise nav_external_error(
            _TARGET_RULE,
            f"存储根离线或检查失败：{status.reason}",
            objects=(("storage_root", root.name),),
        )
    if not candidates:
        return {}

    completed = Event()
    abandoned = Event()
    step_event = Event()
    last_pulse = time.monotonic()
    outcome: list[dict[str, bool] | Exception] = []

    def worker() -> None:
        nonlocal last_pulse
        local_observed: dict[str, bool] = {}
        try:
            for text, path in candidates:
                if abandoned.is_set():
                    return
                last_pulse = time.monotonic()
                item = inspect_path(path, root.path)
                if item.exists is None or not item.resolved.is_relative_to(root.path):
                    outcome.append(
                        nav_input_error(
                            _TARGET_RULE, "realpath 越过登记根边界", objects=(("path", text),)
                        )
                    )
                    return
                local_observed[text] = item.exists
                step_event.set()
            if not abandoned.is_set():
                outcome.append(local_observed)
        except (InputError, ExternalError, DefectError) as error:
            outcome.append(error)
        except OSError as error:
            ext_err = nav_external_error(
                _TARGET_RULE,
                f"存储根离线或检查失败：{type(error).__name__}",
                objects=(("storage_root", root.name),),
            )
            ext_err.__cause__ = error
            outcome.append(ext_err)
        except Exception as error:
            outcome.append(error)
        finally:
            completed.set()
            step_event.set()

    timeout_s = base_checker.options.access_timeout_s
    Thread(
        target=copy_context().run,
        args=(worker,),
        daemon=True,
        name=f"repoint-{root.name}",
    ).start()
    try:
        while not completed.is_set():
            step_event.wait(min(STORAGE_CHECKPOINT_INTERVAL_S, timeout_s))
            step_event.clear()
            checkpoint()
            if completed.is_set():
                break
            if time.monotonic() - last_pulse >= timeout_s:
                abandoned.set()
                raise nav_external_error(
                    _TARGET_RULE,
                    f"存储根离线或检查失败：{OfflineReason.TIMEOUT}",
                    objects=(("storage_root", root.name),),
                )
        checkpoint()
    finally:
        abandoned.set()

    if not outcome:
        raise DefectError()
    first = outcome[0]
    if isinstance(first, Exception):
        raise first
    return first
