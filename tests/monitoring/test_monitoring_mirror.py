"""镜像状态经下载探测后保存，测试传输不联网。"""

import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import create_engine, text

from rdp.jobs.types import JobClock
from rdp.monitoring.mirror import HttpResponse, UrllibTransport, check_mirror, latest_mirror
from rdp.monitoring.periodic import MONITOR_POLL_INTERVAL_S, MirrorMonitor
from rdp.monitoring.resources import DiskSpace, GpuUsage, collect_resources, latest_resources
from tests.jobs.jobs_api_support import job_api_case


class _Transport:
    """按测试指定的 HTTP 响应或超时返回。"""

    def __init__(self, status: int | None) -> None:
        self.status = status

    def request(
        self, method: str, url: str, *, headers: Mapping[str, str], timeout_s: float
    ) -> HttpResponse:
        if self.status is None:
            raise TimeoutError
        return HttpResponse(self.status, {"Location": "https://huggingface.co/"}, b"")


@pytest.mark.parametrize(
    "http_status, expected", [(308, "ineffective"), (200, "effective"), (None, "unknown")]
)
def test_mirror_result_saved(http_status: int | None, expected: str) -> None:
    """308、200 和超时分别保存不生效、生效和未知及检查时间。"""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE monitoring_mirror (id INTEGER PRIMARY KEY, status TEXT NOT NULL, checked_at TEXT NOT NULL)"
        )
    now = datetime(2026, 11, 1, tzinfo=UTC)
    check_mirror(engine, _Transport(http_status), now=now, sleep=lambda _: None)
    result = latest_mirror(engine)
    assert result is not None
    assert result.status == expected
    assert result.checked_at == now


def test_worker_periodic_and_manual_checks_without_jobs(tmp_path: Path) -> None:
    """Worker 仅响应手动检查请求，不再后台定时轮询镜像，且不写作业表。"""
    with job_api_case(tmp_path) as case:
        case.login()
        seconds = [0.0]
        transport = _Transport(200)
        monitor = MirrorMonitor(
            case.engine,
            transport,
            JobClock(lambda: case.clock.value, lambda: seconds[0]),
            collect=lambda _checkpoint: None,
        )
        stop = Event()
        assert monitor.tick(stop) is False
        seconds[0] = 59.0
        assert monitor.tick(stop) is False
        assert case.client.post("/api/monitoring/mirror/check").status_code == 202
        assert monitor.tick(stop) is True
        assert monitor.tick(stop) is False
        seconds[0] = 119.0
        assert monitor.tick(stop) is False
        with case.engine.connect() as connection:
            assert connection.execute(text("SELECT count(*) FROM jobs")).scalar_one() == 0
            row = connection.execute(
                text("SELECT requested_seq, completed_seq FROM monitoring_mirror")
            ).one()
            assert row == (1, 1)


class _ForbiddenTransport:
    """断言按需资源采集绝不触发外网镜像探测。"""

    def request(
        self, method: str, url: str, *, headers: Mapping[str, str], timeout_s: float
    ) -> HttpResponse:
        raise AssertionError(f"资源按需采集不得访问外网镜像：{method} {url}")


def test_monitor_collects_resources_on_request_stamp_without_mirror_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：检测请求戳变化或首次缺快照时仅采集磁盘与 GPU，不调 check_mirror 且同戳不重采。"""
    assert MONITOR_POLL_INTERVAL_S == 2.0
    proc = tmp_path / "proc"
    (proc / "net").mkdir(parents=True)
    (proc / "net" / "dev").write_text("eth0: 1000 0 0 0 0 0 0 0 2000 0 0 0 0 0 0 0\n")
    (proc / "stat").write_text("cpu  100 0 50 850 0 0 0 0\n")
    (proc / "meminfo").write_text(
        "MemTotal: 1000 kB\nMemAvailable: 400 kB\nSwapTotal: 200 kB\nSwapFree: 150 kB\n"
    )

    def fake_usage(_path: Path) -> DiskSpace:
        return DiskSpace(total_bytes=100_000, free_bytes=40_000)

    monkeypatch.setattr("rdp.api.monitoring.PROC_ROOT", proc)
    monkeypatch.setattr("rdp.monitoring.resources._usage", fake_usage)
    monkeypatch.setattr(
        "rdp.monitoring.resources._gpu_usage",
        lambda: [
            GpuUsage(
                index=0,
                utilization_percent=25.0,
                memory_used_bytes=1024 * 1024,
                memory_total_bytes=8192 * 1024,
            )
        ],
    )
    with job_api_case(tmp_path / "state") as case:
        case.login()
        case.clock.value = datetime(2020, 1, 1, tzinfo=UTC)
        request_file = case.app.state.job_paths.monitoring_resource_request
        stop = Event()

        def collect(checkpoint: Callable[[], None]) -> None:
            collect_resources(
                case.engine, None, now=lambda: case.clock.value, checkpoint=checkpoint
            )

        monitor = MirrorMonitor(
            case.engine,
            _ForbiddenTransport(),
            JobClock(lambda: case.clock.value, lambda: 0.0),
            collect=collect,
            resource_request_path=request_file,
        )

        # 尚未有用户访问监控页时，不主动打扰存储根或 GPU。
        assert monitor.tick(stop) is False
        assert latest_resources(case.engine) is None

        # 首次访问监控资源接口会自动写入唤醒戳文件，下一轮 tick 即刻完成采集。
        initial_response = case.client.get("/api/monitoring/resources")
        assert initial_response.status_code == 200
        assert initial_response.json()["worker"] is None
        assert monitor.tick(stop) is True
        first = latest_resources(case.engine)
        assert first is not None and first.checked_at == datetime(2020, 1, 1, tzinfo=UTC)
        assert monitor.tick(stop) is False

        case.clock.value += timedelta(minutes=1)
        request_file.write_bytes(b"")
        os.utime(request_file, ns=(10_000_000_000, 10_000_000_000))
        assert monitor.tick(stop) is True
        second = latest_resources(case.engine)
        assert second is not None and second.checked_at == datetime(2020, 1, 1, 0, 1, tzinfo=UTC)

        case.clock.value += timedelta(minutes=1)
        assert monitor.tick(stop) is False
        assert latest_resources(case.engine) == second

        case.clock.value += timedelta(minutes=1)
        os.utime(request_file, ns=(20_000_000_000, 20_000_000_000))
        assert monitor.tick(stop) is True
        third = latest_resources(case.engine)
        assert third is not None and third.checked_at == datetime(2020, 1, 1, 0, 3, tzinfo=UTC)
        assert monitor.tick(stop) is False
        assert latest_mirror(case.engine) is None

        response = case.client.get("/api/monitoring/resources")
        assert response.status_code == 200, response.text
        worker = response.json()["worker"]
        assert worker["system"] == {"total_bytes": 100_000, "free_bytes": 40_000}
        assert worker["gpu"][0]["utilization_percent"] == 25.0


def test_urllib_transport_attaches_explicit_user_agent_and_blocks_non_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证镜像探测发送显式 User-Agent（规避 Cloudflare 1010）并拒绝非镜像主机。"""
    from rdp.infra.diagnostics import ExternalError
    from rdp.monitoring import mirror as mirror_module

    captured_headers: list[dict[str, str]] = []

    def _fake_urllib(
        method: str,
        url: str,
        headers: Mapping[str, str],
        timeout_s: float,
        max_body_bytes: int,
    ) -> HttpResponse:
        del method, url, timeout_s, max_body_bytes
        captured_headers.append(dict(headers))
        return HttpResponse(200, {}, b"ok")

    monkeypatch.setattr(mirror_module, "_urllib_request", _fake_urllib)
    transport = UrllibTransport()
    res = transport.request("HEAD", "https://hf-mirror.com/", headers={}, timeout_s=5.0)
    assert res.status == 200
    assert captured_headers == [{"User-Agent": "rdp-mirror-probe/1.0"}]
    with pytest.raises(ExternalError):
        transport.request("GET", "https://huggingface.co/", headers={}, timeout_s=5.0)
