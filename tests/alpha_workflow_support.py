"""仅在 pytest 私有目录管理原生夹具；工具及平台脚本均在只读 bwrap 挂载内执行。"""

import json
import subprocess  # 理由：验收必须跨真实解释器和 bwrap 边界。
from pathlib import Path
from typing import Any

import pytest

from rdp.infra.config import ToolsConfig
from rdp.jobs.agibot_alpha.worker import AdapterInvocation, adapter_command
from rdp.jobs.sandbox import SandboxSpec

# 使用平台的工具库配置定位只读程序，测试数据根始终另行临时登记。
TOOL = ToolsConfig().library_root / "agibot2lerobot"


@pytest.fixture(scope="module")
def alpha_raw(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """夹具创建后所有适配器调用都只读绑定它。"""
    raw = tmp_path_factory.mktemp("alpha-source")
    subprocess.run(  # noqa: S603  # 理由：固定沙箱及夹具程序，不接受命令输入。
        (
            "/usr/bin/bwrap",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",  # noqa: S108  # 理由：只挂载 bwrap 私有 tmpfs。
            "--bind",
            str(raw),
            str(raw),
            "--unshare-net",
            "--setenv",
            "PYTHONDONTWRITEBYTECODE",
            "1",
            "--",
            str(TOOL / ".venv/bin/python"),
            "-B",
            str(Path(__file__).with_name("alpha_fixture_writer.py")),
            str(raw),
        ),
        check=True,
        timeout=120,
    )
    return raw


def stage(raw: Path, base: Path, depth: str, phase: str, **kwargs: str) -> Any:
    """每阶段独立写目录，跨阶段只读挂入冻结件。"""
    task = kwargs.get("task_id", "all")
    requests = base / "requests"
    requests.mkdir(exist_ok=True)
    work = base / f"{phase}-{task}"
    work.mkdir(exist_ok=True)
    prepared = base / "prepared"
    prepared.mkdir(exist_ok=True)
    request = requests / f"{phase}-{task}.json"
    response = work / "result.json"
    request.write_text(
        json.dumps(
            {
                "phase": phase,
                "inputs": {
                    "raw_root": str(raw),
                    "prepared_root": str(prepared),
                    "work_dir": str(work),
                    "recipe_dir": str(TOOL / "configs"),
                    "depth": depth,
                },
                **kwargs,
            }
        )
    )
    readonly = [
        raw,
        requests,
        TOOL,
        *(Path(kwargs[key]) for key in ("plan", "output") if key in kwargs),
    ]
    writable = [work]
    (writable if phase == "prepare" else readonly).append(prepared)
    invocation = AdapterInvocation(
        TOOL, tuple(readonly), SandboxSpec(tuple(writable)), request, response
    )
    command = adapter_command(invocation, 180)
    subprocess.run(command.argv, cwd=command.cwd, timeout=command.timeout_s, check=True)  # noqa: S603  # 理由：真实受管命令，不经 shell。
    return json.loads(response.read_bytes())


def product(raw: Path, base: Path, depth: str, task: str) -> tuple[Path, Path]:
    """每次转换只消费一次真实计划，不用旧 CLI 重新规划。"""
    import hashlib

    stage(raw, base, depth, "prepare", task_id=task)
    plan = Path(stage(raw, base, depth, "plan", task_id=task))
    out = stage(
        raw,
        base,
        depth,
        "convert",
        plan=str(plan),
        plan_sha256=hashlib.sha256(plan.read_bytes()).hexdigest(),
    )
    return plan, Path(out)


def probe(output: Path, mode: str) -> Any:
    """只绑定当前假产物；变异进程无权修改登记源。"""
    command = (
        "/usr/bin/bwrap",
        "--ro-bind",
        "/",
        "/",
        "--tmpfs",
        "/tmp",  # noqa: S108  # 理由：只挂载 bwrap 私有 tmpfs。
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--bind",
        str(output),
        str(output),
        "--unshare-net",
        "--",
        str(TOOL / ".venv/bin/python"),
        "-B",
        str(Path(__file__).with_name("alpha_product_probe.py")),
        str(output),
        mode,
    )
    result = subprocess.run(command, capture_output=True, check=True, timeout=60)  # noqa: S603  # 理由：固定只读沙箱中只改当前测试产物。
    return json.loads(result.stdout)
