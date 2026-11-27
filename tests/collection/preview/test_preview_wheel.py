"""M5-09/ADR 0012 离线 wheel 命令验收；使用小文件，不读取真实离线包。"""

import hashlib
import io
import logging
from contextlib import nullcontext
from pathlib import Path

import pytest

from rdp.infra import viz_relay
from rdp.ops.cli import Console, run_cli
from tests.ops.ops_support import runtime_inputs


def test_wheel_command_rejects_invalid_filename_without_writing(tmp_path: Path) -> None:
    """验收：文件名不符时运维命令失败，状态目录没有新增产物。"""
    inputs = runtime_inputs(tmp_path, migrated=False)
    package = tmp_path / "wrong-name.whl"
    package.write_bytes(b"some wheel bytes")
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
    assert "filename" in stderr.getvalue()


def test_wheel_command_installs_and_records_sha256_without_blocking(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """ADR 0012：任意内容的合法文件名 wheel 均可原子发布并记录实际 sha256，变更内容可覆盖更新。"""
    inputs = runtime_inputs(tmp_path, migrated=False)
    package = tmp_path / viz_relay.WHEEL_FILENAME
    package.write_bytes(b"test-wheel-v1")
    first_digest = hashlib.sha256(b"test-wheel-v1").hexdigest()
    stderr = io.StringIO()
    console = Console(io.StringIO(), stderr, lambda _: "")
    with caplog.at_level(logging.INFO, logger="rdp.ops.viz_relay"):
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
    target = inputs.home / "state/viz_relay/wheels" / package.name
    assert target.read_bytes() == b"test-wheel-v1"
    assert any(
        getattr(record, "fields", {}).get("sha256") == first_digest for record in caplog.records
    )
    package.write_bytes(b"test-wheel-v2")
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
    assert target.read_bytes() == b"test-wheel-v2"
