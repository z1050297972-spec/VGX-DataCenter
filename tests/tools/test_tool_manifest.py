"""极简工具清单动态发现与命令组装契约测试（ADR 0012 / ADR 0013）。"""

import stat
from pathlib import Path

import pytest

from rdp.infra.diagnostics import InputError
from rdp.jobs.tool_runner import (
    ToolContext,
    build_command_argv,
    discover_tools,
    find_tool,
    normalize_params,
)


def _make_executable(path: Path, body: str = "#!/bin/sh\necho ok\n") -> Path:
    """在临时目录中创建一个可执行脚本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_discover_in_dir_external_and_invalid_manifests(tmp_path: Path) -> None:
    """验证契约：动态扫描目录内 rdp-tool.toml 与 _manifests/*.toml，坏清单与缺程序互相隔离。"""
    tools_root = tmp_path / "工具"
    _make_executable(tools_root / "alpha" / "bin" / "run.sh")
    (tools_root / "alpha" / "rdp-tool.toml").write_text(
        """
schema_version = 1
id = "alpha"
name = "Alpha 工具"
version = "0.4.0"
executable = "bin/run.sh"
output_layout = "multi_subdir"

[run]
args = ["stream", "--in", "{input_path}", "--out", "{output_dir}"]
""",
        encoding="utf-8",
    )
    # 外置清单用于不改动原目录的第三方工具。
    _make_executable(tools_root / "third_party" / "cli")
    ext_dir = tools_root / "_manifests"
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "third_party.toml").write_text(
        """
schema_version = 1
id = "third_party"
name = "第三方工具"
tool_dir = "../third_party"
executable = "cli"

[run]
args = ["{input_path}", "{output_dir}"]
""",
        encoding="utf-8",
    )
    # 缺失可执行文件的工具不会影响其他工具。
    (tools_root / "missing" / "rdp-tool.toml").parent.mkdir(parents=True, exist_ok=True)
    (tools_root / "missing" / "rdp-tool.toml").write_text(
        """
schema_version = 1
id = "missing"
name = "缺程序工具"
executable = "bin/not_here"

[run]
args = ["{input_path}"]
""",
        encoding="utf-8",
    )
    # 损坏 TOML 仅隔离报错。
    (ext_dir / "broken.toml").write_text("schema_version = [invalid\n", encoding="utf-8")

    discovered = {item.tool_id: item for item in discover_tools(tmp_path)}
    assert set(discovered) == {"alpha", "broken", "missing", "third_party"}
    assert discovered["alpha"].status == "ready"
    assert discovered["third_party"].status == "ready"
    assert discovered["third_party"].tool_dir == (tools_root / "third_party").resolve()
    assert discovered["missing"].status == "missing_executable"
    assert discovered["broken"].status == "invalid"


def test_no_fingerprint_gate_when_executable_changes(tmp_path: Path) -> None:
    """验证契约（ADR 0012）：独立工具内容修改后无需同步任何指纹即可立即识别并运行。"""
    tools_root = tmp_path / "工具"
    script = _make_executable(tools_root / "demo" / "run.sh", "#!/bin/sh\necho v1\n")
    (tools_root / "demo" / "rdp-tool.toml").write_text(
        """
schema_version = 1
id = "demo"
name = "Demo"
executable = "run.sh"

[run]
args = ["{input_path}"]
""",
        encoding="utf-8",
    )
    assert find_tool(tmp_path, "demo").status == "ready"
    # 直接改写工具脚本内容，不应被任何指纹锁阻断。
    script.write_text("#!/bin/sh\necho v2-modified\n", encoding="utf-8")
    assert find_tool(tmp_path, "demo").status == "ready"


def test_normalize_params_and_build_argv_without_shell(tmp_path: Path) -> None:
    """验证契约：支持默认值、select、tokens 拆分、bool/可选 flag 及 preflight/run/resume 模板。"""
    tools_root = tmp_path / "工具"
    script = _make_executable(tools_root / "conv" / "conv.sh")
    (tools_root / "conv" / "rdp-tool.toml").write_text(
        """
schema_version = 1
id = "conv"
name = "转换器"
executable = "conv.sh"

[preflight]
args = ["check", "{input_path}"]

[run]
args = ["run", "--fmt", "{param.format}", "--in", "{input_path}", "--out", "{output_dir}", "--tmp", "{scratch_dir}"]

[resume]
args = ["run", "--resume", "--fmt", "{param.format}", "--in", "{input_path}", "--out", "{output_dir}"]

[[params]]
key = "format"
label = "格式"
kind = "select"
default = "v3.0"
options = ["v2.1", "v3.0"]
required = true

[[params]]
key = "task_ids"
label = "任务列表"
kind = "tokens"
flag = "--task-id"
default = "all"
required = true

[[params]]
key = "skip_depth"
label = "跳过深度"
kind = "bool"
flag = "--skip-depth"
default = false

[[params]]
key = "note"
label = "备注"
kind = "string"
flag = "--note"
""",
        encoding="utf-8",
    )
    tool = find_tool(tmp_path, "conv")
    assert tool.manifest is not None
    normalized = normalize_params(
        tool.manifest,
        {"task_ids": "365 368", "skip_depth": True, "note": "hello world"},
    )
    assert normalized == {
        "format": "v3.0",
        "task_ids": "365 368",
        "skip_depth": True,
        "note": "hello world",
    }
    ctx = ToolContext(
        tool=tool,
        input_path=tmp_path / "in",
        output_dir=tmp_path / "out",
        scratch_dir=tmp_path / "scratch",
        params=normalized,
    )
    assert build_command_argv(ctx, mode="preflight") == (
        str(script.resolve()),
        "check",
        str(tmp_path / "in"),
    )
    assert build_command_argv(ctx, mode="run") == (
        str(script.resolve()),
        "run",
        "--fmt",
        "v3.0",
        "--in",
        str(tmp_path / "in"),
        "--out",
        str(tmp_path / "out"),
        "--tmp",
        str(tmp_path / "scratch"),
        "--task-id",
        "365",
        "368",
        "--skip-depth",
        "--note",
        "hello world",
    )
    assert "--resume" in build_command_argv(ctx, mode="resume")

    # 未知参数键和非法 select 选项均被拒绝。
    with pytest.raises(InputError):
        normalize_params(tool.manifest, {"unknown_key": "1"})
    with pytest.raises(InputError):
        normalize_params(tool.manifest, {"format": "v9.9"})
