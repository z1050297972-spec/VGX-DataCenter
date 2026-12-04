// 验证页面消费监控接口并展示镜像、VPN、网速折线与资源，不访问真实网络。
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AccountClientProvider } from "../accounts/runtime";
import { createHealthClient, type FetchImplementation } from "../api/client";
import { MonitoringPage } from "./Pages";
import { formatDateTime } from "../time";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("展示镜像、VPN、网速折线和资源占用", async () => {
  let checkedAt = "2026-11-01T00:00:00Z";
  const transport = vi.fn<FetchImplementation>((request) => {
    if (request.method === "POST") {
      setTimeout(() => (checkedAt = "2026-11-01T00:05:00Z"), 50);
      return Promise.resolve(Response.json({ accepted: true }, { status: 202 }));
    }
    if (request.url.endsWith("/mirror"))
      return Promise.resolve(Response.json({ status: "ineffective", checked_at: checkedAt }));
    if (request.url.endsWith("/vpn"))
      return Promise.resolve(
        Response.json({
          interfaces: "on",
          processes: "off",
          proxy: "on",
          proxy_hosts: ["proxy:8080"],
        }),
      );
    return Promise.resolve(
      Response.json({
        cpu_percent: 80,
        download_speed_bytes_per_s: 4096,
        worker: {
          checked_at: "2026-11-01T00:00:00Z",
          system: { total_bytes: 100000, free_bytes: 40000 },
          storage: [{ name: "nas", total_bytes: 200000, free_bytes: 120000 }],
          gpu: [
            {
              index: 0,
              utilization_percent: 42,
              memory_used_bytes: 1000000,
              memory_total_bytes: 2000000,
            },
          ],
        },
        memory_total_bytes: 1024000,
        memory_available_bytes: 409600,
        swap_total_bytes: 204800,
        swap_free_bytes: 153600,
        history: [
          { timestamp: 1, network: { eth0: { receive_bytes_per_s: 1000, send_bytes_per_s: 500 } } },
          { timestamp: 3, network: { eth0: { receive_bytes_per_s: 2000, send_bytes_per_s: 750 } } },
        ],
      }),
    );
  });
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={cache}>
      <AccountClientProvider client={createHealthClient(transport)}>
        <MonitoringPage />
      </AccountClientProvider>
    </QueryClientProvider>,
  );
  expect(await screen.findByText("镜像不生效")).toBeTruthy();
  expect(screen.getByText("VPN/代理可能已开启")).toBeTruthy();
  expect(screen.getByText(/CPU：80/)).toBeTruthy();
  expect(screen.getByText("内存：614.40 KB / 1.02 MB")).toBeTruthy();
  expect(screen.getByText("交换区：51.20 KB / 204.80 KB")).toBeTruthy();
  expect(screen.getByText("4.10 KB/s")).toBeTruthy();
  expect(screen.getByText("2.00 KB/s")).toBeTruthy();
  expect(screen.getByText("750.00 B/s")).toBeTruthy();
  expect(screen.getByText("系统盘：可用 40.00 KB / 100.00 KB")).toBeTruthy();
  expect(screen.getByText("存储根 nas：可用 120.00 KB / 200.00 KB")).toBeTruthy();
  expect(screen.getByText("GPU 0：42%；显存 1.00 MB / 2.00 MB")).toBeTruthy();
  expect(
    screen.getByText(`磁盘及 GPU 检查时间：${formatDateTime("2026-11-01T00:00:00Z")}`),
  ).toBeTruthy();
  expect(screen.queryByText(/MiB/)).toBeNull();
  expect(screen.getByLabelText("网速折线").querySelectorAll("polyline").length).toBeGreaterThan(0);
  expect(screen.getByText(/proxy:8080/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "立即检查" }));
  // 契约：worker 写回新检查时间前显示等待，写回后改为显示结论，不会一直停在等待。
  expect(await screen.findByText("镜像检查已请求，等待 worker 执行")).toBeTruthy();
  expect(await screen.findByText(/检查完成（.*）：镜像不生效/, {}, { timeout: 5000 })).toBeTruthy();
  expect(screen.queryByText("镜像检查已请求，等待 worker 执行")).toBeNull();
  expect(
    transport.mock.calls.some(
      ([request]) =>
        request.method === "POST" && request.url.endsWith("/api/monitoring/mirror/check"),
    ),
  ).toBe(true);
  view.unmount();
  cache.clear();
});

it("驻留监控页时资源保持 2s 轮询，mirror 与 vpn 默认 15s 轮询且仅在手动检查等待期间切回 2s", async () => {
  // 验证契约（P1-6）：高频资源与低频网络状态分级轮询，避免后台每 2s 全扫 /proc。
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  let checkedAt = "2026-11-01T00:00:00Z";
  const counts = { mirror: 0, vpn: 0, resources: 0 };
  const transport = vi.fn<FetchImplementation>((request) => {
    if (request.method === "POST") {
      return Promise.resolve(Response.json({ accepted: true }, { status: 202 }));
    }
    if (request.url.endsWith("/mirror")) {
      counts.mirror += 1;
      return Promise.resolve(Response.json({ status: "effective", checked_at: checkedAt }));
    }
    if (request.url.endsWith("/vpn")) {
      counts.vpn += 1;
      return Promise.resolve(
        Response.json({
          interfaces: "off",
          processes: "off",
          proxy: "off",
          proxy_hosts: [],
        }),
      );
    }
    counts.resources += 1;
    return Promise.resolve(
      Response.json({
        cpu_percent: 20,
        download_speed_bytes_per_s: 0,
        worker: null,
        memory_total_bytes: 1024000,
        memory_available_bytes: 512000,
        swap_total_bytes: 204800,
        swap_free_bytes: 204800,
        history: [],
      }),
    );
  });
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={cache}>
      <AccountClientProvider client={createHealthClient(transport)}>
        <MonitoringPage />
      </AccountClientProvider>
    </QueryClientProvider>,
  );
  try {
    expect(await screen.findByText("镜像生效")).toBeTruthy();
    expect(counts).toEqual({ mirror: 1, vpn: 1, resources: 1 });

    // 空闲推进 6s：resources 轮询 3 次，mirror 与 vpn 不应触发额外轮询。
    await act(async () => {
      await vi.advanceTimersByTimeAsync(6_000);
    });
    expect(counts.resources).toBe(4);
    expect(counts.mirror).toBe(1);
    expect(counts.vpn).toBe(1);

    // 再推进 9s（合计 15s）：mirror 与 vpn 触发一次低频轮询。
    await act(async () => {
      await vi.advanceTimersByTimeAsync(9_000);
    });
    await waitFor(() => {
      expect(counts.mirror).toBe(2);
      expect(counts.vpn).toBe(2);
    });

    // 点击“立即检查”后临时切回 2s 快速轮询，直到 checked_at 推进后自动恢复 15s。
    fireEvent.click(screen.getByRole("button", { name: "立即检查" }));
    expect(await screen.findByText("镜像检查已请求，等待 worker 执行")).toBeTruthy();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    await waitFor(() => {
      expect(counts.mirror).toBe(3);
    });
    checkedAt = "2026-11-01T00:10:00Z";
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(await screen.findByText(/检查完成（.*）：镜像生效/)).toBeTruthy();
    const settledMirror = counts.mirror;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(6_000);
    });
    expect(counts.mirror).toBe(settledMirror);
  } finally {
    view.unmount();
    cache.clear();
  }
});
