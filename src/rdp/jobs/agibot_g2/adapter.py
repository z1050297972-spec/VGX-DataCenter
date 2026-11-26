"""仅由登记 agibot2026 解释器按脚本文件加载的适配入口，不依赖已安装的 rdp。

适配脚本通过登记环境调用 agibot2026 的 CLI、补包检查与命名规则。
宿主负责强制 bwrap、-B 和 PYTHONDONTWRITEBYTECODE=1，不在 Web/worker 解释器加载工具。
"""

import json
import sys
from importlib import import_module
from pathlib import Path
from typing import Literal, cast

# 只在单文件 NAS 读取重试耗尽后输出这一行，宿主从有界 stderr 尾部取回路径。
STORAGE_READ_PREFIX = "G2_STORAGE_READ: "

type Operation = Literal[
    "info", "extract", "depth", "rename", "verify", "clean", "compare", "statistics", "patch"
]


def run_operation(operation: Operation, request_file: Path) -> int:
    """在工具解释器中完成一个明确的受管操作。

    Args:
        operation: 白名单动作；rename 只对已核交集拟名，depth 只操作独立工作副本。
        request_file: worker 在私有暂存内写入的操作清单；不是任意 CLI 参数或 shell 命令。

    Returns:
        原工具退出码，只有零才可进入下一阶段；不吞掉错误或回退 pipeline。

    Raises:
        ValueError: 请求类型错误、缺少路径或尝试强制覆盖、合并、清除备份及直接发布。
        OSError: 工具输入、结果文件或子进程不可用。

    Side Effects:
        运行指定 agibot2026 模块。verify 写 --result 与各子集独占的 --export-contact-sheets；
        clean 必须用原始 --from-report，不传 exclude；所有可写文件限于暂存。

    Time Semantics:
        同步执行，不启动游离后台进程；超时、取消与回收由宿主作业控制。
    """
    if (
        operation not in _FIELDS
        or request_file.resolve() != request_file
        or Path.cwd() not in request_file.parents
    ):
        raise ValueError("动作或清单位置不受管")
    with request_file.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("单次操作清单超过 1 MiB")
    loaded: object = json.loads(raw)
    if not isinstance(loaded, dict):
        raise ValueError("操作清单必须是对象")
    body = cast(dict[str, object], loaded)
    required = _FIELDS[operation]
    optional = _OPTIONAL_FIELDS.get(operation, set())
    if not (required <= set(body) <= required | optional):
        raise ValueError("操作清单字段不符")
    if operation == "patch":
        return _patch(body)
    if operation in ("compare", "statistics"):
        _path(body, "output", private=operation == "statistics")
        _path(body, "source")
        # 平台脚本由 -I 启动；仅按同目录的固定文件装载校验代码。
        from runpy import run_path

        module = run_path(str(Path(__file__).with_name("_compare.py")))
        try:
            module["compare"](body, repair=operation == "statistics")
        except module["StorageReadError"] as error:
            sys.stderr.write(f"{STORAGE_READ_PREFIX}{error}\n")
            return 1
        return 0
    if operation == "rename":
        return _rename(body)
    return int(import_module("agibot2026.cli").main(_args(operation, body)))


_FIELDS: dict[str, set[str]] = {
    "patch": {"source", "depth"},
    "compare": {"source", "output", "episodes"},
    "statistics": {"source", "output", "episodes"},
    "info": {"source"},
    "depth": {"source"},
    "rename": {"common", "result"},
    "extract": {"source", "output"},
    "clean": {"source", "output", "report", "rules"},
    "verify": {"source", "result", "sheets", "rules"},
}
_OPTIONAL_FIELDS: dict[str, set[str]] = {"extract": {"skip_depth"}}


def _path(body: dict[str, object], key: str, *, private: bool = False, fresh: bool = False) -> str:
    """先规范化清单路径，所有写入点必须在当前私有根下且不能是源的别名。"""
    raw = body[key]
    if not isinstance(raw, str):
        raise ValueError("路径必须是字符串")
    path = Path(raw)
    if (
        not path.is_absolute()
        or path.resolve() != path
        or (private and Path.cwd() not in path.parents)
    ):
        raise ValueError(f"路径超出操作边界：{key}")
    if fresh and path.exists():
        raise ValueError(f"目标已存在：{key}")
    return raw


def _args(action: Operation, body: dict[str, object]) -> list[str]:
    """仅从有类型的业务字段构造白名单 argv；不能提交额外 CLI 选项。"""
    src = _path(body, "source", private=action in ("extract", "depth"))
    if action == "info":
        return ["info", src]
    if action == "depth":
        return ["remove-depth", src, "--apply"]
    if action == "extract":
        skip = body.get("skip_depth", False)
        if not isinstance(skip, bool):
            raise ValueError("skip_depth 必须是布尔值")
        out = _path(body, "output", private=True, fresh=True)
        return ["extract", "--src", src, "--dst", out, *(["--skip-depth"] if skip else [])]
    rules = _path(body, "rules", private=action != "clean")
    if action == "verify":
        return [
            "verify",
            src,
            "--config",
            rules,
            "--result",
            _path(body, "result", private=True, fresh=True),
            "--export-contact-sheets",
            _path(body, "sheets", private=True, fresh=True),
        ]
    return [
        "clean",
        src,
        "--format",
        "v2.1",
        "--config",
        rules,
        "--from-report",
        _path(body, "report"),
        "-o",
        _path(body, "output", private=True, fresh=True),
    ]


def _patch(body: dict[str, object]) -> int:
    """由原工具检查补包和 lite 集身份，再把补包实际深度流与统计投影到工作副本。"""
    import shutil

    patch = Path(_path(body, "source", private=True))
    lite = patch.with_name("lite")
    mode, moves, _ = import_module("agibot2026.depth")._plan(patch)
    if mode != "patch" or body["depth"] not in ("remove", "keep"):
        raise ValueError("补包与 lite 不匹配")
    if body["depth"] == "keep":
        for relative in moves:
            shutil.copytree(patch / relative, lite / relative)
        stats = "meta/episodes_stats.jsonl"
        base_rows = [json.loads(s) for s in (lite / stats).read_text().splitlines()]
        patch_rows = [json.loads(s) for s in (patch / stats).read_text().splitlines()]
        for row, extra in zip(base_rows, patch_rows, strict=True):
            if row["episode_index"] != extra["episode_index"]:
                raise ValueError("补包统计的集身份不符")
            for directory in moves:
                channel = Path(directory).name
                row["stats"][channel] = extra["stats"][channel]
        (lite / stats).write_text("".join(json.dumps(row) + "\n" for row in base_rows))
        shutil.copyfile(patch / "meta/info.json", lite / "meta/info.json")
    return 0


def _rename(body: dict[str, object]) -> int:
    """仅接受精确非空交集，工具永远拿不到可用的并集回退。"""
    common = body["common"]
    if (
        not isinstance(common, list)
        or not common
        or not all(isinstance(v, str) and v.strip() for v in cast(list[object], common))
    ):
        raise ValueError("无共有任务名")
    name = import_module("agibot2026.rename").choose_common_name(
        sorted(cast(list[str], common)), []
    )
    with Path(_path(body, "result", private=True, fresh=True)).open(
        "x", encoding="utf-8"
    ) as stream:
        json.dump(name, stream, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    # -I 禁止使用环境 PYTHONPATH；只在工具解释器中加入核验过的源码父目录。
    sys.path.insert(0, sys.argv[1])
    sys.exit(run_operation(cast(Operation, sys.argv[2]), Path(sys.argv[3])))
