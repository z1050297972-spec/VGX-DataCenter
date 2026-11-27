"""M4.6-02 离线工具参数契约；仅构造命令，不执行工具或解释器。"""

from pathlib import Path

from rdp.jobs.conversion.lerobot import environment_argv
from rdp.jobs.tool_environment import offline_tool_argv


def test_offline_tool_argv(tmp_path: Path) -> None:
    """验收4：不再注入临时离线环境变量壳层，原样保留带空格的命令参数且不创建多余目录。"""
    argv = ("/tool/bin/agibot2lerobot", "--config", "with spaces.toml")
    assert offline_tool_argv(tmp_path, argv) == argv
    assert not (tmp_path / "hf-home").exists()


def test_lerobot_environment_keeps_isolated_interpreter_flags(tmp_path: Path) -> None:
    """验收4：LeRobot 复用环境包装后仍带 -I 和 -B，直接调用解释器。"""
    assert environment_argv(Path("/tool/python"), tmp_path, ("-c", "pass")) == (
        "/tool/python",
        "-I",
        "-B",
        "-c",
        "pass",
    )
