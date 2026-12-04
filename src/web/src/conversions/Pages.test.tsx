// 验证转换暂存列表按活跃占用动态切换轮询频率，以及入库作业终态自动刷新数据集缓存。
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { createAppRouter } from "../router";
import { account } from "../accounts/testSupport";
import { completedJob, job, onlineWorker } from "../jobs/testSupport";
import type { FetchImplementation } from "../api/client";

beforeEach(() => {
  const computed = window.getComputedStyle.bind(window);
  vi.spyOn(window, "getComputedStyle").mockImplementation((element) => computed(element));
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe = vi.fn();
      unobserve = vi.fn();
      disconnect = vi.fn();
    },
  );
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("转换暂存存在 in_use 项时每 2.5s 轮询，全部空闲后降为 10s 轮询", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  let inUse = true;
  let stagingCalls = 0;
  const fetchImpl: FetchImplementation = (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/auth/me") return Promise.resolve(Response.json(account));
    if (path === "/api/worker/status") return Promise.resolve(Response.json(onlineWorker));
    if (path === "/api/conversions/staging") {
      stagingCalls += 1;
      return Promise.resolve(
        Response.json({
          items: [
            {
              job_id: "60",
              input_dataset: "输入_mcap",
              tool: "mcap2lerobot",
              output_format: "v3.0",
              size_bytes: 1000,
              check: { result: "通过", warning_count: 0, layers: [] },
              status: "待确认",
              in_use: inUse,
              deleted: false,
            },
          ],
          next_before: null,
        }),
      );
    }
    return Promise.resolve(Response.json({}));
  };
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    history: createMemoryHistory({ initialEntries: ["/conversions"] }),
    fetchImpl,
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  try {
    expect(await screen.findByText("输入_mcap")).toBeTruthy();
    const initialCalls = stagingCalls;
    inUse = false;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    await waitFor(() => {
      expect(stagingCalls).toBe(initialCalls + 1);
    });
    const afterIdleCalls = stagingCalls;
    // 空闲后 2.5s 与 5s 不应再次轮询，满 10s 才触发下一次刷新。
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(stagingCalls).toBe(afterIdleCalls);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    await waitFor(() => {
      expect(stagingCalls).toBe(afterIdleCalls + 1);
    });
  } finally {
    view.unmount();
    queryClient.clear();
    router.history.destroy();
  }
});

it("conversion_ingest_apply 到达终态时自动失效 datasets 与 conversions 缓存", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  let terminal = false;
  const fetchImpl: FetchImplementation = (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/auth/me") return Promise.resolve(Response.json(account));
    if (path === "/api/worker/status") return Promise.resolve(Response.json(onlineWorker));
    if (path.endsWith("/log"))
      return Promise.resolve(
        Response.json({ tail: { status: "cleared", lines: [], truncated: false } }),
      );
    if (path === "/api/jobs/88") {
      return Promise.resolve(
        Response.json(
          terminal
            ? {
                ...completedJob,
                job_id: "88",
                type_name: "conversion_ingest_apply",
                display_name: "转换入库",
              }
            : {
                ...job,
                job_id: "88",
                type_name: "conversion_ingest_apply",
                display_name: "转换入库",
              },
        ),
      );
    }
    return Promise.resolve(Response.json({}));
  };
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
  const router = createAppRouter({
    queryClient,
    history: createMemoryHistory({ initialEntries: ["/jobs/88"] }),
    fetchImpl,
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  try {
    expect(await screen.findByRole("heading", { name: "转换入库 #88" })).toBeTruthy();
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ["datasets"] });
    terminal = true;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    expect(await screen.findByRole("link", { name: "前往数据集" })).toBeTruthy();
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["datasets"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["conversions"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["downloads"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["jobs", "list"] });
  } finally {
    view.unmount();
    queryClient.clear();
    router.history.destroy();
  }
});

it("转换暂存页头提供作业列表与数据集浏览快捷入口，并用语义化标签渲染检查结果与状态", async () => {
  // 验证契约：页头可直达 /jobs 与 /datasets，状态与检查结论保留原文字并附带语义 Tag 类名。
  const fetchImpl: FetchImplementation = (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/auth/me") return Promise.resolve(Response.json(account));
    if (path === "/api/worker/status") return Promise.resolve(Response.json(onlineWorker));
    if (path === "/api/conversions/staging") {
      return Promise.resolve(
        Response.json({
          items: [
            {
              job_id: "70",
              input_dataset: "样本A",
              tool: "mcap2lerobot",
              output_format: "v3.0",
              size_bytes: 512,
              check: { result: "有警告", warning_count: 1, layers: [] },
              status: "待确认",
              in_use: false,
              deleted: false,
            },
            {
              job_id: "71",
              input_dataset: "样本B",
              tool: "mcap2lerobot",
              output_format: "v3.0",
              size_bytes: 512,
              check: { result: "通过", warning_count: 0, layers: [] },
              status: "已入库",
              in_use: false,
              deleted: false,
            },
          ],
          next_before: null,
        }),
      );
    }
    return Promise.resolve(Response.json({}));
  };
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    history: createMemoryHistory({ initialEntries: ["/conversions"] }),
    fetchImpl,
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  try {
    expect(await screen.findByText("样本A")).toBeTruthy();
    expect(screen.getByRole("link", { name: "作业列表" }).getAttribute("href")).toBe("/jobs");
    expect(screen.getByRole("link", { name: "数据集浏览" }).getAttribute("href")).toBe("/datasets");
    expect(screen.getByText("有警告").closest(".ant-tag")).not.toBeNull();
    expect(screen.getByText("待确认").closest(".ant-tag")).not.toBeNull();
    expect(screen.getByText("已入库").closest(".ant-tag")).not.toBeNull();
  } finally {
    view.unmount();
    queryClient.clear();
    router.history.destroy();
  }
});
