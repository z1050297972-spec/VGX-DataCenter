// 极简工具库页面与作业实时流式日志面板契约测试（ADR 0013）。
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { account, problemResponse } from "../accounts/testSupport";
import type { FetchImplementation } from "../api/client";
import type { Job } from "../api/jobs";
import { createAppRouter } from "../router";
import { onlineWorker } from "../jobs/testSupport";
import { validateToolsSearch } from "./ToolsPage";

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
  target_datasets: ["R1_lite_table_withdrawing_mcap"],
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
  gpu_indices: [0],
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
  // 在 9 宫格卡片列表点击工具卡片，自动带入 URL 中的 datasetId 进入独立详情/运行视图。
  fireEvent.click(await screen.findByRole("button", { name: /mcap2lerobot/ }));
  const runButton = await screen.findByRole("button", { name: "运行工具" });
  // 等待可写存储盘异步加载并自动填入表单后，实时命令行预览应包含 nas_platform 与默认参数。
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
    history: createMemoryHistory({
      initialEntries: ["/tools?toolId=mcap2lerobot&datasetId=dataset-1"],
    }),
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

it("验证契约：输出存储盘下拉仅开放可写且拥有 read_write 有效权限的根，过滤仅有 read 权限的可写根", async () => {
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
    history: createMemoryHistory({
      initialEntries: ["/tools?toolId=mcap2lerobot&datasetId=dataset-1"],
    }),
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
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "输出可写存储盘" }));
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

it("验证契约：从 /models 跳转 /tools 预填 lerobot_lingbot_adapters、fix_scalar 模式与子集路径", async () => {
  const ADAPTER_TOOL = {
    ...SAMPLE_TOOL,
    tool_id: "lerobot_lingbot_adapters",
    name: "LeRobot / LingBot 适配器",
    executable_path: "/mnt/datasets/工具/lerobot_lingbot_adapters/run.sh",
    requires_gpu: false,
    requires_input: true,
    default_target_dir: "适配修复",
    default_ingest_mode: "new_dataset" as const,
    run_args: ["rw_rl", "--input", "{input_path}", "--output", "{output_dir}"],
    modes: [
      {
        id: "rw_rl",
        label: "重写 v3 tasks 索引 (rw_rl)",
        description: "重建 v3.0 meta/tasks.parquet 字符串索引",
        requires_gpu: false,
        requires_input: true,
        default_target_dir: "适配修复",
        timeout_s: 3600,
        output_format: "lerobot",
        output_version: "3.0",
        default_ingest_mode: "new_dataset" as const,
        has_preflight: false,
        uses_output_dir: true,
        run_args: ["rw_rl", "--input", "{input_path}", "--output", "{output_dir}"],
        preflight_args: null,
        preflight_append_flags: false,
      },
      {
        id: "fix_scalar",
        label: "修复标量列 list 封装 (fix_scalar)",
        description: "把 shape:[1] 标量列还原为非 list 列",
        requires_gpu: false,
        requires_input: true,
        default_target_dir: "标量修复",
        timeout_s: 3600,
        output_format: "lerobot",
        output_version: "2.1",
        default_ingest_mode: "none" as const,
        has_preflight: false,
        uses_output_dir: true,
        run_args: ["fix_scalar", "--input", "{input_path}", "--output", "{output_dir}"],
        preflight_args: null,
        preflight_append_flags: false,
      },
    ],
    params: [],
  };
  let submittedBody: Record<string, unknown> | null = null;
  const fetchImpl: FetchImplementation = async (request) => {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/tools") {
      return Response.json({
        tools_dir: "/mnt/datasets/工具",
        items: [SAMPLE_TOOL, ADAPTER_TOOL],
      });
    }
    if (pathname === "/api/tools/lerobot_lingbot_adapters/run" && request.method === "POST") {
      submittedBody = (await request.json()) as Record<string, unknown>;
      return Response.json(TOOL_JOB, { status: 201 });
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, pathname)) {
      return Response.json(STATIC_JSON_RESPONSES[pathname]);
    }
    return Response.json({ detail: "Not Found" }, { status: 404 });
  };
  const brokenPath = "/mnt/dataset1/lerobot/libero_10_broken";
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({
      initialEntries: [
        `/tools?toolId=lerobot_lingbot_adapters&mode=fix_scalar&inputPath=${encodeURIComponent(brokenPath)}`,
      ],
    }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );

  // 自动选中目标工具与 fix_scalar 模式，并切换到路径输入模式回填子集绝对路径。
  expect(
    await screen.findByText("LeRobot / LingBot 适配器（lerobot_lingbot_adapters）"),
  ).toBeTruthy();
  const pathInput = await screen.findByLabelText<HTMLInputElement>("源数据路径");
  expect(pathInput.value).toBe(brokenPath);
  const previewBox = await screen.findByLabelText("命令行预览");
  await waitFor(() => {
    expect(previewBox.textContent).toContain(`fix_scalar --input ${brokenPath}`);
    expect(previewBox.textContent).toContain("nas_platform/暂存/工具/");
  });

  fireEvent.click(screen.getByRole("button", { name: "运行工具" }));
  await waitFor(() => {
    expect(submittedBody).not.toBeNull();
  });
  expect(submittedBody).toMatchObject({
    mode: "fix_scalar",
    dataset_id: null,
    input_path: brokenPath,
    ingest_mode: "none",
    auto_ingest: false,
    output_root: "nas_platform",
    target_dir: "标量修复",
  });
});

it("验证契约：从 /models 跳转 /tools 预填 lingbot_pretrain_utils 全部清单参数且仅注入声明键", async () => {
  expect(
    validateToolsSearch({
      passOnly: "1",
      onlyReady: "true",
      excludeStale: "0",
      manifest: "  /tmp/m.json ",
    }),
  ).toMatchObject({
    passOnly: true,
    onlyReady: true,
    excludeStale: false,
    manifest: "/tmp/m.json",
  });

  const PRETRAIN_UTILS_TOOL = {
    ...SAMPLE_TOOL,
    tool_id: "lingbot_pretrain_utils",
    name: "LingBot 预训练工具集",
    executable_path: "/mnt/datasets/工具/lingbot_pretrain_utils/run.sh",
    requires_gpu: false,
    requires_input: false,
    default_target_dir: "预训练清单",
    default_ingest_mode: "none" as const,
    uses_output_dir: false,
    run_args: ["verify_group", "--manifest", "{param.manifest}"],
    modes: [
      {
        id: "export_txt",
        label: "导出 .txt 清单",
        description: "导出纯文本路径列表",
        requires_gpu: false,
        requires_input: false,
        default_target_dir: "预训练清单",
        timeout_s: 3600,
        output_format: "txt",
        output_version: null,
        default_ingest_mode: "none" as const,
        has_preflight: false,
        uses_output_dir: false,
        run_args: ["export_txt", "--manifest", "{param.manifest}"],
        preflight_args: null,
        preflight_append_flags: false,
      },
      {
        id: "verify_group",
        label: "L4 管线验收",
        description: "按清单批量核验训练管线可读性",
        requires_gpu: false,
        requires_input: false,
        default_target_dir: "预训练清单",
        timeout_s: 3600,
        output_format: "report",
        output_version: null,
        default_ingest_mode: "none" as const,
        has_preflight: false,
        uses_output_dir: false,
        run_args: ["verify_group", "--manifest", "{param.manifest}"],
        preflight_args: null,
        preflight_append_flags: false,
      },
    ],
    params: [
      {
        key: "manifest",
        label: "清单文件路径",
        kind: "string" as const,
        default: null,
        options: [],
        flag: null,
        false_flag: null,
        group: null,
        modes: ["verify_group", "export_txt"],
        required: true,
        help: null,
      },
      {
        key: "robot_name",
        label: "机器人型号",
        kind: "string" as const,
        default: null,
        options: [],
        flag: "--robot-name",
        false_flag: null,
        group: null,
        modes: ["verify_group"],
        required: false,
        help: null,
      },
      {
        key: "pass_only",
        label: "仅严格通过",
        kind: "bool" as const,
        default: false,
        options: [],
        flag: "--pass-only",
        false_flag: null,
        group: "筛选条件",
        modes: ["verify_group", "export_txt"],
        required: false,
        help: null,
      },
      {
        key: "only_ready",
        label: "仅已审核可进管线",
        kind: "bool" as const,
        default: false,
        options: [],
        flag: "--only-ready",
        false_flag: null,
        group: "筛选条件",
        modes: ["verify_group", "export_txt"],
        required: false,
        help: null,
      },
      {
        key: "exclude_stale",
        label: "排除过期数据/规则",
        kind: "bool" as const,
        default: false,
        options: [],
        flag: "--exclude-stale",
        false_flag: null,
        group: "筛选条件",
        modes: ["verify_group", "export_txt"],
        required: false,
        help: null,
      },
    ],
  };

  let submittedBody: Record<string, unknown> | null = null;
  const fetchImpl: FetchImplementation = async (request) => {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/tools") {
      return Response.json({
        tools_dir: "/mnt/datasets/工具",
        items: [SAMPLE_TOOL, PRETRAIN_UTILS_TOOL],
      });
    }
    if (pathname === "/api/tools/lingbot_pretrain_utils/run" && request.method === "POST") {
      submittedBody = (await request.json()) as Record<string, unknown>;
      return Response.json(TOOL_JOB, { status: 201 });
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, pathname)) {
      return Response.json(STATIC_JSON_RESPONSES[pathname]);
    }
    return Response.json({ detail: "Not Found" }, { status: 404 });
  };

  const manifestPath = "/var/lib/rdp/state/manifests/lingbot_vla_v2-v2-manifest.json";
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({
      initialEntries: [
        `/tools?toolId=lingbot_pretrain_utils&mode=verify_group&manifest=${encodeURIComponent(manifestPath)}&robotName=franka&passOnly=true&onlyReady=true&excludeStale=true`,
      ],
    }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );

  expect(await screen.findByText("LingBot 预训练工具集（lingbot_pretrain_utils）")).toBeTruthy();
  const manifestInput = await screen.findByLabelText<HTMLInputElement>("清单文件路径");
  expect(manifestInput.value).toBe(manifestPath);
  const robotNameInput = screen.getByLabelText<HTMLInputElement>("机器人型号");
  expect(robotNameInput.value).toBe("franka");
  expect(
    (await screen.findByRole("switch", { name: "仅严格通过" })).getAttribute("aria-checked"),
  ).toBe("true");
  expect(
    screen.getByRole("switch", { name: "仅已审核可进管线" }).getAttribute("aria-checked"),
  ).toBe("true");
  expect(
    screen.getByRole("switch", { name: "排除过期数据/规则" }).getAttribute("aria-checked"),
  ).toBe("true");

  const previewBox = await screen.findByLabelText("命令行预览");
  await waitFor(() => {
    expect(previewBox.textContent).toContain(`verify_group --manifest ${manifestPath}`);
    expect(previewBox.textContent).toContain("--robot-name franka");
    expect(previewBox.textContent).toContain("--pass-only");
    expect(previewBox.textContent).toContain("--only-ready");
    expect(previewBox.textContent).toContain("--exclude-stale");
  });

  fireEvent.click(screen.getByRole("button", { name: "运行工具" }));
  await waitFor(() => {
    expect(submittedBody).not.toBeNull();
  });
  expect(submittedBody).toMatchObject({
    mode: "verify_group",
    dataset_id: null,
    input_path: null,
    params: {
      manifest: manifestPath,
      robot_name: "franka",
      pass_only: true,
      only_ready: true,
      exclude_stale: true,
    },
  });
});

it("验证契约：URL 预填参数不会污染未声明对应 param 键的其他工具", async () => {
  let submittedBody: Record<string, unknown> | null = null;
  const fetchImpl = createMockFetch((body) => {
    submittedBody = body;
  });
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({
      initialEntries: [
        "/tools?toolId=mcap2lerobot&datasetId=dataset-1&manifest=/tmp/unused.json&passOnly=true&onlyReady=true&excludeStale=true",
      ],
    }),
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
  fireEvent.click(screen.getByRole("button", { name: "运行工具" }));
  await waitFor(() => {
    expect(submittedBody).not.toBeNull();
  });
  const submittedParams = (submittedBody as unknown as { params: Record<string, unknown> }).params;
  expect(submittedParams).toEqual({ format: "v3.0", skip_depth: true });
});

it("验证契约：/tools 支持远端关键词搜索与超百位初始 datasetId 回填、只读预检前校验必填项，且清理暂存需二次确认", async () => {
  let preflightCalls = 0;
  let cleanupCalls = 0;
  const datasetQueries: string[] = [];
  const fetchImpl: FetchImplementation = (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/datasets") {
      const q = url.searchParams.get("q") ?? "";
      datasetQueries.push(q);
      if (q === "dataset-150") {
        return Promise.resolve(
          Response.json({
            items: [{ dataset_id: "dataset-150", name: "agibot_150", entries: [] }],
            total: 1,
            indexed_at: null,
          }),
        );
      }
      if (q === "kitchen_205") {
        return Promise.resolve(
          Response.json({
            items: [{ dataset_id: "dataset-205", name: "kitchen_205", entries: [] }],
            total: 1,
            indexed_at: null,
          }),
        );
      }
      return Promise.resolve(Response.json(STATIC_JSON_RESPONSES["/api/datasets"]));
    }
    if (url.pathname === "/api/tools/mcap2lerobot/preflight" && request.method === "POST") {
      preflightCalls += 1;
      return Promise.resolve(Response.json(TOOL_JOB, { status: 201 }));
    }
    if (url.pathname === "/api/tools/runs/88/cleanup" && request.method === "POST") {
      cleanupCalls += 1;
      return Promise.resolve(Response.json({ ...TOOL_JOB, job_id: "89" }, { status: 201 }));
    }
    if (url.pathname === "/api/jobs/89") {
      return Promise.resolve(Response.json({ ...TOOL_JOB, job_id: "89" }));
    }
    if (url.pathname === "/api/jobs/89/log-chunk") {
      return Promise.resolve(Response.json(STATIC_JSON_RESPONSES["/api/jobs/88/log-chunk"]));
    }
    if (url.pathname === "/api/tools/runs/89") {
      return Promise.resolve(Response.json({ job_id: "89", state: null }));
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, url.pathname)) {
      return Promise.resolve(Response.json(STATIC_JSON_RESPONSES[url.pathname]));
    }
    return Promise.resolve(Response.json({ detail: "Not Found" }, { status: 404 }));
  };

  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({ initialEntries: ["/tools?toolId=mcap2lerobot"] }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );

  // 未选数据集时点击「运行只读预检」须触发前端必填校验并阻断请求。
  fireEvent.click(await screen.findByRole("button", { name: "运行只读预检" }));
  expect(await screen.findByText("请选择源数据集")).toBeTruthy();
  expect(preflightCalls).toBe(0);

  // 导航到初始 ?toolId=mcap2lerobot&datasetId=dataset-150（不在首屏 50 条内），自动按 q=dataset-150 补齐可读标签。
  await router.navigate({
    to: "/tools",
    search: { toolId: "mcap2lerobot", datasetId: "dataset-150" },
  });
  expect(await screen.findByText("agibot_150（dataset-150）")).toBeTruthy();

  // 输入数据集名称远端搜索第 100 条之后的 kitchen_205 并选中后发起预检。
  const select = screen.getByRole("combobox", { name: "源数据集" });
  fireEvent.mouseDown(select);
  fireEvent.change(select, { target: { value: "kitchen_205" } });
  fireEvent.click(await screen.findByRole("option", { name: "kitchen_205（dataset-205）" }));
  expect(datasetQueries).toContain("kitchen_205");

  fireEvent.click(screen.getByRole("button", { name: "运行只读预检" }));
  await waitFor(() => {
    expect(preflightCalls).toBe(1);
  });

  // 跳转到作业详情页后点击「清理暂存」须先弹 Popconfirm，确认后才真正请求后端。
  const cleanupBtn = await screen.findByRole("button", { name: "清理暂存" });
  fireEvent.click(cleanupBtn);
  expect(
    await screen.findByText("确认清理该次运行的暂存目录？清理后未入库产物将被删除。"),
  ).toBeTruthy();
  expect(cleanupCalls).toBe(0);
  fireEvent.click(screen.getByRole("button", { name: /确\s*认\s*清\s*理/ }));
  await waitFor(() => {
    expect(cleanupCalls).toBe(1);
  });
});

it("验证契约：/tools 动态分类胶囊、按类分组 9 宫格、四层卡片、搜索、进出详情与一键复制命令", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });

  const mcapTool = {
    ...SAMPLE_TOOL,
    category: "数据集处理",
  };
  const archiveTool = {
    ...SAMPLE_TOOL,
    tool_id: "aa_archive_only",
    name: "[专项归档] 老项目历史转换",
    description: "仅用于历史批次归档复现",
    category: "专项归档",
    requires_gpu: false,
    gpu_count: null,
    target_datasets: ["legacy_ds"],
    robot_models: [],
    formats: ["lerobot"],
    modes: [],
    params: [],
  };
  const firstSampleMode = SAMPLE_TOOL.modes[0];
  if (!firstSampleMode) throw new Error("SAMPLE_TOOL 缺少默认模式");
  const inplaceTool = {
    ...SAMPLE_TOOL,
    tool_id: "lerobot_lingbot_adapters",
    name: "[原位清洗] LeRobot 适配器",
    description: "原位修复 shape:[1] 标量列与 tasks.parquet 索引",
    category: "数据集处理",
    requires_gpu: true,
    gpu_count: 2,
    modifies_input: true,
    uses_output_dir: false,
    default_ingest_mode: "none" as const,
    target_datasets: ["ds_alpha", "ds_beta", "ds_gamma", "ds_delta"],
    robot_models: ["franka"],
    formats: ["lerobot"],
    modes: [
      {
        ...firstSampleMode,
        id: "fix_scalar",
        label: "修复标量列",
        requires_gpu: true,
        gpu_count: 2,
        modifies_input: true,
        uses_output_dir: false,
        default_ingest_mode: "none" as const,
      },
    ],
    params: [],
  };
  const genericDownloadTool = {
    ...SAMPLE_TOOL,
    tool_id: "rdp-dl",
    name: "开源数据/模型下载 (rdp-dl)",
    description: "面向 Hugging Face 的独立下载工具",
    category: null,
    requires_gpu: false,
    gpu_count: null,
    allow_network: true,
    default_target_dir: "开源下载",
    formats: [],
    robot_models: [],
    target_datasets: [],
    requires_input: false,
    modes: [],
    params: [],
  };
  const fetchImpl: FetchImplementation = (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/tools") {
      return Promise.resolve(
        Response.json({
          tools_dir: "/mnt/datasets/工具",
          items: [archiveTool, mcapTool, inplaceTool, genericDownloadTool],
          conflicts: [],
        }),
      );
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, url.pathname)) {
      return Promise.resolve(Response.json(STATIC_JSON_RESPONSES[url.pathname]));
    }
    return Promise.resolve(Response.json({ detail: "Not Found" }, { status: 404 }));
  };

  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({ initialEntries: ["/tools"] }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );

  // 1. 动态分类胶囊仅渲染实际在用的分类（空分类不显示），全局按分类顺序分组渲染；<=9 隐藏分页条。
  const grid = await screen.findByRole("list", { name: "工具清单列表" });
  await waitFor(() => {
    expect(within(grid).getAllByRole("button")).toHaveLength(4);
  });
  const tabs = screen.getAllByRole("tab").map((el) => el.textContent.trim());
  expect(tabs).toEqual(["全部", "数据集处理", "专项归档", "未分类"]);
  expect(screen.queryByRole("tab", { name: "检验工具" })).toBeNull();
  const groupSections = grid.querySelectorAll("section.tools-group");
  expect([...groupSections].map((section) => section.getAttribute("aria-label"))).toEqual([
    "数据集处理",
    "专项归档",
    "未分类",
  ]);
  const cards = within(grid).getAllByRole("button");
  expect(cards[0]?.textContent).toContain("lerobot_lingbot_adapters");
  expect(cards[cards.length - 1]?.textContent).toContain("rdp-dl");
  expect(document.querySelector(".tools-pagination")).toBeNull();

  // 2. 四层卡片内容：顶行含 2×GPU 与 原位徽标，第 3 层最多 3 个标签 + +N，底行 tool_id · v版本 · N 种模式。
  const adapterCard = within(grid).getByRole("button", { name: /\[原位清洗\] LeRobot 适配器/ });
  expect(adapterCard.textContent).toContain("2×GPU");
  expect(adapterCard.textContent).toContain("原位");
  expect(adapterCard.textContent).toContain("ds_alpha");
  expect(adapterCard.textContent).toContain("+3");
  expect(adapterCard.textContent).toContain("lerobot_lingbot_adapters · v0.1.0 · 1 种模式");

  // 3. 动态分类胶囊筛选（包含未分类与自定义分类）。
  fireEvent.click(screen.getByRole("tab", { name: "数据集处理" }));
  expect(within(grid).getAllByRole("button")).toHaveLength(2);

  fireEvent.click(screen.getByRole("tab", { name: "专项归档" }));
  expect(within(grid).getAllByRole("button")).toHaveLength(1);
  expect(within(grid).getByRole("button").textContent).toContain("aa_archive_only");

  fireEvent.click(screen.getByRole("tab", { name: "未分类" }));
  expect(within(grid).getAllByRole("button")).toHaveLength(1);
  expect(within(grid).getByRole("button").textContent).toContain("rdp-dl");

  // 4. 搜索框实时匹配 robot_models / formats / target_datasets / tool_id。
  fireEvent.click(screen.getByRole("tab", { name: "全部" }));
  const searchInput = screen.getByLabelText("搜索工具");
  fireEvent.change(searchInput, { target: { value: "R1_lite_table" } });
  expect(within(grid).getAllByRole("button")).toHaveLength(1);
  expect(within(grid).getByRole("button").textContent).toContain("mcap2lerobot");
  fireEvent.change(searchInput, { target: { value: "" } });

  // 5. 点击卡片进入独立详情/运行视图（URL 带 ?toolId=），支持一键复制命令，面包屑一键返回 9 宫格。
  fireEvent.click(within(grid).getByRole("button", { name: /mcap2lerobot/ }));
  expect(await screen.findByLabelText("工具适用说明")).toBeTruthy();
  expect(router.state.location.search).toMatchObject({ toolId: "mcap2lerobot" });

  const copyBtn = await screen.findByRole("button", { name: "复制命令" });
  fireEvent.click(copyBtn);
  await waitFor(() => {
    expect(writeText).toHaveBeenCalledTimes(1);
  });
  expect(await screen.findByRole("button", { name: "已复制" })).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "工具库" }));
  const gridAfterBack = await screen.findByRole("list", { name: "工具清单列表" });
  expect(within(gridAfterBack).getAllByRole("button")).toHaveLength(4);
  expect(router.state.location.search).toEqual({});
});

it("验证契约：工具总数超过 9 个时展示分页条，每页严格 9 张卡片", async () => {
  const twelveTools = Array.from({ length: 12 }, (_, idx) => ({
    ...SAMPLE_TOOL,
    tool_id: `demo_tool_${String(idx + 1).padStart(2, "0")}`,
    name: `演示工具 ${String(idx + 1).padStart(2, "0")}`,
    category: "format_convert" as const,
    target_datasets: [],
    modes: [],
    params: [],
  }));
  const fetchImpl: FetchImplementation = (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/tools") {
      return Promise.resolve(
        Response.json({ tools_dir: "/mnt/datasets/工具", items: twelveTools }),
      );
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, url.pathname)) {
      return Promise.resolve(Response.json(STATIC_JSON_RESPONSES[url.pathname]));
    }
    return Promise.resolve(Response.json({ detail: "Not Found" }, { status: 404 }));
  };

  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({ initialEntries: ["/tools"] }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );

  // 第 1 页固定 9 张，分页条可见。
  const grid = await screen.findByRole("list", { name: "工具清单列表" });
  await waitFor(() => {
    expect(within(grid).getAllByRole("button")).toHaveLength(9);
  });
  expect(document.querySelector(".tools-pagination")).not.toBeNull();

  // 翻至第 2 页展示剩余 3 张。
  fireEvent.click(screen.getByTitle("2"));
  await waitFor(() => {
    expect(within(grid).getAllByRole("button")).toHaveLength(3);
  });
});

it("验证契约：URL 携带 datasetId + linkName 跳 /tools 时精确回填并提交 link_name", async () => {
  expect(
    validateToolsSearch({
      toolId: "lerobot_lingbot_adapters",
      mode: "fix_scalar",
      datasetId: "dataset-14",
      linkName: " 故障子集B ",
    }),
  ).toMatchObject({
    toolId: "lerobot_lingbot_adapters",
    mode: "fix_scalar",
    datasetId: "dataset-14",
    linkName: "故障子集B",
  });

  const firstSampleMode = SAMPLE_TOOL.modes[0];
  if (!firstSampleMode) throw new Error("SAMPLE_TOOL 缺少默认模式");
  const adapterTool = {
    ...SAMPLE_TOOL,
    tool_id: "lerobot_lingbot_adapters",
    name: "LeRobot / LingBot 适配器",
    uses_output_dir: false,
    modifies_input: true,
    default_ingest_mode: "none" as const,
    modes: [
      {
        ...firstSampleMode,
        id: "fix_scalar",
        label: "修复标量列",
        uses_output_dir: false,
        modifies_input: true,
        default_ingest_mode: "none" as const,
        run_args: ["fix_scalar", "--input", "{input_path}"],
      },
    ],
    params: [],
  };

  let submittedBody: Record<string, unknown> | null = null;
  const fetchImpl: FetchImplementation = async (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/tools") {
      return Response.json({ tools_dir: "/mnt/datasets/工具", items: [adapterTool] });
    }
    if (url.pathname === "/api/datasets") {
      return Response.json({
        items: [{ dataset_id: "dataset-14", name: "libero_10" }],
        total: 1,
      });
    }
    if (url.pathname === "/api/tools/lerobot_lingbot_adapters/run" && request.method === "POST") {
      submittedBody = (await request.json()) as Record<string, unknown>;
      return Response.json(TOOL_JOB, { status: 201 });
    }
    if (url.pathname === `/api/jobs/${TOOL_JOB.job_id}`) {
      return Response.json(TOOL_JOB);
    }
    if (url.pathname === `/api/jobs/${TOOL_JOB.job_id}/log-chunk`) {
      return Response.json({ status: "available", lines: [], next_offset: 0, has_more: false });
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, url.pathname)) {
      return Response.json(STATIC_JSON_RESPONSES[url.pathname]);
    }
    return Response.json({ detail: "Not Found" }, { status: 404 });
  };

  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({
      initialEntries: [
        `/tools?toolId=lerobot_lingbot_adapters&mode=fix_scalar&datasetId=dataset-14&linkName=${encodeURIComponent("故障子集B")}`,
      ],
    }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );

  const linkInput = await screen.findByLabelText<HTMLInputElement>("数据链接（可选）");
  expect(linkInput.value).toBe("故障子集B");
  const previewBox = await screen.findByLabelText("命令行预览");
  await waitFor(() => {
    expect(previewBox.textContent).toContain("<数据集:dataset-14/故障子集B>");
  });

  fireEvent.click(screen.getByRole("button", { name: "运行工具" }));
  await waitFor(() => {
    expect(submittedBody).not.toBeNull();
  });
  expect(submittedBody).toMatchObject({
    mode: "fix_scalar",
    dataset_id: "dataset-14",
    link_name: "故障子集B",
    input_path: null,
    ingest_mode: "none",
    auto_ingest: false,
  });
});

it("验证契约：前端严格以清单 modifies_input 布尔值渲染原位徽标，不按文案关键字猜测", async () => {
  const firstSampleMode = SAMPLE_TOOL.modes[0];
  if (!firstSampleMode) throw new Error("SAMPLE_TOOL 缺少默认模式");
  const auditMode = {
    ...firstSampleMode,
    id: "audit",
    label: "原位重写修复体检",
    description: "只读检查，绝不写入",
    uses_output_dir: false,
    requires_input: true,
    modifies_input: false,
    default_ingest_mode: "none" as const,
  };
  const mutateMode = {
    ...firstSampleMode,
    id: "mutate",
    label: "标准处理模式",
    description: "无原位字样但显式声明 modifies_input=true",
    uses_output_dir: false,
    requires_input: true,
    modifies_input: true,
    default_ingest_mode: "none" as const,
  };
  // 文案刻意包含「原位 / 重写 / 修复」，但清单显式声明 modifies_input=false：绝不能误标为原位修改。
  const readonlyNamedTool = {
    ...SAMPLE_TOOL,
    tool_id: "readonly_audit_tool",
    name: "原位修复重写检测器",
    description: "只读检测数据是否需要原位重写或修复",
    uses_output_dir: false,
    requires_input: true,
    modifies_input: false,
    default_ingest_mode: "none" as const,
    modes: [auditMode, mutateMode],
    params: [],
  };
  const pureReadonlyCardTool = {
    ...readonlyNamedTool,
    tool_id: "pure_readonly_checker",
    name: "原位修复只读核验工具",
    modes: [auditMode],
  };

  const fetchImpl: FetchImplementation = (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/tools") {
      return Promise.resolve(
        Response.json({
          tools_dir: "/mnt/datasets/工具",
          items: [pureReadonlyCardTool, readonlyNamedTool],
        }),
      );
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, url.pathname)) {
      return Promise.resolve(Response.json(STATIC_JSON_RESPONSES[url.pathname]));
    }
    return Promise.resolve(Response.json({ detail: "Not Found" }, { status: 404 }));
  };

  // 1. 卡片页：pure_readonly_checker 虽然名称/描述含「原位修复」，但 modifies_input=false -> 不渲染「原位」徽标。
  const gridQueryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const gridRouter = createAppRouter({
    queryClient: gridQueryClient,
    fetchImpl,
    history: createMemoryHistory({ initialEntries: ["/tools"] }),
  });
  await gridRouter.load();
  const gridRender = render(
    <QueryClientProvider client={gridQueryClient}>
      <RouterProvider router={gridRouter} />
    </QueryClientProvider>,
  );
  const grid = await screen.findByRole("list", { name: "工具清单列表" });
  const pureCard = await within(grid).findByRole("button", { name: /原位修复只读核验工具/ });
  // 卡片顶行徽标区不存在独立「原位」Tag。
  expect(within(pureCard).queryByText("原位")).toBeNull();
  const mixedCard = within(grid).getByRole("button", { name: /原位修复重写检测器/ });
  expect(within(mixedCard).getByText("原位")).toBeTruthy();
  gridRender.unmount();

  // 2. 详情页：modifies_input=false 的「原位重写修复体检」模式显示「无新目录产物」而非警告色「原位修改输入」。
  const auditQueryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const auditRouter = createAppRouter({
    queryClient: auditQueryClient,
    fetchImpl,
    history: createMemoryHistory({
      initialEntries: ["/tools?toolId=readonly_audit_tool&mode=audit"],
    }),
  });
  await auditRouter.load();
  const auditRender = render(
    <QueryClientProvider client={auditQueryClient}>
      <RouterProvider router={auditRouter} />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("无新目录产物")).toBeTruthy();
  expect(screen.queryByText("直接修改原文件，不生成新目录")).toBeNull();
  auditRender.unmount();

  // 3. 详情页：文案无任何原位字样但 modifies_input=true 的模式必须渲染「直接修改原文件，不生成新目录」。
  const mutateQueryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const mutateRouter = createAppRouter({
    queryClient: mutateQueryClient,
    fetchImpl,
    history: createMemoryHistory({
      initialEntries: ["/tools?toolId=readonly_audit_tool&mode=mutate"],
    }),
  });
  await mutateRouter.load();
  render(
    <QueryClientProvider client={mutateQueryClient}>
      <RouterProvider router={mutateRouter} />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("直接修改原文件，不生成新目录")).toBeTruthy();
});

it("验证契约：uses_output_dir=false 的无输出工具免选可写存储盘且无任何可写根时仍可提交 output_root=null", async () => {
  const firstSampleMode = SAMPLE_TOOL.modes[0];
  if (!firstSampleMode) throw new Error("SAMPLE_TOOL 缺少默认模式");
  const verifyOnlyTool = {
    ...SAMPLE_TOOL,
    tool_id: "verify_only_tool",
    name: "只读核验工具",
    requires_input: false,
    uses_output_dir: false,
    modifies_input: false,
    default_ingest_mode: "none" as const,
    modes: [
      {
        ...firstSampleMode,
        id: "verify",
        label: "只读核验",
        requires_input: false,
        uses_output_dir: false,
        modifies_input: false,
        default_ingest_mode: "none" as const,
        run_args: ["verify"],
      },
    ],
    params: [],
  };
  let submittedBody: Record<string, unknown> | null = null;
  const fetchImpl: FetchImplementation = async (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/tools") {
      return Response.json({ tools_dir: "/mnt/datasets/工具", items: [verifyOnlyTool] });
    }
    if (url.pathname === "/api/storage-roots") {
      // 刻意返回 0 个可写存储盘，验证无输出工具完全不依赖可写输出根。
      return Response.json({ items: [] });
    }
    if (url.pathname === "/api/tools/verify_only_tool/run" && request.method === "POST") {
      submittedBody = (await request.json()) as Record<string, unknown>;
      return Response.json(TOOL_JOB, { status: 201 });
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, url.pathname)) {
      return Response.json(STATIC_JSON_RESPONSES[url.pathname]);
    }
    return Response.json({ detail: "Not Found" }, { status: 404 });
  };
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({
      initialEntries: ["/tools?toolId=verify_only_tool&mode=verify"],
    }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  expect(await screen.findByText(/无需选择可写输出存储盘/)).toBeTruthy();
  expect(screen.queryByLabelText("输出可写存储盘")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "运行工具" }));
  await waitFor(() => {
    expect(submittedBody).not.toBeNull();
  });
  expect(submittedBody).toMatchObject({
    mode: "verify",
    output_root: null,
    ingest_mode: "none",
    auto_ingest: false,
  });
});

it("验证契约：跨分类全局每页 9 张分页后仍按当前页所属分类分组，并展示重复 tool_id 冲突提示", async () => {
  const multiCatTools = Array.from({ length: 12 }, (_, idx) => ({
    ...SAMPLE_TOOL,
    tool_id: `paged_tool_${String(idx + 1).padStart(2, "0")}`,
    name: `分页工具 ${String(idx + 1)}`,
    category: idx < 6 ? "数据集处理" : "下载工具",
  }));
  const fetchImpl: FetchImplementation = (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/tools") {
      return Promise.resolve(
        Response.json({
          tools_dir: "/mnt/datasets/工具",
          items: multiCatTools,
          conflicts: [
            {
              tool_id: "dup_tool",
              selected_manifest_path: "工具/数据集处理/dup_tool/rdp-tool.toml",
              manifest_paths: [
                "工具/数据集处理/dup_tool/rdp-tool.toml",
                "工具/下载工具/dup_tool/rdp-tool.toml",
              ],
              message:
                "发现重复 tool_id「dup_tool」的 rdp-tool.toml，当前优先选用工具/数据集处理/dup_tool/rdp-tool.toml",
            },
          ],
        }),
      );
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, url.pathname)) {
      return Promise.resolve(Response.json(STATIC_JSON_RESPONSES[url.pathname]));
    }
    return Promise.resolve(Response.json({ detail: "Not Found" }, { status: 404 }));
  };

  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({ initialEntries: ["/tools"] }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );

  expect(await screen.findByText("发现 1 个重复 tool_id 冲突")).toBeTruthy();
  const grid = await screen.findByRole("list", { name: "工具清单列表" });
  expect(within(grid).getAllByRole("button")).toHaveLength(9);
  const page1Groups = [...grid.querySelectorAll("section.tools-group")];
  expect(page1Groups.map((el) => el.getAttribute("aria-label"))).toEqual([
    "数据集处理",
    "下载工具",
  ]);
  expect(within(page1Groups[0] as HTMLElement).getAllByRole("button")).toHaveLength(6);
  expect(within(page1Groups[1] as HTMLElement).getAllByRole("button")).toHaveLength(3);

  fireEvent.click(screen.getByTitle("2"));
  await waitFor(() => {
    expect(within(grid).getAllByRole("button")).toHaveLength(3);
  });
  const page2Groups = [...grid.querySelectorAll("section.tools-group")];
  expect(page2Groups.map((el) => el.getAttribute("aria-label"))).toEqual(["下载工具"]);
});

it("验证契约：详情页最顶部第一行仅对管理员显示类别管理栏（含 ready 与非 ready），普通成员完全隐藏", async () => {
  const unreadyTool = {
    ...SAMPLE_TOOL,
    tool_id: "broken_tool",
    name: "缺失程序工具",
    category: "检验工具",
    status: "missing_executable" as const,
    error: "可执行文件不存在",
    modes: [],
  };
  let role: "administrator" | "member" = "member";
  const fetchImpl: FetchImplementation = (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/auth/me") {
      return Promise.resolve(Response.json({ ...account, role }));
    }
    if (url.pathname === "/api/tools") {
      return Promise.resolve(
        Response.json({
          tools_dir: "/mnt/datasets/工具",
          items: [SAMPLE_TOOL, unreadyTool],
          conflicts: [],
        }),
      );
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, url.pathname)) {
      return Promise.resolve(Response.json(STATIC_JSON_RESPONSES[url.pathname]));
    }
    return Promise.resolve(Response.json({ detail: "Not Found" }, { status: 404 }));
  };

  // 1. 普通成员查看 ready 与非 ready 卡片，整行完全隐藏。
  for (const toolId of ["mcap2lerobot", "broken_tool"]) {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const router = createAppRouter({
      queryClient,
      fetchImpl,
      history: createMemoryHistory({ initialEntries: [`/tools?toolId=${toolId}`] }),
    });
    await router.load();
    const view = render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    expect(await screen.findByLabelText("工具适用说明")).toBeTruthy();
    expect(screen.queryByLabelText("工具分类管理")).toBeNull();
    view.unmount();
  }

  // 2. 管理员查看 ready 与非 ready 卡片，第一行均显示且位于 ToolScopeSummary 之前。
  role = "administrator";
  for (const toolId of ["mcap2lerobot", "broken_tool"]) {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const router = createAppRouter({
      queryClient,
      fetchImpl,
      history: createMemoryHistory({ initialEntries: [`/tools?toolId=${toolId}`] }),
    });
    await router.load();
    const view = render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    const bar = await screen.findByLabelText("工具分类管理");
    const scopeSummary = await screen.findByLabelText("工具适用说明");
    expect(
      Boolean(bar.compareDocumentPosition(scopeSummary) & Node.DOCUMENT_POSITION_FOLLOWING),
    ).toBe(true);
    view.unmount();
  }
});

it("验证契约：管理员修改分类遇到 409 目标目录碰撞可取消或确认覆盖，保存后自动重扫并移除空分类胶囊", async () => {
  const initialMcapTool = {
    ...SAMPLE_TOOL,
    tool_id: "mcap2lerobot",
    name: "mcap2lerobot",
    category: "旧分类",
  };
  const validatorTool = {
    ...SAMPLE_TOOL,
    tool_id: "validator_tool",
    name: "校验器",
    category: "检验工具",
    requires_input: false,
    uses_output_dir: false,
  };
  let currentTools = [initialMcapTool, validatorTool];
  const putRequests: { category: string; overwrite: boolean }[] = [];

  const fetchImpl: FetchImplementation = async (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/tools") {
      return Response.json({
        tools_dir: "/mnt/datasets/工具",
        items: currentTools,
        conflicts: [],
      });
    }
    if (url.pathname === "/api/tools/mcap2lerobot/category" && request.method === "PUT") {
      const payload = (await request.json()) as { category: string; overwrite: boolean };
      putRequests.push(payload);
      if (!payload.overwrite) {
        const baseProblem = (await problemResponse(409).json()) as Record<string, unknown>;
        return Response.json(
          {
            ...baseProblem,
            detail: "目标分类下已存在同名工具目录",
            diagnostics: [
              {
                level: "error",
                category: "conflict",
                stage: "修改工具分类",
                source: "平台",
                objects: [{ key: "tool_id", value: "mcap2lerobot" }],
                rule: "TOOL_CATEGORY_TARGET_EXISTS",
                actual: `目标分类「${payload.category}」下已存在同名目录 mcap2lerobot`,
                expected: "目标路径不存在同名目录，或管理员确认覆盖",
                consequence: "原工具目录与分类保持不变",
                next_step: "确认是否覆盖",
              },
            ],
          },
          { status: 409, headers: { "Content-Type": "application/problem+json" } },
        );
      }
      const updated = { ...initialMcapTool, category: payload.category };
      currentTools = [updated, validatorTool];
      return Response.json(updated);
    }
    if (Object.hasOwn(STATIC_JSON_RESPONSES, url.pathname)) {
      return Response.json(STATIC_JSON_RESPONSES[url.pathname]);
    }
    return Response.json({ detail: "Not Found" }, { status: 404 });
  };

  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({ initialEntries: ["/tools?toolId=mcap2lerobot"] }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );

  const categoryInput = await screen.findByLabelText("工具所属分类");
  fireEvent.change(categoryInput, { target: { value: "新自定义分类" } });
  fireEvent.click(screen.getByRole("button", { name: /^保\s*存$/ }));

  // 1. 遇到目标碰撞弹出确认框，点「不覆盖」留在当前页不发第二次请求。
  expect(await screen.findByText("目标分类下已存在同名工具目录")).toBeTruthy();
  expect(putRequests).toEqual([{ category: "新自定义分类", overwrite: false }]);
  fireEvent.click(screen.getByRole("button", { name: "不覆盖" }));
  await waitFor(() => {
    // jsdom 不触发 CSS 退场动画结束事件，带 leave 类或无 dialog 即视为弹窗已关闭。
    const dialog = screen.queryByRole("dialog");
    expect(dialog === null || dialog.className.includes("ant-zoom-leave")).toBe(true);
  });
  expect(putRequests).toHaveLength(1);
  expect(router.state.location.search).toMatchObject({ toolId: "mcap2lerobot" });

  // 2. 再次保存并点「覆盖」，触发 overwrite: true 并刷新清单，返回首页后空分类「旧分类」已消失。
  fireEvent.click(screen.getByRole("button", { name: /^保\s*存$/ }));
  const reopenedDialog = await screen.findByRole("dialog");
  expect(within(reopenedDialog).getByText("目标分类下已存在同名工具目录")).toBeTruthy();
  fireEvent.click(within(reopenedDialog).getByRole("button", { name: /^覆\s*盖$/ }));

  expect(await screen.findByText("已保存分类「新自定义分类」")).toBeTruthy();
  expect(putRequests).toEqual([
    { category: "新自定义分类", overwrite: false },
    { category: "新自定义分类", overwrite: false },
    { category: "新自定义分类", overwrite: true },
  ]);

  fireEvent.click(screen.getByRole("button", { name: "返回工具库" }));
  const grid = await screen.findByRole("list", { name: "工具清单列表" });
  expect(within(grid).getAllByRole("button")).toHaveLength(2);
  expect(screen.queryByRole("tab", { name: "旧分类" })).toBeNull();
  expect(screen.getByRole("tab", { name: "新自定义分类" })).toBeTruthy();
});
