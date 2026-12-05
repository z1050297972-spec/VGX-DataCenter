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
  tool_dir: "/mnt/datasets/工具/mcap2lerobot",
  executable_path: "/mnt/datasets/工具/mcap2lerobot/target/release/mcap2lerobot",
  requires_gpu: true,
  requires_input: true,
  allow_network: false,
  timeout_s: 86400,
  formats: ["mcap"],
  robot_models: ["R1 Lite"],
  output_format: "lerobot",
  output_version: "{param.format}",
  output_layout: "single" as const,
  default_target_dir: "转换",
  default_ingest_mode: "new_dataset" as const,
  has_preflight: true,
  uses_output_dir: true,
  run_args: ["convert", "--format", "{param.format}", "-o", "{output_dir}", "{input_path}"],
  preflight_args: ["verify", "{input_path}"],
  preflight_append_flags: false,
  modes: [
    {
      id: "convert",
      label: "转换为 LeRobot",
      description: "转换 MCAP 并默认整包登记为 1 个新数据集",
      requires_gpu: true,
      requires_input: true,
      default_target_dir: "转换",
      timeout_s: 86400,
      output_format: "lerobot",
      output_version: "{param.format}",
      default_ingest_mode: "new_dataset" as const,
      has_preflight: true,
      uses_output_dir: true,
      run_args: ["convert", "--format", "{param.format}", "-o", "{output_dir}", "{input_path}"],
      preflight_args: ["verify", "{input_path}"],
      preflight_append_flags: false,
    },
    {
      id: "verify",
      label: "只读检查",
      description: "只读检查 topic 与编码",
      requires_gpu: false,
      requires_input: true,
      default_target_dir: "转换",
      timeout_s: 3600,
      output_format: "lerobot",
      output_version: null,
      default_ingest_mode: "none" as const,
      has_preflight: false,
      uses_output_dir: false,
      run_args: ["verify", "{input_path}"],
      preflight_args: null,
      preflight_append_flags: false,
    },
  ],
  params: [
    {
      key: "format",
      label: "输出格式版本",
      kind: "select" as const,
      default: "v3.0",
      options: ["v3.0", "v2.1"],
      flag: null,
      false_flag: null,
      group: null,
      modes: ["convert"],
      required: true,
      help: null,
    },
    {
      key: "skip_depth",
      label: "跳过深度图",
      kind: "bool" as const,
      default: true,
      options: [],
      flag: "--skip-depth",
      false_flag: "--with-depth",
      group: "高级",
      modes: ["convert"],
      required: false,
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
      mode_id: "convert",
      mode_label: "转换为 LeRobot",
      argv: ["/mnt/datasets/工具/mcap2lerobot/target/release/mcap2lerobot", "convert"],
      command_line: "/mnt/datasets/工具/mcap2lerobot/target/release/mcap2lerobot convert",
      input_dataset_id: "dataset-1",
      input_source_id: null,
      input_path: "/mnt/dataset1/r1_sample",
      output_root: "nas_platform",
      target_dir: "转换",
      output_format: "lerobot",
      output_version: "3.0",
      output_layout: "single",
      ingest_mode: "new_dataset",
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
          subdir_count: 2,
          preview_subdirs: ["task_a", "task_b"],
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
  // 等待可写存储根异步加载并自动填入表单后，实时命令行预览应包含 nas_platform 与默认参数。
  const previewBox = await screen.findByLabelText("命令行预览");
  await waitFor(() => {
    expect(previewBox.textContent).toContain("nas_platform/暂存/工具/");
  });
  expect(previewBox.textContent).toContain("--format v3.0");
  expect(previewBox.textContent).toContain("--skip-depth");

  // 展开高级参数并关闭“跳过深度图”，命令行预览应实时切换为反向 flag --with-depth。
  fireEvent.click(await screen.findByText(/高级（1 项参数/));
  const skipDepthSwitch = await screen.findByRole("switch", { name: "跳过深度图" });
  fireEvent.click(skipDepthSwitch);
  await waitFor(() => {
    expect(previewBox.textContent).toContain("--with-depth");
  });

  fireEvent.click(runButton);
  await waitFor(() => {
    expect(submittedBody).not.toBeNull();
  });
  expect(submittedBody).toMatchObject({
    mode: "convert",
    dataset_id: "dataset-1",
    output_root: "nas_platform",
    target_dir: "转换",
    ingest_mode: "new_dataset",
    auto_ingest: true,
    params: { format: "v3.0", skip_depth: false },
  });
  expect(await screen.findByText(/streaming output ok/)).toBeTruthy();
  expect(await screen.findByText(/progress 100%/)).toBeTruthy();
  expect(await screen.findByText(/整包输出目录/)).toBeTruthy();
  expect(await screen.findByText(/含 2 个一级子目录：task_a、task_b/)).toBeTruthy();
  expect(await screen.findByRole("button", { name: "原地续跑" })).toBeTruthy();
  expect(await screen.findByRole("button", { name: "整包登记为新数据集" })).toBeTruthy();
  expect(await screen.findByRole("button", { name: "清理暂存" })).toBeTruthy();
});

it("验证契约：切换只读模式自动切为不登记并实时更新命令行预览", async () => {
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
  const previewBox = await screen.findByLabelText("命令行预览");
  await waitFor(() => {
    expect(previewBox.textContent).toContain("nas_platform/暂存/工具/");
  });
  // 切换到“只读检查”模式：自动切为不自动登记，隐藏新数据集名输入框，命令行切为 verify。
  const modeSelect = screen.getByLabelText("运行模式");
  fireEvent.mouseDown(modeSelect);
  fireEvent.click(await screen.findByText("只读检查"));
  await waitFor(() => {
    expect(previewBox.textContent).toContain("verify '<数据集:dataset-1>'");
  });
  expect(screen.queryByLabelText("新数据集名称（可选）")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "运行工具" }));
  await waitFor(() => {
    expect(submittedBody).not.toBeNull();
  });
  expect(submittedBody).toMatchObject({
    mode: "verify",
    ingest_mode: "none",
    auto_ingest: false,
    params: {},
  });
});

it("验证契约：输出存储根下拉仅开放可写且拥有 read_write 有效权限的根，过滤仅有 read 权限的可写根", async () => {
  const fetchImpl: FetchImplementation = (request) => {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/auth/me") {
      return Promise.resolve(Response.json({ ...account, role: "member" }));
    }
    if (pathname === "/api/storage-roots") {
      return Promise.resolve(
        Response.json({
          items: [
            {
              name: "writable_but_ro_member",
              path: "/mnt/ro_member",
              writable: true,
              effective_permission: "read",
              online: true,
              reason: null,
              checked_at: "2026-11-26T00:00:00Z",
            },
            {
              name: "writable_and_rw_member",
              path: "/mnt/rw_member",
              writable: true,
              effective_permission: "read_write",
              online: true,
              reason: null,
              checked_at: "2026-11-26T00:00:00Z",
            },
          ],
        }),
      );
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, pathname)) {
      return Promise.resolve(Response.json(STATIC_JSON_RESPONSES[pathname]));
    }
    return Promise.resolve(Response.json({ detail: "Not Found" }, { status: 404 }));
  };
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
  const previewBox = await screen.findByLabelText("命令行预览");
  await waitFor(() => {
    expect(previewBox.textContent).toContain("writable_and_rw_member/暂存/工具/");
  });
  expect(previewBox.textContent).not.toContain("writable_but_ro_member");
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "输出可写存储根" }));
  expect(
    await screen.findByRole("option", { name: "writable_and_rw_member（/mnt/rw_member）" }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("option", { name: "writable_but_ro_member（/mnt/ro_member）" }),
  ).toBeNull();
});

it("验证契约：无本地输入的联网工具（如 rdp-dl）隐藏源数据选择器并采用清单默认目标目录", async () => {
  const SOURCE_FREE_TOOL = {
    ...SAMPLE_TOOL,
    tool_id: "rdp-dl",
    name: "开源数据/模型下载 (rdp-dl)",
    executable_path: "/mnt/datasets/工具/rdp-dl/bin/rdp-dl",
    requires_gpu: false,
    requires_input: false,
    allow_network: true,
    default_target_dir: "开源下载",
    run_args: ["download", "{param.repo}", "-o", "{output_dir}"],
    modes: [
      {
        id: "download",
        label: "下载数据集或模型",
        description: "并发断点续传下载",
        requires_gpu: false,
        requires_input: false,
        default_target_dir: "开源下载",
        timeout_s: 604800,
        output_format: "lerobot",
        output_version: null,
        default_ingest_mode: "new_dataset" as const,
        has_preflight: true,
        uses_output_dir: true,
        run_args: ["download", "{param.repo}", "-o", "{output_dir}"],
        preflight_args: ["inspect", "{param.repo}"],
        preflight_append_flags: false,
      },
    ],
    params: [
      {
        key: "repo",
        label: "仓库标识或完整链接",
        kind: "string" as const,
        default: null,
        options: [],
        flag: null,
        false_flag: null,
        group: null,
        modes: ["download"],
        required: true,
        help: null,
      },
    ],
  };
  let submittedBody: Record<string, unknown> | null = null;
  const fetchImpl: FetchImplementation = async (request) => {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/tools") {
      return Response.json({ tools_dir: "/mnt/datasets/工具", items: [SOURCE_FREE_TOOL] });
    }
    if (pathname === "/api/tools/rdp-dl/run" && request.method === "POST") {
      submittedBody = (await request.json()) as Record<string, unknown>;
      return Response.json(TOOL_JOB, { status: 201 });
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, pathname)) {
      return Response.json(STATIC_JSON_RESPONSES[pathname]);
    }
    return Response.json({ detail: "Not Found" }, { status: 404 });
  };
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({ initialEntries: ["/tools?toolId=rdp-dl"] }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("支持联网")).toBeTruthy();
  expect(screen.getByText("无需本地输入")).toBeTruthy();
  expect(screen.queryByLabelText("源数据集")).toBeNull();
  const repoInput = await screen.findByLabelText("仓库标识或完整链接");
  fireEvent.change(repoInput, { target: { value: "lerobot/svla_so101_pickplace" } });
  const previewBox = await screen.findByLabelText("命令行预览");
  await waitFor(() => {
    expect(previewBox.textContent).toContain("download lerobot/svla_so101_pickplace");
  });
  fireEvent.click(screen.getByRole("button", { name: "运行工具" }));
  await waitFor(() => {
    expect(submittedBody).not.toBeNull();
  });
  expect(submittedBody).toMatchObject({
    mode: "download",
    dataset_id: null,
    input_path: null,
    output_root: "nas_platform",
    target_dir: "开源下载",
    params: { repo: "lerobot/svla_so101_pickplace" },
  });
});
