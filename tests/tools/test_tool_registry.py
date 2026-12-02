"""M4 工具登记关键行为；只读真实登记包，程序与改写后的清单都位于 tmp。"""

import hashlib
import shutil
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from rdp.tools.manifest import ToolManifest
from rdp.tools.registry import load_tool_registry
from tests._paths import REPO_ROOT
from tests.tools.tool_registry_support import isolated_tool_cache as isolated_tool_cache
from tests.tools.tool_registry_support import tool_files


@pytest.mark.parametrize("missing", ["tree", "tree_sha256", "preview_inputs", "cleaning"])
def test_manifest_rejects_incomplete_tree_or_preview(tmp_path: Path, missing: str) -> None:
    """M4.6：目录指纹必须成对登记，预览必须有全部占位符及清洗规则。"""
    files = tool_files(tmp_path)
    data = tomllib.loads((files.package / "tool.toml").read_text())
    data["program"].update(tree="source", tree_sha256="a" * 64)
    data["command"]["preview"] = ["{config}", "{rules}", "{cache}", "{result}", "{inputs}"]
    # 先确认完整扩展可读，避免测试因不认识新增字段而误判为成功。
    manifest = ToolManifest.model_validate(data)
    assert manifest.program.tree == "source"
    if missing in {"tree", "tree_sha256"}:
        del data["program"][missing]
    elif missing == "preview_inputs":
        data["command"]["preview"].remove("{inputs}")
    else:
        data["cleaning"] = {}
    with pytest.raises(ValidationError):
        ToolManifest.model_validate(data)


def test_real_manifest_is_valid() -> None:
    """验收 3：真实登记清单通过校验，只检查登记包内配置，不访问工具库。"""
    package = REPO_ROOT / "tools" / "mcap2lerobot"
    manifest = ToolManifest.model_validate(
        tomllib.loads((package / "tool.toml").read_text(encoding="utf-8")),
        context={"package_dir": package},
    )
    assert manifest.tool.name == "mcap2lerobot"
    assert manifest.models == {"Galaxea R1 Lite": "configs/r1lite.toml"}
    assert manifest.io.output_versions == ("v3.0", "v2.1")


def test_real_egopro2lerobot_standalone_manifest_is_valid_and_skips_jobs(tmp_path: Path) -> None:
    """独立 CLI 登记包通过清单校验，但不向旧版转换或清洗作业表注册可执行作业。"""
    from rdp.infra.config import StorageRootConfig, ToolsConfig
    from rdp.jobs.cleaning.registration import register_cleaning_jobs
    from rdp.jobs.conversion.registration import register_conversion_jobs
    from rdp.jobs.registry import JobRegistry

    package = REPO_ROOT / "tools" / "egopro2lerobot"
    manifest = ToolManifest.model_validate(
        tomllib.loads((package / "tool.toml").read_text(encoding="utf-8")),
        context={"package_dir": package},
    )
    assert manifest.tool.name == "egopro2lerobot"
    assert manifest.runtime.progress == "standalone-cli"
    assert manifest.io.output_versions == ("v3.0",)

    # standalone-cli 不允许声明平台清洗规则或 preview 命令。
    bad_data = tomllib.loads((package / "tool.toml").read_text(encoding="utf-8"))
    bad_data["command"]["preview"] = ["inspect", "{inputs}"]
    with pytest.raises(ValidationError):
        ToolManifest.model_validate(bad_data, context={"package_dir": package})

    registry_dir = tmp_path / "tools"
    shutil.copytree(package, registry_dir / "egopro2lerobot")
    tools_cfg = ToolsConfig(registry_dir=registry_dir, library_root=tmp_path / "lib")
    roots = (StorageRootConfig(name="nas", path=tmp_path / "nas", writable=True),)

    job_registry = JobRegistry()
    register_conversion_jobs(job_registry, tools_cfg, roots, None)
    register_cleaning_jobs(job_registry, tools_cfg, None)
    assert job_registry.lookup("convert_egopro2lerobot") is None
    assert job_registry.lookup("cleaning_preview_egopro2lerobot") is None


def test_program_changes_and_removal_change_status(tmp_path: Path) -> None:
    """验收 1：程序可用、同大小改一字节后指纹不符、删除后找不到；诊断给出独立指纹。"""
    files = tool_files(tmp_path)
    registry = load_tool_registry(files.registry, files.library)
    assert registry.items[0].status == "可用"
    assert registry.items[0].diagnostics == ()
    assert registry.items[0].fingerprint == hashlib.sha256(b"test program v1\n").hexdigest()

    changed = b"test program v2\n"
    files.program.write_bytes(changed)
    item = load_tool_registry(files.registry, files.library).items[0]
    assert item.status == "指纹不符"
    diagnostic = item.diagnostics[0]
    assert {obj.key: obj.value for obj in diagnostic.objects} == {
        "tool": "mcap2lerobot",
        "program": str(files.program),
    }
    assert hashlib.sha256(changed).hexdigest()[:12] in diagnostic.actual
    assert "16 字节" in diagnostic.actual
    assert hashlib.sha256(b"test program v1\n").hexdigest()[:12] in (diagnostic.expected or "")
    assert diagnostic.consequence == "不能用于转换"
    assert diagnostic.next_step == "工具程序已变化，需要执行线重新登记"

    files.program.unlink()
    assert load_tool_registry(files.registry, files.library).items[0].status == "程序找不到"


def test_source_tree_fingerprint_tracks_python_sources(tmp_path: Path) -> None:
    """M4.6：源码改写或增加即失配，缓存目录不参与，源码目录丢失时不可用。"""
    files = tool_files(tmp_path)
    tree = files.library / "mcap2lerobot/source"
    (tree / "nested").mkdir(parents=True)
    (tree / "z.py").write_bytes(b"last = 1\n")
    first = tree / "nested/a.py"
    first.write_bytes(b"first = 2\n")
    # 独立参考实现直接拼接协议字节，生产实现不得复用这份期望计算。
    records = [
        path.relative_to(tree).as_posix().encode()
        + b"\0"
        + hashlib.sha256(path.read_bytes()).hexdigest().encode()
        + b"\n"
        for path in sorted(tree.rglob("*.py"))
    ]
    expected = hashlib.sha256(b"".join(records)).hexdigest()
    manifest_path = files.package / "tool.toml"
    manifest_path.write_text(
        manifest_path.read_text().replace(
            "[program]", f'[program]\ntree = "source"\ntree_sha256 = "{expected}"'
        )
    )
    item = load_tool_registry(files.registry, files.library).items[0]
    assert item.status == "可用"
    program = tomllib.loads(manifest_path.read_text())["program"]
    identity = (
        f"launcher+tree-v1\0{program['path']}\0{program['size']}\0"
        f"{program['sha256']}\0source\0{expected}"
    )
    assert item.fingerprint == hashlib.sha256(identity.encode()).hexdigest()
    cache = tree / "__pycache__"
    cache.mkdir()
    (cache / "x.pyc").write_bytes(b"ignored")
    assert load_tool_registry(files.registry, files.library).items[0].status == "可用"
    shutil.rmtree(cache)
    assert load_tool_registry(files.registry, files.library).items[0].status == "可用"
    first.write_bytes(b"changed = 3\n")
    item = load_tool_registry(files.registry, files.library).items[0]
    assert item.status == "可用"
    assert item.actual_tree_sha256 is not None and item.actual_tree_sha256 != expected
    assert item.diagnostics[0].level.value == "warning"
    assert "源码目录" in item.diagnostics[0].actual
    assert expected[:12] in (item.diagnostics[0].expected or "")
    first.write_bytes(b"first = 2\n")
    (tree / "new.py").write_bytes(b"new = 4\n")
    added = load_tool_registry(files.registry, files.library).items[0]
    assert added.status == "可用" and added.actual_tree_sha256 != expected
    assert added.diagnostics[0].level.value == "warning"
    shutil.rmtree(tree)
    assert load_tool_registry(files.registry, files.library).items[0].status == "程序找不到"


@pytest.mark.parametrize("invalid", ["name", "force", "missing_output"])
def test_invalid_manifest_does_not_hide_other_tools(tmp_path: Path, invalid: str) -> None:
    """验收 2：名字不符、强制覆盖和缺输出占位符各自使清单无效，其他工具仍可用。"""
    files = tool_files(tmp_path)
    bad = files.registry / "bad2tool"
    shutil.copytree(files.package, bad)
    manifest = bad / "tool.toml"
    text = manifest.read_text(encoding="utf-8")
    if invalid != "name":
        text = text.replace('name = "mcap2lerobot"', 'name = "bad2tool"')
    if invalid == "force":
        text = text.replace('["convert",', '["convert", "--force",')
    elif invalid == "missing_output":
        text = text.replace('"{output}", ', "")
    manifest.write_text(text, encoding="utf-8")

    broken, usable = load_tool_registry(files.registry, files.library).items
    assert broken.name == "bad2tool" and broken.status == "清单无效"
    assert usable.name == "mcap2lerobot" and usable.status == "可用"
    diagnostic = broken.diagnostics[0]
    assert {obj.key: obj.value for obj in diagnostic.objects}["tool"] == "bad2tool"
    expected_field = "tool.name" if invalid == "name" else "command.convert"
    assert expected_field in diagnostic.actual
    assert diagnostic.expected and diagnostic.next_step
    assert diagnostic.consequence == "不能用于转换"
