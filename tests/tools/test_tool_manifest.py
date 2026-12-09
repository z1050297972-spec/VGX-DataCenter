"""极简工具清单动态发现与命令组装契约测试（ADR 0012 / ADR 0013）。"""

import stat
import tomllib
from pathlib import Path

import pytest

from rdp.infra.diagnostics import InputError
from rdp.jobs.tool_runner import (
    DiscoveredTool,
    ToolContext,
    ToolManifest,
    build_command_argv,
    discover_tools,
    find_tool,
    normalize_params,
    resolve_output_version,
    resolve_tool_mode,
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
target_datasets = ["agibot_world_2026", "agibot_world_alpha"]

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
    assert discovered["alpha"].manifest is not None
    assert discovered["alpha"].manifest.target_datasets == (
        "agibot_world_2026",
        "agibot_world_alpha",
    )
    assert discovered["third_party"].status == "ready"
    assert discovered["third_party"].manifest is not None
    assert discovered["third_party"].manifest.target_datasets == ()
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


def test_bool_false_flag_multimode_preflight_and_output_version(tmp_path: Path) -> None:
    """验证契约：支持 bool 反向 false_flag、多模式参数作用域、preflight 传参与格式版本模板解析。"""
    tools_root = tmp_path / "工具"
    script = _make_executable(tools_root / "multi" / "cli.sh")
    (tools_root / "multi" / "rdp-tool.toml").write_text(
        """
schema_version = 1
id = "multi"
name = "多模式工具"
executable = "cli.sh"
requires_gpu = true
output_format = "lerobot"
output_version = "{param.format}"

[[modes]]
id = "convert"
label = "转换"
default_ingest_mode = "new_dataset"

[modes.preflight]
args = ["inspect", "--raw-root", "{input_path}", "--task-id", "{param.task_ids}"]

[modes.run]
args = ["convert", "--in", "{input_path}", "--out", "{output_dir}", "--format", "{param.format}"]

[[modes]]
id = "verify"
label = "只读校验"
requires_gpu = false
default_ingest_mode = "none"

[modes.run]
args = ["verify", "{input_path}"]

[[params]]
key = "task_ids"
label = "任务列表"
kind = "tokens"
flag = "--task-id"
default = "all"
required = true
modes = ["convert"]

[[params]]
key = "format"
label = "版本"
kind = "select"
default = "v2.1"
options = ["v2.1", "v3.0"]
required = true
modes = ["convert"]

[[params]]
key = "skip_depth"
label = "跳过深度图"
kind = "bool"
flag = "--skip-depth"
false_flag = "--with-depth"
default = true
modes = ["convert"]

[[params]]
key = "verbose"
label = "详细日志"
kind = "bool"
flag = "-v"
default = false
group = "高级"
modes = ["verify"]
""",
        encoding="utf-8",
    )
    tool = find_tool(tmp_path, "multi")
    assert tool.manifest is not None

    convert_mode = resolve_tool_mode(tool.manifest, "convert")
    assert convert_mode.requires_gpu is True
    assert convert_mode.default_ingest_mode == "new_dataset"
    assert convert_mode.uses_output_dir is True

    verify_mode = resolve_tool_mode(tool.manifest, "verify")
    assert verify_mode.requires_gpu is False
    assert verify_mode.default_ingest_mode == "none"
    assert verify_mode.uses_output_dir is False

    # 关闭 skip_depth 必须输出反向 flag --with-depth，而 preflight 正确展开 --task-id tokens。
    params = normalize_params(
        tool.manifest,
        {"task_ids": "365 368", "format": "v2.1", "skip_depth": False},
        mode_id="convert",
    )
    assert resolve_output_version(convert_mode, params) == "2.1"
    ctx = ToolContext(
        tool=tool,
        input_path=tmp_path / "raw",
        output_dir=tmp_path / "out",
        scratch_dir=tmp_path / "tmp",
        params=params,
        mode_id="convert",
    )
    assert build_command_argv(ctx, mode="preflight") == (
        str(script.resolve()),
        "inspect",
        "--raw-root",
        str(tmp_path / "raw"),
        "--task-id",
        "365",
        "368",
    )
    run_argv = build_command_argv(ctx, mode="run")
    assert "--with-depth" in run_argv and "--skip-depth" not in run_argv
    assert "--task-id" in run_argv and "365" in run_argv and "368" in run_argv

    # 跨模式参数与未知模式均被拒绝。
    with pytest.raises(InputError):
        normalize_params(tool.manifest, {"verbose": True}, mode_id="convert")
    with pytest.raises(InputError):
        normalize_params(tool.manifest, {}, mode_id="no_such_mode")


def test_example_manifests_validate_and_render_cli_flags(tmp_path: Path) -> None:
    """验证契约：docs/tools/examples 下的四份样例清单全部合法且能正确组装各工具真实 CLI 参数。"""
    examples_dir = Path(__file__).resolve().parents[2] / "docs" / "tools" / "examples"
    expected_files = (
        "agibot2026.toml",
        "agibot2lerobot.toml",
        "egopro2lerobot.toml",
        "mcap2lerobot.toml",
    )
    loaded: dict[str, ToolManifest] = {}
    for filename in expected_files:
        raw = tomllib.loads((examples_dir / filename).read_text(encoding="utf-8"))
        manifest = ToolManifest.model_validate(raw)
        loaded[manifest.id] = manifest

    # agibot2026 不应全局强占 GPU，且提供 pipeline/extract/clean/verify 等完整模式和清洗参数。
    g2 = loaded["agibot2026"]
    assert g2.requires_gpu is False
    g2_tool = DiscoveredTool(
        g2.id,
        examples_dir / "agibot2026.toml",
        tmp_path,
        tmp_path / "agibot2026",
        "ready",
        None,
        g2,
    )
    g2_params = normalize_params(
        g2, {"long_static_s": 2.5, "no_visual": True, "no_spaces": True}, mode_id="pipeline"
    )
    g2_argv = build_command_argv(
        ToolContext(
            g2_tool, tmp_path / "in", tmp_path / "out", tmp_path / "tmp", g2_params, "pipeline"
        ),
        mode="run",
    )
    assert "--long-static-s" in g2_argv and "2.5" in g2_argv and "--no-visual" in g2_argv
    assert "--no-spaces" in g2_argv
    assert resolve_output_version(resolve_tool_mode(g2, "pipeline"), g2_params) == "2.1"
    assert resolve_tool_mode(g2, "verify").default_ingest_mode == "none"

    # agibot2lerobot 关闭 skip_depth 传 --with-depth，preflight 传 --task-id。
    alpha = loaded["agibot2lerobot"]
    alpha_tool = DiscoveredTool(
        alpha.id,
        examples_dir / "agibot2lerobot.toml",
        tmp_path,
        tmp_path / "agibot2lerobot",
        "ready",
        None,
        alpha,
    )
    alpha_params = normalize_params(
        alpha,
        {"task_ids": "365 368", "skip_depth": False, "with_subtask_index": False},
        mode_id="stream",
    )
    alpha_ctx = ToolContext(
        alpha_tool, tmp_path / "in", tmp_path / "out", tmp_path / "tmp", alpha_params, "stream"
    )
    assert "--task-id" in build_command_argv(alpha_ctx, mode="preflight")
    alpha_run = build_command_argv(alpha_ctx, mode="run")
    assert "--with-depth" in alpha_run and "--no-subtask-index" in alpha_run

    # mcap2lerobot 的 verify/info 模式不申请 GPU；egopro2lerobot 支持多模式参数与只读校验。
    mcap = loaded["mcap2lerobot"]
    assert resolve_tool_mode(mcap, "convert").requires_gpu is True
    assert resolve_tool_mode(mcap, "verify").requires_gpu is False
    assert resolve_tool_mode(mcap, "info").requires_gpu is False

    ego = loaded["egopro2lerobot"]
    assert ego.requires_gpu is False
    ego_tool = DiscoveredTool(
        ego.id,
        examples_dir / "egopro2lerobot.toml",
        tmp_path,
        tmp_path / "egopro2lerobot",
        "ready",
        None,
        ego,
    )
    extra_raw = str(tmp_path / "extra_raw")
    ego_params = normalize_params(
        ego,
        {
            "extra_raw_root": extra_raw,
            "workers": 1,
            "verify_hash": True,
        },
        mode_id="stream",
    )
    ego_ctx = ToolContext(
        ego_tool, tmp_path / "in", tmp_path / "out", tmp_path / "tmp", ego_params, "stream"
    )
    assert build_command_argv(ego_ctx, mode="preflight")[1:3] == ("inspect", "--raw-root")
    ego_run = build_command_argv(ego_ctx, mode="run")
    assert extra_raw in ego_run and "--workers" in ego_run and "1" in ego_run
    assert "--verify-hash" in ego_run
    assert resolve_tool_mode(ego, "verify").default_ingest_mode == "none"

    # rdp-dl 默认 limit_rate=0.0 表示不限速，不应追加 --limit-rate 0.0；显式指定正数时正常追加。
    rdp_dl = ToolManifest.model_validate(
        tomllib.loads((examples_dir / "rdp-dl.toml").read_text(encoding="utf-8"))
    )
    dl_tool = DiscoveredTool(
        rdp_dl.id,
        examples_dir / "rdp-dl.toml",
        tmp_path,
        tmp_path / "rdp-dl",
        "ready",
        None,
        rdp_dl,
    )
    dl_default = normalize_params(rdp_dl, {"repo": "lerobot/pusht"}, mode_id="download")
    dl_argv_default = build_command_argv(
        ToolContext(dl_tool, None, tmp_path / "out", tmp_path / "tmp", dl_default, "download"),
        mode="run",
    )
    assert "--limit-rate" not in dl_argv_default
    dl_limited = normalize_params(
        rdp_dl, {"repo": "lerobot/pusht", "limit_rate": 12.5}, mode_id="download"
    )
    dl_argv_limited = build_command_argv(
        ToolContext(dl_tool, None, tmp_path / "out", tmp_path / "tmp", dl_limited, "download"),
        mode="run",
    )
    assert "--limit-rate" in dl_argv_limited and "12.5" in dl_argv_limited


def test_contract_c1_category_and_gpu_count_optional_and_override() -> None:
    """契约（Contract C1）：category 与 gpu_count 严格可选向后兼容；requires_gpu 未填 gpu_count 默认 1，模式级可覆盖。"""
    # 1. 旧清单缺省 category/gpu_count：requires_gpu=False -> gpu_count=None；requires_gpu=True -> 默认 1。
    legacy_cpu = ToolManifest.model_validate(
        {"id": "legacy_cpu", "name": "旧 CPU 工具", "executable": "run.sh", "run": {"args": ["ok"]}}
    )
    assert legacy_cpu.category is None
    assert legacy_cpu.gpu_count is None
    assert resolve_tool_mode(legacy_cpu).gpu_count is None

    legacy_gpu = ToolManifest.model_validate(
        {
            "id": "legacy_gpu",
            "name": "旧 GPU 工具",
            "executable": "run.sh",
            "requires_gpu": True,
            "run": {"args": ["ok"]},
        }
    )
    assert resolve_tool_mode(legacy_gpu).gpu_count == 1

    # 2. 新清单带 category 与工具/模式级 gpu_count 覆盖。
    multi = ToolManifest.model_validate(
        {
            "id": "multi_gpu_tool",
            "name": "多卡清洗工具",
            "executable": "run.sh",
            "category": "cleaning_adapt",
            "requires_gpu": True,
            "gpu_count": 2,
            "modes": [
                {"id": "default_2gpu", "label": "默认双卡", "run": {"args": ["a"]}},
                {"id": "heavy_4gpu", "label": "四卡重算", "gpu_count": 4, "run": {"args": ["b"]}},
                {
                    "id": "cpu_check",
                    "label": "CPU 预检",
                    "requires_gpu": False,
                    "run": {"args": ["c"]},
                },
            ],
        }
    )
    assert multi.category == "cleaning_adapt"
    assert resolve_tool_mode(multi, "default_2gpu").gpu_count == 2
    assert resolve_tool_mode(multi, "heavy_4gpu").gpu_count == 4
    assert resolve_tool_mode(multi, "cpu_check").gpu_count is None

    # 3. 越界 gpu_count 与未知 category 被 Pydantic 拒绝。
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ToolManifest.model_validate(
            {
                "id": "bad_cat",
                "name": "非法分类",
                "executable": "run.sh",
                "category": "unknown_cat",
                "run": {"args": ["a"]},
            }
        )
    with pytest.raises(ValidationError):
        ToolManifest.model_validate(
            {
                "id": "bad_gpu",
                "name": "越界卡数",
                "executable": "run.sh",
                "requires_gpu": True,
                "gpu_count": 9,
                "run": {"args": ["a"]},
            }
        )
