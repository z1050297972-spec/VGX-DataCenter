// 方案 A 开源下载终端工作台（rdp-dl）与命令行构造器契约测试。
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { account } from "../accounts/testSupport";
import type { FetchImplementation } from "../api/client";
import type { Job } from "../api/jobs";
import { onlineWorker } from "../jobs/testSupport";
import { createAppRouter } from "../router";
import { buildRdpDlCommands, parseRepoInput } from "./commandBuilder";

const RDP_DL_TOOL = {
  tool_id: "rdp-dl",
  name: "开源数据/模型下载 (rdp-dl)",
  version: "0.1.0",
  description: "面向 Hugging Face / hf-mirror.com 的独立零依赖下载 CLI",
  status: "ready" as const,
  error: null,
  manifest_path: "/mnt/datasets/工具/_manifests/rdp-dl.toml",
  tool_dir: "/mnt/datasets/工具/rdp-dl",
  executable_path: "/mnt/datasets/工具/rdp-dl/bin/rdp-dl",
  requires_gpu: false,
  requires_input: false,
  allow_network: true,
  timeout_s: 604800,
  formats: [],
  robot_models: [],
  output_format: "lerobot",
  output_version: null,
  output_layout: "single" as const,
  default_target_dir: "开源下载",
  default_ingest_mode: "new_dataset" as const,
  has_preflight: true,
  uses_output_dir: true,
  run_args: ["download", "{param.repo}", "-o", "{output_dir}"],
  preflight_args: ["inspect", "{param.repo}"],
  preflight_append_flags: false,
  modes: [
    {
      id: "download",
      label: "下载数据集或模型（download）",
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
  params: [],
};

const CREATED_TOOL_JOB: Job = {
  job_id: "901",
  type_name: "tool_run",
  display_name: "运行工具",
  parameters: { tool_id: "rdp-dl", params: { repo: "lerobot/svla_so101_pickplace" } },
  submitted_by: { account_id: account.account_id, name: account.display_name, deleted: false },
  submitted_at: "2026-12-05T00:00:00Z",
  resubmitted_from: null,
  state: "completed",
  started_at: "2026-12-05T00:00:01Z",
  ended_at: "2026-12-05T00:00:05Z",
  progress: null,
  progress_at: null,
  elapsed_s: 4,
  artifacts: [],
  log_path: "logs/运行工具/2026-12-05_000001_000.log",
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
    elapsed_s: 4,
  },
  diagnostics: [],
  recovery_mode: "interrupt",
  recovery_count: 0,
  gpu_index: null,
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

it("纯函数解析 Hugging Face 链接与构造 rdp-dl 命令（含子目录、相机排除与 systemd 包装）", () => {
  const parsed = parseRepoInput(
    "https://hf-mirror.com/datasets/IPEC-COMMUNITY/libero_spatial/tree/v2.1/task_a",
    "model",
  );
  expect(parsed).toEqual({
    repo: "IPEC-COMMUNITY/libero_spatial",
    repoType: "dataset",
    revision: "v2.1",
    subdir: "task_a",
    detectedFromUrl: true,
  });

  const built = buildRdpDlCommands({
    repoInput: "https://hf-mirror.com/datasets/IPEC-COMMUNITY/libero_spatial/tree/v2.1/task_a",
    repoType: "dataset",
    revision: "v2.1",
    rootPath: "/mnt/nas_platform",
    targetDir: "开源下载",
    folderName: "",
    subdir: "task_a",
    stripSubdir: true,
    excludeVideo: false,
    excludeCamera: "observation.images.wrist",
    include: "",
    exclude: "*.bak",
    workers: 12,
    limitRate: 25,
    endpoint: "https://huggingface.co",
    proxy: "http://127.0.0.1:7890",
    useSystemd: true,
  });

  expect(built.derivedFolderName).toBe("task_a");
  expect(built.targetPath).toBe("/mnt/nas_platform/开源下载/task_a");
  expect(built.downloadCmd).toContain("systemd-run --user --unit=rdp-dl-task-a --collect");
  expect(built.downloadCmd).toContain(
    "rdp-dl download IPEC-COMMUNITY/libero_spatial --type dataset",
  );
  expect(built.downloadCmd).toContain("--strip-subdir");
  expect(built.downloadCmd).toContain("--workers 12");
  expect(built.downloadCmd).toContain("--limit-rate 25");
  expect(built.downloadCmd).toContain("--exclude-camera observation.images.wrist");
  expect(built.downloadCmd).toContain("--endpoint https://huggingface.co");
  expect(built.downloadCmd).toContain("--proxy http://127.0.0.1:7890");
  expect(built.inspectCmd).toContain("rdp-dl inspect IPEC-COMMUNITY/libero_spatial");
  expect(built.verifyCmd).toBe("rdp-dl verify '/mnt/nas_platform/开源下载/task_a' --hash");
});

it("渲染 /downloads 终端工作台：粘贴链接实时生成命令，并一键提交 rdp-dl 后台运行与预检", async () => {
  let runBody: Record<string, unknown> | null = null;
  let preflightBody: Record<string, unknown> | null = null;
  const fetchImpl: FetchImplementation = async (request) => {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/auth/me") return Response.json(account);
    if (pathname === "/api/worker/status") return Response.json(onlineWorker);
    if (pathname === "/api/version") return Response.json({ version: "0.1.0" });
    if (pathname === "/api/navigation/recovery") {
      return Response.json({ blocked: false, job_id: null, failed_at: null, summary: null });
    }
    if (pathname === "/api/downloads/token") return Response.json({ configured: true });
    if (pathname === "/api/tools") {
      return Response.json({ tools_dir: "/mnt/datasets/工具", items: [RDP_DL_TOOL] });
    }
    if (pathname === "/api/storage-roots") {
      return Response.json({
        items: [
          {
            name: "ro_root",
            path: "/mnt/ro",
            writable: false,
            effective_permission: "read",
            online: true,
            reason: null,
            checked_at: "2026-12-05T00:00:00Z",
          },
          {
            name: "nas_platform",
            path: "/mnt/nas_platform",
            writable: true,
            effective_permission: "read_write",
            online: true,
            reason: null,
            checked_at: "2026-12-05T00:00:00Z",
          },
        ],
      });
    }
    if (pathname === "/api/tools/rdp-dl/preflight" && request.method === "POST") {
      preflightBody = (await request.json()) as Record<string, unknown>;
      return Response.json(
        { ...CREATED_TOOL_JOB, job_id: "900", type_name: "tool_preflight" },
        { status: 201 },
      );
    }
    if (pathname === "/api/tools/rdp-dl/run" && request.method === "POST") {
      runBody = (await request.json()) as Record<string, unknown>;
      return Response.json(CREATED_TOOL_JOB, { status: 201 });
    }
    if (pathname === "/api/jobs/901" || pathname === "/api/jobs/900") {
      return Response.json(CREATED_TOOL_JOB);
    }
    if (pathname.endsWith("/log-chunk")) {
      return Response.json({
        chunk: {
          status: "available",
          offset: 0,
          next_offset: 12,
          total_bytes: 12,
          lines: ["rdp-dl done"],
          has_more: false,
        },
      });
    }
    if (pathname.startsWith("/api/tools/runs/")) {
      return Response.json({ job_id: "901", state: null });
    }
    return Response.json({ detail: "Not Found" }, { status: 404 });
  };

  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({ initialEntries: ["/downloads"] }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );

  expect(
    await screen.findByRole("heading", { name: "开源下载（rdp-dl 终端工作台）" }),
  ).toBeTruthy();
  expect(await screen.findByText(/HF Token：已配置/)).toBeTruthy();

  const repoInput = screen.getByLabelText("仓库标识或链接");
  fireEvent.change(repoInput, {
    target: { value: "https://huggingface.co/datasets/lerobot/svla_so101_pickplace" },
  });

  const downloadCmdBox = await screen.findByLabelText("终端下载命令");
  await waitFor(() => {
    expect(downloadCmdBox.textContent).toContain(
      "rdp-dl download lerobot/svla_so101_pickplace --type dataset -o '/mnt/nas_platform/开源下载/svla_so101_pickplace'",
    );
  });

  fireEvent.click(screen.getByRole("button", { name: "在平台后台下载" }));
  await waitFor(() => {
    expect(runBody).not.toBeNull();
  });
  expect(runBody).toMatchObject({
    mode: "download",
    dataset_id: null,
    input_path: null,
    output_root: "nas_platform",
    target_dir: "开源下载",
    ingest_mode: "new_dataset",
    auto_ingest: true,
    params: {
      repo: "lerobot/svla_so101_pickplace",
      repo_type: "dataset",
      revision: "main",
      endpoint: "https://hf-mirror.com",
      proxy: "none",
    },
  });
  expect(preflightBody).toBeNull();
});

it("普通成员访问 /downloads 不请求管理员 HF Token 接口，且缺少 rdp-dl 清单时仍可使用终端命令", async () => {
  let tokenRequested = false;
  const fetchImpl: FetchImplementation = (request) => {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/auth/me") {
      return Promise.resolve(Response.json({ ...account, role: "member" }));
    }
    if (pathname === "/api/downloads/token") {
      tokenRequested = true;
      return Promise.resolve(Response.json({ detail: "forbidden" }, { status: 403 }));
    }
    if (pathname === "/api/worker/status") return Promise.resolve(Response.json(onlineWorker));
    if (pathname === "/api/version") return Promise.resolve(Response.json({ version: "0.1.0" }));
    if (pathname === "/api/navigation/recovery") {
      return Promise.resolve(
        Response.json({ blocked: false, job_id: null, failed_at: null, summary: null }),
      );
    }
    if (pathname === "/api/tools") {
      return Promise.resolve(Response.json({ tools_dir: "/mnt/datasets/工具", items: [] }));
    }
    if (pathname === "/api/storage-roots") {
      return Promise.resolve(
        Response.json({
          items: [
            {
              name: "nas_platform",
              path: "/mnt/nas_platform",
              writable: true,
              effective_permission: "read_write",
              online: true,
              reason: null,
              checked_at: "2026-12-05T00:00:00Z",
            },
          ],
        }),
      );
    }
    return Promise.resolve(Response.json({}));
  };

  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl,
    history: createMemoryHistory({ initialEntries: ["/downloads?repo=org/model_x&type=model"] }),
  });
  await router.load();
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );

  expect(await screen.findByText("平台未启用 rdp-dl 工具清单")).toBeTruthy();
  const downloadCmdBox = screen.getByLabelText("终端下载命令");
  await waitFor(() => {
    expect(downloadCmdBox.textContent).toContain(
      "rdp-dl download org/model_x --type model -o '/mnt/nas_platform/模型权重/model_x'",
    );
  });
  expect(tokenRequested).toBe(false);
});
