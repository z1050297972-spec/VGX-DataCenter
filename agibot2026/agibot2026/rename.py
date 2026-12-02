"""子命令 rename-tasks：将 task_<ID> 目录改名为子集 meta/tasks.jsonl 的共有任务名。"""

from __future__ import annotations

import json
from pathlib import Path
import re

from .config import EventReporter, ToolError

CATEGORIES = ("ImitationLearning", "ReinforcementLearning", "RichInteraction")
TASK_DIR_RE = re.compile(r"^task_[0-9]+\Z")


def clean_task_name(raw: str) -> str:
    """去掉首尾句号、下划线与多余空白，替换路径分隔符，保持可读英文目录名。"""
    text = raw.strip().strip("._ ").replace("/", "-")
    text = re.sub(r"\s*-\s*", " - ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip("._ ")


def choose_common_name(common_tasks: list[str], union_tasks: list[str]) -> str:
    """从子集 tasks.jsonl 交集中选出代表性共有名。"""
    candidates = common_tasks or union_tasks
    if not candidates:
        raise ToolError("未找到任何 tasks.jsonl 记录")
    cleaned = [clean_task_name(t) for t in candidates if clean_task_name(t)]
    if len(cleaned) == 1:
        return cleaned[0]
    section_names = [c for c in cleaned if c.lower().endswith("section")]
    if len(section_names) == 1:
        return section_names[0]
    return " & ".join(cleaned)


def scan_task_dirs(root: Path) -> list[tuple[Path, str]]:
    """只读扫描全部 task_<ID> 目录并提取共有 task 名称。"""
    results: list[tuple[Path, str]] = []
    for cat in CATEGORIES:
        cat_dir = root / cat
        if not cat_dir.is_dir():
            continue
        for domain_dir in sorted(cat_dir.iterdir()):
            if not domain_dir.is_dir() or domain_dir.name.startswith("."):
                continue
            for task_dir in sorted(domain_dir.iterdir()):
                if not task_dir.is_dir() or not TASK_DIR_RE.fullmatch(task_dir.name):
                    continue
                per_subset: list[set[str]] = []
                for sub in sorted(task_dir.iterdir()):
                    if not sub.is_dir() or sub.name.startswith(".") or sub.name == "PolicyRollout":
                        continue
                    tasks_file = sub / "data" / "meta" / "tasks.jsonl"
                    if not tasks_file.is_file():
                        tasks_file = sub / "meta" / "tasks.jsonl"
                    if not tasks_file.is_file():
                        raise ToolError(f"子集缺少 tasks.jsonl：{sub}")
                    rows = [
                        json.loads(line)["task"]
                        for line in tasks_file.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    if not rows:
                        raise ToolError(f"tasks.jsonl 为空：{tasks_file}")
                    per_subset.append(set(rows))
                if not per_subset:
                    raise ToolError(f"任务目录下没有子集：{task_dir}")
                common = sorted(set.intersection(*per_subset))
                union = sorted(set.union(*per_subset))
                chosen = choose_common_name(common, union)
                results.append((task_dir, chosen))
    return results


def build_rename_plan(
    scanned: list[tuple[Path, str]],
    *,
    mode: str = "conflict-id",
    no_spaces: bool = False,
) -> list[tuple[Path, Path]]:
    """根据冲突消解模式生成 (源目录, 目标目录) 列表。"""
    by_parent: dict[Path, dict[str, list[Path]]] = {}
    formatted_names: dict[Path, str] = {}
    for task_dir, chosen in scanned:
        name = re.sub(r"[^A-Za-z0-9]+", "_", chosen).strip("_") if no_spaces else chosen
        formatted_names[task_dir] = name
        by_parent.setdefault(task_dir.parent, {}).setdefault(name, []).append(task_dir)

    plan: list[tuple[Path, Path]] = []
    for task_dir, _ in scanned:
        base_name = formatted_names[task_dir]
        siblings = by_parent[task_dir.parent][base_name]
        if mode == "always-id":
            target_name = f"{base_name}_{task_dir.name}" if no_spaces else f"{base_name} ({task_dir.name})"
        elif mode == "conflict-id":
            if len(siblings) > 1:
                target_name = f"{base_name}_{task_dir.name}" if no_spaces else f"{base_name} ({task_dir.name})"
            else:
                target_name = base_name
        elif mode == "merge":
            target_name = base_name
        else:
            raise ToolError(f"未知模式：{mode}")
        plan.append((task_dir, task_dir.parent / target_name))
    return plan


def run_rename_tasks(
    root: Path,
    *,
    mode: str = "conflict-id",
    no_spaces: bool = False,
    apply: bool = False,
    reporter: EventReporter | None = None,
) -> int:
    """预览或执行 task_<ID> 批量改名。"""
    rep = reporter or EventReporter()
    root = root.resolve()
    scanned = scan_task_dirs(root)
    if not scanned:
        print(f"未发现任何待改名的 task_<ID> 目录：{root}（可能已全部完成改名）。")
        return 0
    plan = build_rename_plan(scanned, mode=mode, no_spaces=no_spaces)
    for src, dst in plan:
        print(f"{src.relative_to(root)}  -->  {dst.relative_to(root)}")
    print(f"\n共扫描 {len(plan)} 个 task_<ID> 目录（模式：{mode}，下划线化：{no_spaces}）。")
    if not apply:
        print("当前仅预览，未修改任何目录。确认后加上 --apply 执行。")
        return 0

    if mode != "merge":
        targets = [dst for _, dst in plan]
        if len(set(targets)) != len(targets):
            raise ToolError("目标目录存在重名冲突")
        for _, dst in plan:
            if dst.exists():
                raise ToolError(f"目标目录已存在，拒绝覆盖：{dst}")
        for idx, (src, dst) in enumerate(plan, 1):
            src.rename(dst)
            print(f"[已改名] {src} -> {dst}", flush=True)
            rep.progress("rename-tasks", idx, len(plan))
    else:
        grouped: dict[Path, list[Path]] = {}
        for src, dst in plan:
            grouped.setdefault(dst, []).append(src)
        for dst, sources in grouped.items():
            seen_subsets: dict[str, Path] = {}
            if dst.exists() and dst not in sources:
                for item in dst.iterdir():
                    seen_subsets[item.name] = dst
            for src in sources:
                for item in src.iterdir():
                    if item.name in seen_subsets:
                        raise ToolError(f"合并冲突：{item.name} 同时存在于 {seen_subsets[item.name]} 和 {src}")
                    seen_subsets[item.name] = src
        for idx, (dst, sources) in enumerate(grouped.items(), 1):
            if len(sources) == 1 and not dst.exists():
                sources[0].rename(dst)
                print(f"[已改名] {sources[0]} -> {dst}", flush=True)
            else:
                dst.mkdir(exist_ok=True)
                for src in sources:
                    for item in sorted(src.iterdir()):
                        item.rename(dst / item.name)
                    src.rmdir()
                    print(f"[已合并] {src} -> {dst}", flush=True)
            rep.progress("rename-tasks", idx, len(grouped))

    print("全部改名完成。")
    rep.result("rename-tasks", ok=True, exit_code=0, result={"renamed": len(plan), "mode": mode})
    return 0
