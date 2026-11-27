// 极简工具库页面与作业实时流式日志面板契约测试（ADR 0013）。
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { account } from "../accounts/testSupport";
import type { FetchImplementation } from "../api/client";
import type { Job } from "../api/jobs";
import { createAppRouter } from "../router";
import { onlineWorker } from "../jobs/testSupport";

const SAMPLE_TOOL = {
  tool_id: "mcap2lerobot",
  name: "mcap2lerobot",
  version: "0.1.0",
  description: "把 MCAP 转为 LeRobot",
  status: "ready" as const,
  error: null,
  manifest_path: "/mnt/datasets/工具/_manifests/mcap2lerobot.toml",
  executable_path: "/mnt/datasets/工具/mcap2lerobot/target/release/mcap2lerobot",
  requires_gpu: true,
  allow_network: false,
  timeout_s: 86400,
  formats: ["mcap"],
  robot_models: ["R1 Lite"],
  output_format: "lerobot",
  output_layout: "single" as const,
  has_preflight: true,
  params: [
    {
      key: "format",
      label: "输出格式版本",
      kind: "select" as const,
      default: "v3.0",
      options: ["v3.0", "v2.1"],
      flag: null,
      required: true,
      help: null,
    },
  ],
};

const TOOL_JOB: Job = {
  job_id: "88",
  type_name: "tool_run_gpu",
  display_name: "运行工具（GPU）",
  parameters: { tool_id: "mcap2lerobot" },
  submitted_by: { account_id: account.account_id, name: account.display_name, deleted: false },
  submitted_at: "2026-11-26T00:00:00Z",
  resubmitted_from: null,
  state: "completed",
  started_at: "2026-11-26T00:00:01Z",
  ended_at: "2026-11-26T00:00:10Z",
  progress: null,
  progress_at: null,
  elapsed_s: 9,
  artifacts: [],
  log_path: "logs/运行工具（GPU）/2026-11-26_000001_000.log",
  summary: {
    state: "completed",
    outcome: "succeeded",
    progress: null,
    total_items: 1,
    failed_items: 0,
    warning_count: 0,
    aborted: false,
    artifacts: [],
    tool_exit_code: 0,
    elapsed_s: 9,
  },
  diagnostics: [],
  recovery_mode: "interrupt",
  recovery_count: 0,
  gpu_index: 0,
  wait_reason: null,
  holds_navigation_lock: false,
  platform_version: "0.1.0 (test)",
};

beforeEach(() => {
  const computed = window.getComputedStyle.bind(window);
  vi.spyOn(window, "getComputedStyle").mockImplementation((element) => computed(element));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe = vi.fn();
      unobserve = vi.fn();
      disconnect = vi.fn();
    },
  );
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const STATIC_JSON_RESPONSES: Record<string, unknown> = {
  "/api/auth/me": account,
  "/api/worker/status": onlineWorker,
  "/api/version": { version: "0.1.0" },
  "/api/navigation/recovery": { blocked: false, job_id: null, failed_at: null, summary: null },
  "/api/tools": { tools_dir: "/mnt/datasets/工具", items: [SAMPLE_TOOL] },
  "/api/datasets": {
    items: [{ dataset_id: "dataset-1", name: "r1_sample", entries: [] }],
    total: 1,
    indexed_at: null,
  },
  "/api/storage-roots": {
    items: [
      {
        name: "nas_platform",
        path: "/mnt/nas_platform",
        writable: true,
        online: true,
        reason: null,
        checked_at: "2026-11-26T00:00:00Z",
      },
    ],
  },
  "/api/jobs/88": TOOL_JOB,
  "/api/jobs/88/log-chunk": {
    chunk: {
      status: "available",
      offset: 0,
      next_offset: 64,
      total_bytes: 64,
      lines: [
        "2026-11-26T00:00:02Z stdout mcap2lerobot│streaming output ok",
        "2026-11-26T00:00:03Z stderr mcap2lerobot│progress 100%",
      ],
      has_more: false,
    },
  },
  "/api/tools/runs/88": {
    job_id: "88",
    state: {
      job_id: 88,
      run_dir_id: "88",
      tool: {
        tool_id: "mcap2lerobot",
        name: "mcap2lerobot",
        version: "0.1.0",
        executable: "/mnt/datasets/工具/mcap2lerobot/target/release/mcap2lerobot",
        git_commit: "abcdef123456",
        executable_sha256: "0123456789abcdef",
      },
      argv: ["/mnt/datasets/工具/mcap2lerobot/target/release/mcap2lerobot", "convert"],
      command_line: "/mnt/datasets/工具/mcap2lerobot/target/release/mcap2lerobot convert",
      input_dataset_id: "dataset-1",
      input_source_id: null,
      input_path: "/mnt/dataset1/r1_sample",
      output_root: "nas_platform",
      target_dir: "转换",
      output_format: "lerobot",
      output_layout: "single",
      staging_dir: "/mnt/nas_platform/暂存/工具/88",
      scratch_dir: "/tmp/scratch/88",
      staging_cleaned: false,
      items: [
        {
          relative_name: ".",
          suggested_name: "r1_sample_out",
          status: "pending",
          dataset_id: null,
          entry_path: null,
          target_path: null,
          error: null,
        },
      ],
      updated_at: "2026-11-26T00:00:10Z",
    },
  },
};

function createMockFetch(onSubmit: (body: Record<string, unknown>) => void): FetchImplementation {
  return async (request) => {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/tools/mcap2lerobot/run" && request.method === "POST") {
      onSubmit((await request.json()) as Record<string, unknown>);
      return Response.json(TOOL_JOB, { status: 201 });
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, pathname)) {
      return Response.json(STATIC_JSON_RESPONSES[pathname]);
    }
    return Response.json({ detail: "Not Found" }, { status: 404 });
  };
}

it("验证契约：/tools 动态加载清单表单，提交运行后跳转到 /jobs/$jobId 流式日志页", async () => {
  let submittedBody: Record<string, unknown> | null = null;
  const fetchImpl = createMockFetch((body) => {
    submittedBody = body;
  });
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({ initialEntries: ["/tools?datasetId=dataset-1"] }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  expect(await screen.findByRole("heading", { name: "工具库" })).toBeTruthy();
  const runButton = await screen.findByRole("button", { name: "运行工具" });
  // 等待可写存储根异步加载并自动填入表单后再提交。
  expect(await screen.findByText(/nas_platform/)).toBeTruthy();
  fireEvent.click(runButton);
  await waitFor(() => {
    expect(submittedBody).not.toBeNull();
  });
  expect(submittedBody).toMatchObject({
    dataset_id: "dataset-1",
    output_root: "nas_platform",
    target_dir: "转换",
    params: { format: "v3.0" },
  });
  expect(await screen.findByText(/streaming output ok/)).toBeTruthy();
  expect(await screen.findByText(/progress 100%/)).toBeTruthy();
  expect(await screen.findByRole("button", { name: "原地续跑" })).toBeTruthy();
  expect(await screen.findByRole("button", { name: "入库全部未入库项" })).toBeTruthy();
  expect(await screen.findByRole("button", { name: "清理暂存" })).toBeTruthy();
});
