import "./monitoring.css";
// 网络与资源页只读取监控快照；镜像探测与存储根检查由 worker 负责。
import { useMutation, useQuery } from "@tanstack/react-query";
import { Alert, Breadcrumb, Button, Card, Typography } from "antd";
import { useEffect, useRef, useState, type ReactElement } from "react";
import { useAccountClient } from "../accounts/runtime";
import { boundedRequest } from "../api/_request";
import type { HealthClient } from "../api/client";
import type { components } from "../api/schema";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { exactBytes, formatBytes } from "../datasets/formatBytes";
import { formatDateTime } from "../time";

// 高频资源（磁盘/GPU/网速/CPU，配合后端 P0-1 按需唤醒）保持 2 秒刷新；
// 镜像与 VPN（后端会扫描进程表）默认降频至 15 秒，仅手动点击“立即检查”等待结果期间临时切回 2 秒。
const RESOURCE_REFRESH_INTERVAL_MS = 2_000;
const NETWORK_STATUS_IDLE_INTERVAL_MS = 15_000;
const MIRROR_CHECK_POLL_INTERVAL_MS = 2_000;
/** 手动触发镜像检查后的快速轮询上限（30 秒）；worker 离线超时后退回 15 秒低频轮询，避免永久 2 秒刷接口。 */
const MIRROR_CHECK_POLL_TIMEOUT_MS = 30_000;
const REQUEST_TIMEOUT_MS = 10_000;
type Mirror = components["schemas"]["MirrorResponse"];
type Vpn = components["schemas"]["VpnResponse"];
type Resources = components["schemas"]["ResourceResponse"];

interface NetworkStatusSnapshot {
  mirror: Mirror;
  vpn: Vpn;
}

interface MirrorCheckAttempt {
  baseline: string | null;
  accepted: boolean;
  startedAtMs: number;
}

async function getNetworkStatus(
  client: HealthClient,
  signal: AbortSignal,
): Promise<NetworkStatusSnapshot> {
  return boundedRequest(signal, REQUEST_TIMEOUT_MS, async (requestSignal) => {
    const [mirror, vpn] = await Promise.all([
      client.GET("/api/monitoring/mirror", { signal: requestSignal }),
      client.GET("/api/monitoring/vpn", { signal: requestSignal }),
    ]);
    if (!mirror.data || !vpn.data) throw new Error("监控数据不可用");
    return { mirror: mirror.data, vpn: vpn.data };
  });
}

async function getResources(client: HealthClient, signal: AbortSignal): Promise<Resources> {
  return boundedRequest(signal, REQUEST_TIMEOUT_MS, async (requestSignal) => {
    const resources = await client.GET("/api/monitoring/resources", { signal: requestSignal });
    if (!resources.data) throw new Error("监控数据不可用");
    return resources.data;
  });
}

function isMirrorCheckDone(
  attempt: MirrorCheckAttempt | null,
  checkedAt: string | null | undefined,
): boolean {
  return (
    attempt !== null &&
    attempt.accepted &&
    checkedAt !== null &&
    checkedAt !== undefined &&
    checkedAt !== attempt.baseline
  );
}

function vpnConclusion(vpn: Vpn): string {
  const signals = [vpn.interfaces, vpn.processes, vpn.proxy];
  if (signals.includes("on")) return "VPN/代理可能已开启";
  if (signals.includes("unknown")) return "VPN/代理状态未知";
  return "未发现 VPN/代理迹象";
}

function mirrorLabel(status: Mirror["status"]): string {
  if (status === "effective") return "镜像生效";
  if (status === "ineffective") return "镜像不生效";
  return "镜像状态未知";
}

// 手动请求镜像检查；以点击时的 checked_at 为基准，worker 写回新时间后显示结论并恢复低频轮询。
function MirrorCheckButton({
  mirror,
  attempt,
  isSubmitting,
  error,
  onTrigger,
}: {
  mirror: Mirror;
  attempt: MirrorCheckAttempt | null;
  isSubmitting: boolean;
  error: Error | null;
  onTrigger: () => void;
}): ReactElement {
  const done = isMirrorCheckDone(attempt, mirror.checked_at);
  const waitingWorker = attempt !== null && attempt.accepted && !done;
  return (
    <div className="monitoring-check-box">
      <Button aria-label="立即检查" loading={isSubmitting || waitingWorker} onClick={onTrigger}>
        立即检查
      </Button>
      {waitingWorker && <p>镜像检查已请求，等待 worker 执行</p>}
      {done && mirror.checked_at !== null && (
        <p>
          检查完成（{formatDateTime(mirror.checked_at)}）：{mirrorLabel(mirror.status)}
        </p>
      )}
      {error && <DiagnosticCard failure={toFailureView(error)} />}
    </div>
  );
}

function formatDiskUnit(bytes: number): string {
  const raw = formatBytes(bytes);
  // >= 1 TB 时 formatBytes 返回 "1121.23 GB / 1.12 TB"，改为括号形式避免与外层“可用 / 总量”拼成双斜杠。
  const parts = raw.split(" / ");
  if (parts.length === 2) {
    return `${parts[1] ?? ""}（${parts[0] ?? ""}）`;
  }
  return raw;
}

function diskDescription(space: components["schemas"]["DiskSpace"]): string {
  if (space.total_bytes === null || space.free_bytes === null) return "未知";
  return `可用 ${formatDiskUnit(space.free_bytes)} / ${formatDiskUnit(space.total_bytes)}`;
}

function WorkerResources({ worker }: { worker: Resources["worker"] }): ReactElement {
  if (!worker) {
    return (
      <div className="monitoring-panel-box">
        <p>磁盘与 GPU：等待 worker 采集</p>
      </div>
    );
  }
  return (
    <div className="monitoring-panel-box">
      <p>系统盘：{diskDescription(worker.system)}</p>
      {worker.storage.map((disk) => (
        <p key={disk.name}>
          存储根 {disk.name}：{diskDescription(disk)}
        </p>
      ))}
      {worker.gpu === null ? (
        <p>GPU：未知或不可用</p>
      ) : worker.gpu.length === 0 ? (
        <p>GPU：无</p>
      ) : (
        worker.gpu.map((gpu) => (
          <p key={gpu.index}>
            GPU {gpu.index}：{gpu.utilization_percent}%；显存 {formatBytes(gpu.memory_used_bytes)} /{" "}
            {formatBytes(gpu.memory_total_bytes)}
          </p>
        ))
      )}
      <p>磁盘及 GPU 检查时间：{formatDateTime(worker.checked_at)}</p>
    </div>
  );
}

function formatSpeed(bytesPerSec: number | null | undefined): string {
  const text = formatBytes(bytesPerSec);
  return text === "未知" ? text : `${text}/s`;
}

function exactSpeed(bytesPerSec: number | null | undefined): string | undefined {
  const exact = exactBytes(bytesPerSec);
  return exact ? `${exact}/s` : undefined;
}

const VIRTUAL_NIC_PATTERN = /^(?:veth|br-|docker|virbr|cni|flannel|cali)/i;

function NetworkChart({ history }: { history: Resources["history"] }): ReactElement {
  const [showVirtualNics, setShowVirtualNics] = useState(false);
  const points = history.map((point) => ({
    receive: Object.values(point.network).reduce((sum, rate) => sum + rate.receive_bytes_per_s, 0),
    send: Object.values(point.network).reduce((sum, rate) => sum + rate.send_bytes_per_s, 0),
  }));
  const max = Math.max(1, ...points.flatMap((point) => [point.receive, point.send]));
  const width = 600;
  const height = 120;
  const coordinates = (key: "receive" | "send") =>
    points
      .map(
        (point, index) =>
          `${String((index * width) / Math.max(1, points.length - 1))},${String(height - (point[key] * height) / max)}`,
      )
      .join(" ");
  const last = history.at(-1);
  const allEntries = last ? Object.entries(last.network) : [];
  const primaryEntries = allEntries.filter(([name]) => !VIRTUAL_NIC_PATTERN.test(name));
  const virtualEntries = allEntries.filter(([name]) => VIRTUAL_NIC_PATTERN.test(name));
  // 存在物理网卡时默认折叠容器/网桥虚拟网卡，避免长列表挤出视口；仅虚拟网卡时不折叠。
  const visibleEntries =
    primaryEntries.length > 0 && !showVirtualNics ? primaryEntries : allEntries;
  return (
    <div className="monitoring-card-body">
      <div className="monitoring-panel-box">
        {last ? (
          <>
            {visibleEntries.map(([name, rate]) => (
              <p className="monitoring-rate" key={name}>
                <span>{name}：</span>
                <span>
                  接收{" "}
                  <span title={exactSpeed(rate.receive_bytes_per_s)}>
                    {formatSpeed(rate.receive_bytes_per_s)}
                  </span>
                  ；发送{" "}
                  <span title={exactSpeed(rate.send_bytes_per_s)}>
                    {formatSpeed(rate.send_bytes_per_s)}
                  </span>
                </span>
              </p>
            ))}
            {primaryEntries.length > 0 && virtualEntries.length > 0 && (
              <div>
                <Button
                  type="link"
                  size="small"
                  onClick={() => {
                    setShowVirtualNics((prev) => !prev);
                  }}
                >
                  {showVirtualNics
                    ? `收起 ${String(virtualEntries.length)} 个虚拟/容器网卡`
                    : `展开 ${String(virtualEntries.length)} 个虚拟/容器网卡`}
                </Button>
              </div>
            )}
          </>
        ) : (
          <p>等待下一次采样</p>
        )}
      </div>
      <div className="monitoring-chart-box">
        <p className="monitoring-chart-legend">曲线：蓝色为接收，橙色为发送</p>
        <svg role="img" aria-label="网速折线" viewBox="0 0 600 120" width="100%" height={120}>
          <polyline points={coordinates("receive")} fill="none" stroke="#1677ff" strokeWidth="2" />
          <polyline points={coordinates("send")} fill="none" stroke="#d46b08" strokeWidth="2" />
        </svg>
      </div>
    </div>
  );
}

/**
 * 展示最近镜像、VPN 和内核资源快照。
 * @returns 网络和资源状态页面。
 * @throws Error 缺少账号客户端提供器。
 * @sideEffects 可取消地读取监控接口，手动检查请求 worker 周期线程，不在 Web 直接探测镜像或访问存储根。
 * @timeSemantics 资源每 2 秒刷新；镜像与 VPN 默认每 15 秒刷新，手动检查等待新 checked_at 期间临时按 2 秒轮询，失败不重试，离页取消请求。
 */
export function MonitoringPage(): ReactElement {
  const client = useAccountClient();
  const activeCheck = useRef<AbortController | null>(null);
  const [checkAttempt, setCheckAttempt] = useState<MirrorCheckAttempt | null>(null);
  useEffect(() => () => activeCheck.current?.abort(), []);
  const checkMutation = useMutation({
    mutationFn: async () => {
      const controller = new AbortController();
      activeCheck.current = controller;
      try {
        return await boundedRequest(controller.signal, REQUEST_TIMEOUT_MS, async (signal) => {
          const result = await client.POST("/api/monitoring/mirror/check", { signal });
          if (!result.data) throw new Error("提交失败");
          return result.data;
        });
      } finally {
        activeCheck.current = null;
      }
    },
    onSuccess: () => {
      setCheckAttempt((previous) => (previous ? { ...previous, accepted: true } : null));
    },
    onError: () => {
      setCheckAttempt(null);
    },
    retry: false,
  });
  const resourcesQuery = useQuery({
    queryKey: ["network-resources", "resources"],
    queryFn: ({ signal }) => getResources(client, signal),
    retry: false,
    refetchInterval: RESOURCE_REFRESH_INTERVAL_MS,
  });
  const networkQuery = useQuery({
    queryKey: ["network-resources", "network"],
    queryFn: ({ signal }) => getNetworkStatus(client, signal),
    retry: false,
    refetchInterval: (query) => {
      if (!checkAttempt) return NETWORK_STATUS_IDLE_INTERVAL_MS;
      if (isMirrorCheckDone(checkAttempt, query.state.data?.mirror.checked_at)) {
        return NETWORK_STATUS_IDLE_INTERVAL_MS;
      }
      if (performance.now() - checkAttempt.startedAtMs >= MIRROR_CHECK_POLL_TIMEOUT_MS) {
        return NETWORK_STATUS_IDLE_INTERVAL_MS;
      }
      return MIRROR_CHECK_POLL_INTERVAL_MS;
    },
  });
  if (resourcesQuery.isPending || networkQuery.isPending) {
    return <p>正在读取网络与资源状态…</p>;
  }
  if (resourcesQuery.isError)
    return <DiagnosticCard failure={toFailureView(resourcesQuery.error)} />;
  if (networkQuery.isError) return <DiagnosticCard failure={toFailureView(networkQuery.error)} />;
  const { mirror, vpn } = networkQuery.data;
  const resources = resourcesQuery.data;
  const mirrorText = mirrorLabel(mirror.status);
  const usedMemory = resources.memory_total_bytes - resources.memory_available_bytes;
  return (
    <section className="monitoring-page">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "系统" }, { title: "网络与资源" }]} />
        <Typography.Title level={2} className="app-page-title">
          网络与资源
        </Typography.Title>
        <Typography.Text type="secondary">
          实时观测镜像连通性、代理状态、网卡吞吐与宿主机磁盘、GPU、CPU 和内存占用。
        </Typography.Text>
      </header>
      <div className="monitoring-grid">
        <Card title="镜像状态" className="monitoring-card">
          <div className="monitoring-card-body">
            <div className="monitoring-panel-box">
              <p>{mirrorText}</p>
              <p>检查时间：{mirror.checked_at ? formatDateTime(mirror.checked_at) : "尚未检查"}</p>
            </div>
            <MirrorCheckButton
              mirror={mirror}
              attempt={checkAttempt}
              isSubmitting={checkMutation.isPending}
              error={checkMutation.error}
              onTrigger={() => {
                setCheckAttempt({
                  baseline: mirror.checked_at,
                  accepted: false,
                  startedAtMs: performance.now(),
                });
                checkMutation.mutate();
              }}
            />
          </div>
        </Card>

        <Card title="VPN 与代理" className="monitoring-card">
          <div className="monitoring-card-body">
            <Alert
              title={vpnConclusion(vpn)}
              type={
                vpn.interfaces === "on" || vpn.processes === "on" || vpn.proxy === "on"
                  ? "warning"
                  : "info"
              }
            />
            <div className="monitoring-panel-box">
              <p>
                隧道网卡：{vpn.interfaces}；代理进程：{vpn.processes}；代理变量：{vpn.proxy}
              </p>
              <p>代理地址：{Array.from(new Set(vpn.proxy_hosts)).join("、") || "无"}</p>
            </div>
          </div>
        </Card>

        <Card title="网速" className="monitoring-card">
          <div className="monitoring-card-body">
            <div className="monitoring-panel-box">
              <p>
                下载作业速度：
                <span title={exactSpeed(resources.download_speed_bytes_per_s)}>
                  {formatSpeed(resources.download_speed_bytes_per_s)}
                </span>
              </p>
            </div>
            <NetworkChart history={resources.history} />
          </div>
        </Card>

        <Card title="资源占用" className="monitoring-card">
          <div className="monitoring-card-body">
            <WorkerResources worker={resources.worker} />
            <div className="monitoring-panel-box">
              <p>
                CPU：
                {resources.cpu_percent === null
                  ? "等待采样"
                  : `${resources.cpu_percent.toFixed(1)}%`}
              </p>
              <p>
                内存：{formatBytes(usedMemory)} / {formatBytes(resources.memory_total_bytes)}
              </p>
              <p>
                交换区：{formatBytes(resources.swap_total_bytes - resources.swap_free_bytes)} /{" "}
                {formatBytes(resources.swap_total_bytes)}
              </p>
            </div>
          </div>
        </Card>
      </div>
    </section>
  );
}
