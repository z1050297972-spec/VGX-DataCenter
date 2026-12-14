"""极简工具清单动态发现与命令组装契约测试（ADR 0012 / ADR 0013）。"""

import stat
import tomllib
from pathlib import Path

import pytest

from rdp.infra.diagnostics import ConflictError, InputError
from rdp.jobs.errors import JobInputError, JobNotFoundError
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
    scan_tools,
    set_toml_top_level_category,
    update_tool_category,
    validate_tool_category,
)


def _make_executable(path: Path, body: str = "#!/bin/sh\necho ok\n") -> Path:
    """在临时目录中创建一个可执行脚本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_discover_in_dir_recursive_strict_manifest_and_exclusions(tmp_path: Path) -> None:
    """验证契约：仅递归扫描 rdp-tool.toml，忽略实验/隐藏/构建/软链目录，且不使用父目录名作默认分类。"""
    tools_root = tmp_path / "工具"
    # 1. 位于多层分类目录中的合规自包含清单。
    alpha_dir = tools_root / "数据集处理" / "alpha"
    _make_executable(alpha_dir / "bin" / "run.sh")
    (alpha_dir / "rdp-tool.toml").write_text(
        """
schema_version = 1
id = "alpha"
name = "Alpha 工具"
version = "0.4.0"
category = "数据集处理"
executable = "bin/run.sh"
output_layout = "multi_subdir"
target_datasets = ["agibot_world_2026", "agibot_world_alpha"]

[run]
args = ["stream", "--in", "{input_path}", "--out", "{output_dir}"]
""",
        encoding="utf-8",
    )
    # 同一工具目录下的其他 .toml 文件（如 Cargo.toml / configs/*.toml）不得被当作工具清单扫描。
    (alpha_dir / "Cargo.toml").write_text('[package]\nname = "alpha"\n', encoding="utf-8")
    (alpha_dir / "configs").mkdir()
    (alpha_dir / "configs" / "preset.toml").write_text("schema_version = 1\n", encoding="utf-8")

    # 2. 所在父目录名为“下载工具”，但清单未填 category（或仅空白）：禁止退回父目录名作默认分类。
    uncat_dir = tools_root / "下载工具" / "uncategorized_tool"
    _make_executable(uncat_dir / "cli")
    (uncat_dir / "rdp-tool.toml").write_text(
        """
schema_version = 1
id = "uncategorized_tool"
name = "未填分类工具"
category = "   "
executable = "cli"

[run]
args = ["{input_path}", "{output_dir}"]
""",
        encoding="utf-8",
    )

    # 3. 缺失可执行文件的工具与损坏清单分别隔离报错。
    missing_dir = tools_root / "检验工具" / "missing"
    missing_dir.mkdir(parents=True, exist_ok=True)
    (missing_dir / "rdp-tool.toml").write_text(
        """
schema_version = 1
id = "missing"
name = "缺程序工具"
category = "检验工具"
executable = "bin/not_here"

[run]
args = ["{input_path}"]
""",
        encoding="utf-8",
    )
    broken_dir = tools_root / "预训练与发布" / "broken"
    broken_dir.mkdir(parents=True, exist_ok=True)
    (broken_dir / "rdp-tool.toml").write_text("schema_version = [invalid\n", encoding="utf-8")

    # 4. 下列目录或软链中的清单必须全部跳过（含 _manifests、实验、隐藏目录、tests、软链）。
    for skipped_dir, tool_id in (
        (tools_root / "_manifests", "ignored_legacy_manifests"),
        (tools_root / "实验" / "exp_demo", "ignored_experiment"),
        (tools_root / ".git" / "hook_tool", "ignored_git"),
        (alpha_dir / ".venv" / "pkg_tool", "ignored_venv"),
        (tools_root / "数据集处理" / ".ruff_cache" / "c", "ignored_ruff"),
        (tools_root / "数据集处理" / "__pycache__" / "p", "ignored_pycache"),
        (tools_root / "数据集处理" / "node_modules" / "n", "ignored_node"),
        (tools_root / "数据集处理" / "target" / "t", "ignored_target"),
        (alpha_dir / "tests" / "fixture_tool", "ignored_tests"),
    ):
        _make_executable(skipped_dir / "run.sh")
        (skipped_dir / "rdp-tool.toml").write_text(
            f'schema_version = 1\nid = "{tool_id}"\nname = "{tool_id}"\nexecutable = "run.sh"\n[run]\nargs = ["run"]\n',
            encoding="utf-8",
        )
    # 兼容 _manifests/*.toml 旧命名也不再作为清单被加载。
    (tools_root / "_manifests" / "legacy.toml").write_text(
        'schema_version = 1\nid = "legacy_ext"\nname = "Legacy"\nexecutable = "run.sh"\n[run]\nargs = ["run"]\n',
        encoding="utf-8",
    )
    # 软链目录与软链 rdp-tool.toml 一律跳过。
    symlink_target = tmp_path / "external_real_tool"
    _make_executable(symlink_target / "run.sh")
    (symlink_target / "rdp-tool.toml").write_text(
        'schema_version = 1\nid = "symlinked_dir_tool"\nname = "Sym"\nexecutable = "run.sh"\n[run]\nargs = ["run"]\n',
        encoding="utf-8",
    )
    (tools_root / "数据集处理" / "sym_dir").symlink_to(symlink_target, target_is_directory=True)
    sym_manifest_dir = tools_root / "数据集处理" / "sym_manifest"
    _make_executable(sym_manifest_dir / "run.sh")
    (sym_manifest_dir / "rdp-tool.toml").symlink_to(alpha_dir / "rdp-tool.toml")

    scan = scan_tools(tmp_path)
    discovered = {item.tool_id: item for item in discover_tools(tmp_path)}
    assert scan.conflicts == ()
    assert set(discovered) == {"alpha", "broken", "missing", "uncategorized_tool"}
    assert discovered["alpha"].status == "ready"
    assert discovered["alpha"].manifest is not None
    assert discovered["alpha"].manifest.category == "数据集处理"
    assert discovered["alpha"].manifest.target_datasets == (
        "agibot_world_2026",
        "agibot_world_alpha",
    )
    assert discovered["uncategorized_tool"].status == "ready"
    assert discovered["uncategorized_tool"].manifest is not None
    assert discovered["uncategorized_tool"].manifest.category is None
    assert discovered["uncategorized_tool"].tool_dir == uncat_dir.resolve()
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

    # 2. 新清单支持任意合法动态单分类名称（自动裁剪首尾空白，空白视为 None）与 gpu_count 覆盖。
    multi = ToolManifest.model_validate(
        {
            "id": "multi_gpu_tool",
            "name": "多卡清洗工具",
            "executable": "run.sh",
            "category": "  数据集处理  ",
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
    assert multi.category == "数据集处理"
    assert resolve_tool_mode(multi, "default_2gpu").gpu_count == 2
    assert resolve_tool_mode(multi, "heavy_4gpu").gpu_count == 4
    assert resolve_tool_mode(multi, "cpu_check").gpu_count is None
    custom_cat = ToolManifest.model_validate(
        {
            "id": "custom_cat_tool",
            "name": "自定义分类工具",
            "executable": "run.sh",
            "category": "自定义工具集_v2",
            "run": {"args": ["a"]},
        }
    )
    assert custom_cat.category == "自定义工具集_v2"
    empty_cat = ToolManifest.model_validate(
        {
            "id": "empty_cat_tool",
            "name": "空白分类转空",
            "executable": "run.sh",
            "category": "   ",
            "run": {"args": ["a"]},
        }
    )
    assert empty_cat.category is None

    # 3. 越界 gpu_count 与非法/保留 category 被 Pydantic 及校验器拒绝。
    from pydantic import ValidationError

    for bad_category in (
        "bad/cat",
        "bad\\cat",
        "bad..cat",
        ".hidden",
        "bad\x00cat",
        "实验",
        "_manifests",
        "未分类",
        "ALL",
        "全部",
        "__pycache__",
        "tests",
    ):
        with pytest.raises(ValueError):
            validate_tool_category(bad_category)
        with pytest.raises(ValidationError):
            ToolManifest.model_validate(
                {
                    "id": "bad_cat",
                    "name": "非法分类",
                    "executable": "run.sh",
                    "category": bad_category,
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


def test_scan_tools_reports_duplicate_tool_ids_and_preserves_builtin_lookup(
    tmp_path: Path,
) -> None:
    """验证契约：递归扫描发现重复 tool_id 时上报冲突详情，并优先保留 ready 条目且不破坏内置查找。"""
    tools_root = tmp_path / "工具"
    dup_bad = tools_root / "a_first" / "dup_tool"
    dup_bad.mkdir(parents=True)
    (dup_bad / "rdp-tool.toml").write_text(
        'schema_version = 1\nid = "dup_tool"\nname = "坏复制"\ncategory = "旧分类"\nexecutable = "missing.sh"\n[run]\nargs = ["run"]\n',
        encoding="utf-8",
    )
    dup_good = tools_root / "z_second" / "dup_tool"
    _make_executable(dup_good / "run.sh")
    (dup_good / "rdp-tool.toml").write_text(
        'schema_version = 1\nid = "dup_tool"\nname = "好复制"\ncategory = "数据集处理"\nexecutable = "run.sh"\n[run]\nargs = ["run"]\n',
        encoding="utf-8",
    )

    validator_dir = tools_root / "检验工具" / "lerobot_validator"
    _make_executable(validator_dir / "run.sh")
    (validator_dir / "rdp-tool.toml").write_text(
        'schema_version = 1\nid = "lerobot_validator"\nname = "校验"\ncategory = "检验工具"\nexecutable = "run.sh"\n[run]\nargs = ["run"]\n',
        encoding="utf-8",
    )
    dl_dir = tools_root / "下载工具" / "rdp-dl"
    _make_executable(dl_dir / "bin" / "rdp-dl")
    (dl_dir / "rdp-tool.toml").write_text(
        'schema_version = 1\nid = "rdp-dl"\nname = "下载"\ncategory = "下载工具"\nexecutable = "bin/rdp-dl"\n[run]\nargs = ["run"]\n',
        encoding="utf-8",
    )

    scan = scan_tools(tmp_path)
    assert len(scan.conflicts) == 1
    conflict = scan.conflicts[0]
    assert conflict.tool_id == "dup_tool"
    assert conflict.selected_manifest_path == (dup_good / "rdp-tool.toml").resolve()
    assert conflict.manifest_paths == (
        (dup_bad / "rdp-tool.toml").resolve(),
        (dup_good / "rdp-tool.toml").resolve(),
    )
    by_id = {item.tool_id: item for item in scan.items}
    assert by_id["dup_tool"].status == "ready"
    assert find_tool(tmp_path, "lerobot_validator") is not None
    assert find_tool(tmp_path, "rdp-dl") is not None


def test_set_toml_top_level_category_preserves_comments_and_nested_sections() -> None:
    """验证契约：局部改写顶层 category 保留注释/结构，不误改 [params]/[modes] 下的同名键。"""
    source = """# 顶部说明注释
schema_version = 1
id = "demo"
name = "Demo 工具"
# 旧分类注释
category = "数据集处理"  # 行尾注释
executable = "bin/run"

[params.category]
type = "string"
default = "keep_me"

[run]
args = ["{input_path}"]
"""
    updated = set_toml_top_level_category(source, "自定义分类")
    assert "# 顶部说明注释" in updated
    assert "# 行尾注释" in updated
    assert 'category = "自定义分类"  # 行尾注释' in updated
    loaded = tomllib.loads(updated)
    assert loaded["category"] == "自定义分类"
    assert loaded["params"]["category"]["default"] == "keep_me"

    missing_cat = 'schema_version = 1\nid = "demo"\nname = "Demo"\nexecutable = "run"\n\n[run]\nargs = ["run"]\n'
    inserted = set_toml_top_level_category(missing_cat, "新建分类")
    assert tomllib.loads(inserted)["category"] == "新建分类"
    assert inserted.index('category = "新建分类"') < inserted.index("[run]")


def test_update_tool_category_moves_dir_rewrites_venv_deletes_empty_parent_and_handles_conflict(
    tmp_path: Path,
) -> None:
    """验证契约：修改分类原子移动目录、重写 .venv 纯文本路径、删空旧父目录，并处理碰撞与覆盖。"""
    tools_root = tmp_path / "工具"
    old_parent = tools_root / "旧分类"
    old_dir = old_parent / "agibot_demo"
    _make_executable(old_dir / "bin" / "run.sh")
    old_dir_resolved = str(old_dir.resolve())
    venv_dir = old_dir / ".venv"
    venv_dir.mkdir(parents=True)
    pyvenv = venv_dir / "pyvenv.cfg"
    pyvenv.write_text(
        f"home = /usr/bin\nprompt = agibot\ncommand = {old_dir_resolved}/.venv\n",
        encoding="utf-8",
    )
    pip_script = _make_executable(
        venv_dir / "bin" / "pip",
        f"#!{old_dir_resolved}/.venv/bin/python\nprint('pip')\n",
    )
    binary_file = venv_dir / "lib" / "native.so"
    binary_file.parent.mkdir(parents=True)
    binary_bytes = b"\x00\x01ELF" + old_dir_resolved.encode("utf-8") + b"\x00"
    binary_file.write_bytes(binary_bytes)
    (old_dir / "rdp-tool.toml").write_text(
        """# 保留头注释
schema_version = 1
id = "agibot_demo"
name = "Agibot Demo"
category = "旧分类"
tool_dir = "."
executable = "bin/run.sh"

[run]
args = ["{input_path}"]
""",
        encoding="utf-8",
    )
    # 同时保留「实验」目录（必须永不被清理）。
    (tools_root / "实验").mkdir(parents=True, exist_ok=True)

    result = update_tool_category(tmp_path, "agibot_demo", "  新自定义分类  ")
    new_dir = (tools_root / "新自定义分类" / "agibot_demo").resolve()
    assert result.old_category == "旧分类"
    assert result.new_category == "新自定义分类"
    assert result.old_relative_path == "旧分类/agibot_demo"
    assert result.new_relative_path == "新自定义分类/agibot_demo"
    assert result.moved is True
    assert result.tool.tool_dir == new_dir
    assert not old_parent.exists()
    assert (tools_root / "实验").is_dir()
    assert "新自定义分类" in (new_dir / "rdp-tool.toml").read_text(encoding="utf-8")
    assert "# 保留头注释" in (new_dir / "rdp-tool.toml").read_text(encoding="utf-8")
    assert str(new_dir) in (new_dir / ".venv" / "pyvenv.cfg").read_text(encoding="utf-8")
    assert old_dir_resolved not in (new_dir / ".venv" / "pyvenv.cfg").read_text(encoding="utf-8")
    new_pip = new_dir / ".venv" / "bin" / "pip"
    assert new_pip.read_text(encoding="utf-8").startswith(f"#!{new_dir}/.venv/bin/python")
    assert bool(new_pip.stat().st_mode & stat.S_IXUSR)
    assert (new_dir / ".venv" / "lib" / "native.so").read_bytes() == binary_bytes

    # 目标分类下存在同名目录：overwrite=False 报 409 冲突且保留双方目录，overwrite=True 覆盖成功。
    conflict_dir = tools_root / "冲突分类" / "agibot_demo"
    conflict_dir.mkdir(parents=True)
    (conflict_dir / "stale.txt").write_text("stale", encoding="utf-8")
    with pytest.raises(ConflictError) as conflict_err:
        update_tool_category(tmp_path, "agibot_demo", "冲突分类", overwrite=False)
    assert conflict_err.value.diagnostics[0].rule == "TOOL_CATEGORY_TARGET_EXISTS"
    assert new_dir.is_dir()
    assert (conflict_dir / "stale.txt").is_file()

    overwritten = update_tool_category(tmp_path, "agibot_demo", "冲突分类", overwrite=True)
    final_dir = conflict_dir.resolve()
    assert overwritten.tool.tool_dir == final_dir
    assert overwritten.moved is True
    assert not (tools_root / "新自定义分类").exists()
    assert not (final_dir / "stale.txt").exists()
    assert (final_dir / "rdp-tool.toml").is_file()

    # 工具本身位于工具库顶层且目录名等于目标分类名时，安全暂存移动不报错。
    same_name_dir = tools_root / "同名分类"
    _make_executable(same_name_dir / "run.sh")
    (same_name_dir / "rdp-tool.toml").write_text(
        'schema_version = 1\nid = "same_name_tool"\nname = "同名"\nexecutable = "run.sh"\n[run]\nargs = ["run"]\n',
        encoding="utf-8",
    )
    same_res = update_tool_category(tmp_path, "same_name_tool", "同名分类")
    assert same_res.tool.tool_dir == (tools_root / "同名分类" / "同名分类").resolve()
    assert (tools_root / "同名分类" / "同名分类" / "rdp-tool.toml").is_file()

    # 校验错误路径：不存在的工具、非法分类、外置目录、重复 tool_id。
    with pytest.raises(JobNotFoundError):
        update_tool_category(tmp_path, "not_exists", "新分类")
    with pytest.raises(JobInputError):
        update_tool_category(tmp_path, "same_name_tool", "未分类")

    ext_tool_dir = tools_root / "杂项" / "ext_wrapper"
    ext_target = tmp_path / "outside_tool"
    _make_executable(ext_target / "run.sh")
    ext_tool_dir.mkdir(parents=True)
    (ext_tool_dir / "rdp-tool.toml").write_text(
        f'schema_version = 1\nid = "ext_wrapper"\nname = "外置"\ntool_dir = "{ext_target}"\nexecutable = "run.sh"\n[run]\nargs = ["run"]\n',
        encoding="utf-8",
    )
    with pytest.raises(InputError) as ext_err:
        update_tool_category(tmp_path, "ext_wrapper", "下载工具")
    assert ext_err.value.diagnostics[0].rule == "TOOL_EXTERNAL_DIR_UNSUPPORTED"

    dup_copy = tools_root / "重复" / "same_name_tool_dup"
    _make_executable(dup_copy / "run.sh")
    (dup_copy / "rdp-tool.toml").write_text(
        'schema_version = 1\nid = "same_name_tool"\nname = "重复"\nexecutable = "run.sh"\n[run]\nargs = ["run"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ConflictError) as dup_err:
        update_tool_category(tmp_path, "same_name_tool", "下载工具")
    assert dup_err.value.diagnostics[0].rule == "TOOL_DUPLICATE_ID"
    assert pip_script.name == "pip"
