"""M5-09 离线 wheel 命令验收；使用小文件，不读取真实离线包。"""

import io
import zipfile
from contextlib import nullcontext
from pathlib import Path

from rdp.infra import viz_relay
from rdp.ops.cli import Console, run_cli
from tests.ops.ops_support import runtime_inputs


def test_wheel_command_rejects_checksum_without_writing(tmp_path: Path) -> None:
    """验收 6：非法非 zip wheel 时运维命令失败，状态目录没有新增产物。"""
    inputs = runtime_inputs(tmp_path, migrated=False)
    package = tmp_path / viz_relay.WHEEL_FILENAME
    package.write_bytes(b"not the approved wheel")
    stderr = io.StringIO()
    console = Console(io.StringIO(), stderr, lambda _: "")
    assert (
        run_cli(
            ["install-viz-relay-wheel", str(package)],
            inputs=inputs,
            console=console,
            web=lambda _: 0,
            signals=lambda _: nullcontext(),
        )
        == 1
    )
    assert not (inputs.home / "state").exists()


def test_wheel_command_installs_verified_local_file(tmp_path: Path) -> None:
    """验收 6：任意合法 .whl zip 包均可原子发布，重复安装成功且内容不变。"""
    inputs = runtime_inputs(tmp_path, migrated=False)
    package = tmp_path / "custom_relay-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("custom_relay/__init__.py", "# test\n")
    expected = package.read_bytes()
    stderr = io.StringIO()
    console = Console(io.StringIO(), stderr, lambda _: "")
    for _ in range(2):
        assert (
            run_cli(
                ["install-viz-relay-wheel", str(package)],
                inputs=inputs,
                console=console,
                web=lambda _: 0,
                signals=lambda _: nullcontext(),
            )
            == 0
        )
    assert (inputs.home / "state/viz_relay/wheels" / package.name).read_bytes() == expected
