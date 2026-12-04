// 下载页面使用真实内存 Router 和注入传输，不访问网络或存储根。
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { createAppRouter } from "../router";
import { account } from "../accounts/testSupport";
import { completedJob, onlineWorker } from "../jobs/testSupport";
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
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function mount(path: string, fetchImpl: FetchImplementation) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    history: createMemoryHistory({ initialEntries: [path] }),
    fetchImpl,
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return {
    router,
    close: () => {
      view.unmount();
      queryClient.clear();
      router.history.destroy();
    },
  };
}

const preview = {
  commit: "a".repeat(40),
  created_at: "2026-11-01T00:00:00Z",
  file_count: 10,
  sufficient: true,
  dataset: {
    episodes: 3,
    frames: 42,
    fps: 30,
    robot_type: "robot",
    codebase_version: "v2.1",
    cameras: ["front", "side"],
  },
  capacity: {
    selected_bytes: 1000,
    complete_bytes: 100,
    remaining_bytes: 900,
    available_bytes: 5000,
    reserve_bytes: 1000,
  },
};
function transport(request: Request): Promise<Response> {
  const path = new URL(request.url).pathname;
  if (path === "/api/auth/me")
    return Promise.resolve(Response.json({ ...account, role: "member" }));
  if (path === "/api/worker/status") return Promise.resolve(Response.json(onlineWorker));
  if (path === "/api/storage-roots")
    return Promise.resolve(
      Response.json({
        items: [
          {
            name: "read",
            writable: false,
            online: true,
            reason: null,
            path: "/test/read",
            checked_at: preview.created_at,
          },
          {
            name: "write",
            writable: true,
            online: true,
            reason: null,
            path: "/test/write",
            checked_at: preview.created_at,
          },
        ],
        checked_at: preview.created_at,
      }),
    );
  if (path === "/api/jobs/download-staging/live")
    return Promise.resolve(
      Response.json({
        created_at: preview.created_at,
        items: [
          {
            storage_root: "write",
            repo_type: "dataset",
            repo_id: "org/repo",
            commit_prefix: "bbbbbbbbbbbb",
            size_bytes: 123,
            modified_at: preview.created_at,
            in_use: true,
          },
        ],
      }),
    );
  if (path === "/api/jobs/42/download-preview") return Promise.resolve(Response.json(preview));
  if (path === "/api/jobs/42")
    return Promise.resolve(
      Response.json({ ...completedJob, job_id: "42", type_name: "download_preview" }),
    );
  return Promise.resolve(Response.json({}));
}

it("表单默认隐藏高级参数，展开后显示默认值和范围", async () => {
  let sent: unknown = null;
  let download: unknown = null;
  let attempts = 0;
  const view = mount("/downloads", async (request) => {
    if (
      new URL(request.url).pathname === "/api/jobs/download-preview" &&
      request.method === "POST"
    ) {
      sent = await request.json();
      attempts += 1;
      if (attempts === 1)
        return Response.json(
          {
            type: "about:blank",
            title: "Unprocessable Entity",
            status: 422,
            detail: "请求参数不符合要求，请查看诊断。",
            category: "input",
            error_id: "00000000000040008000000000000000",
            diagnostics: [
              {
                level: "error",
                category: "input",
                stage: "请求校验",
                source: "平台",
                objects: [{ key: "field", value: "body.max_connection_per_server" }],
                rule: "请求字段必须满足接口声明",
                actual: "字段缺失或格式不符合要求（原值不回显）",
                expected: "符合接口声明的类型和约束",
                consequence: "请求被拒绝，操作未执行",
                next_step: "对照接口字段定义修正后重试",
                error_chain: [],
              },
            ],
          },
          { status: 422, headers: { "Content-Type": "application/problem+json" } },
        );
      return Response.json(
        { ...completedJob, job_id: "42", type_name: "download_preview" },
        { status: 201 },
      );
    }
    if (new URL(request.url).pathname === "/api/jobs/download" && request.method === "POST") {
      download = await request.json();
      return Response.json(
        { ...completedJob, job_id: "43", type_name: "download" },
        { status: 201 },
      );
    }
    return transport(request);
  });
  try {
    expect(await screen.findByRole("heading", { name: "下载" })).toBeTruthy();
    expect(screen.queryByLabelText("同时下几个文件")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "高级参数" }));
    expect(screen.getByLabelText("同时下几个文件")).toHaveProperty("value", "4");
    expect(screen.getByLabelText("每服务器连接数")).toHaveProperty("value", "4");
    expect(screen.getByLabelText("每文件分段数")).toHaveProperty("value", "4");
    expect(screen.getByLabelText("最小分段大小（MiB）")).toHaveProperty("value", "20");
    expect(screen.getByLabelText("重试次数")).toHaveProperty("value", "5");
    expect(screen.getByLabelText("重试间隔（秒）")).toHaveProperty("value", "10");
    expect(screen.getAllByText(/1–16/).length).toBe(3);
    expect(screen.getByText(/1–1024 MiB/)).toBeTruthy();
    expect(screen.getByText(/1–20/)).toBeTruthy();
    expect(screen.getByText(/0–600 秒/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "高级参数" }));
    fireEvent.change(screen.getByLabelText("仓库编号"), { target: { value: "lerobot/pusht" } });
    // 存储根加载后已自动默认选中首个在线可写根 write。
    await waitFor(() => {
      expect(screen.getAllByText("write").length).toBeGreaterThanOrEqual(2);
    });
    fireEvent.click(screen.getByRole("button", { name: "预览" }));
    expect(
      await screen.findByText("字段缺失或格式不符合要求（原值不回显）", {
        selector: ".ant-form-item-explain-error",
      }),
    ).toBeTruthy();
    fireEvent.change(screen.getByLabelText("每服务器连接数"), { target: { value: "5" } });
    fireEvent.change(screen.getByLabelText("总限速（MiB/s）"), { target: { value: "2.5" } });
    fireEvent.click(screen.getByRole("button", { name: "预览" }));
    await waitFor(() => {
      expect(attempts).toBe(2);
      expect(sent).toMatchObject({
        repo_id: "lerobot/pusht",
        storage_root: "write",
        min_split_size_bytes: 20971520,
        max_concurrent_downloads: 4,
        max_overall_download_limit_bytes_per_s: Math.round(2.5 * 1024 * 1024),
      });
    });
    expect(await screen.findByText(/aaaaaaaaaaaaaaaa/)).toBeTruthy();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "确认下载" })).toHaveProperty("disabled", false);
    });
    fireEvent.click(screen.getByRole("button", { name: "确认下载" }));
    await waitFor(() => {
      expect(download).toEqual(sent);
    });
  } finally {
    view.close();
  }
});

it("预览展示版本、数据集元数据和容量快照", async () => {
  const view = mount('/downloads?preview_job_id="42"', transport);
  try {
    expect(await screen.findByText(/aaaaaaaaaaaaaaaa/)).toBeTruthy();
    expect(screen.getByText(/episode：3/)).toBeTruthy();
    expect(screen.getByText(/帧数：42/)).toBeTruthy();
    expect(screen.getByText(/FPS：30/)).toBeTruthy();
    expect(screen.getByText("100.00 B")).toBeTruthy();
    expect(screen.getByText("900.00 B")).toBeTruthy();
    expect(screen.getByText("5.00 KB")).toBeTruthy();
    expect(screen.getByText("front")).toBeTruthy();
    // 暂存列表直接走同步接口展示，刷新不经异步扫描作业并保留预览 search。
    fireEvent.click(screen.getByRole("button", { name: "刷新暂存列表" }));
    expect(await screen.findByText("org/repo")).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: "大小" })).toBeTruthy();
    expect(screen.getByText("123.00 B")).toBeTruthy();
    expect(screen.getByText("bbbbbbbbbbbb")).toBeTruthy();
    expect(screen.getByText("使用中")).toBeTruthy();
    expect(screen.getByText(/生成时间/)).toBeTruthy();
    expect(view.router.state.location.search.preview_job_id).toBe("42");
  } finally {
    view.close();
  }
});

it("真实 Router 解析 preview_job_id 并按编号读取预览", async () => {
  const requests: string[] = [];
  const view = mount('/downloads?preview_job_id="42"', (request) => {
    requests.push(new URL(request.url).pathname);
    return transport(request);
  });
  try {
    expect(await screen.findByText(/aaaaaaaaaaaaaaaa/)).toBeTruthy();
    expect(requests).toContain("/api/jobs/42/download-preview");
    expect(view.router.state.location.pathname).toBe("/downloads");
  } finally {
    view.close();
  }
});

it("管理员删除暂存前必须确认，取消不发送请求，使用中目录不能删除", async () => {
  // 删除行为必须以实际 worker 作业返回为准，不能乐观删除快照行。
  const deletes: unknown[] = [];
  const view = mount('/downloads?staging_job_id="43"', async (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/auth/me") return Response.json({ ...account, role: "administrator" });
    if (path === "/api/jobs/43/download-staging" || path === "/api/jobs/download-staging/live")
      return Response.json({
        created_at: preview.created_at,
        items: [
          {
            storage_root: "write",
            repo_type: "dataset",
            repo_id: "org/busy",
            commit_prefix: "aaaaaaaaaaaa",
            size_bytes: 9,
            modified_at: preview.created_at,
            in_use: true,
          },
          {
            storage_root: "write",
            repo_type: "dataset",
            repo_id: "org/free",
            commit_prefix: "bbbbbbbbbbbb",
            size_bytes: 123,
            modified_at: preview.created_at,
            in_use: false,
          },
        ],
      });
    if (path === "/api/jobs/download-staging-delete" && request.method === "POST") {
      deletes.push(await request.json());
      return Response.json(
        { ...completedJob, job_id: "44", type_name: "download_staging_delete" },
        { status: 201 },
      );
    }
    return transport(request);
  });
  try {
    expect(await screen.findByText("org/free")).toBeTruthy();
    expect(screen.getByRole("button", { name: "删除 org/busy" })).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByRole("button", { name: "删除 org/free" }));
    expect(await screen.findByText("确认删除暂存目录？")).toBeTruthy();
    expect(deletes).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "取消删除" }));
    expect(deletes).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "删除 org/free" }));
    fireEvent.click(await screen.findByRole("button", { name: "确认删除" }));
    await waitFor(() => {
      expect(deletes).toEqual([
        {
          storage_root: "write",
          repo_type: "dataset",
          repo_id: "org/free",
          commit_prefix: "bbbbbbbbbbbb",
        },
      ]);
    });
    expect(await screen.findByText("已提交清理作业，目录是否删除以作业结果为准。")).toBeTruthy();
    expect(screen.getByText("org/free")).toBeTruthy();
    expect(screen.getByRole("link", { name: "查看清理作业 #44" }).getAttribute("href")).toBe(
      "/jobs/44",
    );
  } finally {
    view.close();
  }
  // 成员可查看快照，但页面不暴露删除入口；服务端仍独立鉴权。
  const member = mount('/downloads?staging_job_id="43"', transport);
  try {
    expect(await screen.findByText("org/repo")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "删除 org/repo" })).toBeNull();
  } finally {
    member.close();
  }
});

it("成功的数据集下载可入库，预览的名字和同根位置可改，确认后进入写入作业", async () => {
  // 验收 5：通过真实路由和请求边界检查入库入口、worker 预览和重新预览后的确认。
  const sent: unknown[] = [];
  const download = {
    ...completedJob,
    job_id: "50",
    type_name: "download",
    display_name: "下载",
    parameters: { repo_type: "dataset", repo_id: "org/repo", storage_root: "write" },
  };
  function staticResponse(path: string): Response | null {
    if (path === "/api/jobs/50") return Response.json(download);
    if (path.endsWith("/log"))
      return Response.json({ tail: { status: "cleared", lines: [], truncated: false } });
    if (path === "/api/jobs/50/download-adjustment")
      return Response.json({
        requested_version: 0,
        applied_version: 0,
        requested: { max_concurrent_downloads: 4, max_overall_download_limit_bytes_per_s: 0 },
        effective: { max_concurrent_downloads: 4, max_overall_download_limit_bytes_per_s: 0 },
        speed_bytes_per_s: 0,
        total_files: 2,
        completed_files: 2,
        failed_files: 0,
        skipped_files: 0,
      });
    return null;
  }
  const view = mount("/jobs/50", async (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/jobs/50/download-ingest-preview" && request.method === "POST") {
      sent.push(await request.json());
      return Response.json(
        { ...completedJob, job_id: "82", type_name: "download_ingest_preview" },
        { status: 201 },
      );
    }
    if (path === "/api/jobs/82")
      return Response.json({ ...completedJob, job_id: "82", type_name: "download_ingest_preview" });
    if (path === "/api/jobs/82/download-ingest-preview")
      return Response.json({
        preview_job_id: "82",
        parameters: {
          download_job_id: 50,
          dataset_name: sent.length > 1 ? "入库样本" : "repo",
          target_subdir: sent.length > 1 ? "正式/样本" : "下载/org/repo@aaaaaaaaaaaa",
          format_entries: [{ format: "lerobot", version: "3.0" }],
        },
        fields: { 数据集标识: "org/repo", FPS: "30", 类型与组成: "" },
        checks: ["清单文件齐全且大小一致"],
        notices: ["部分下载：排除了视频"],
        format_entry_options: [{ format: "lerobot", version: "3.0" }],
      });
    if (path === "/api/jobs/download-ingest")
      return Response.json(
        { ...completedJob, job_id: "83", type_name: "download_ingest_apply" },
        { status: 201 },
      );
    if (path === "/api/jobs/83")
      return Response.json({ ...completedJob, job_id: "83", type_name: "download_ingest_apply" });
    return staticResponse(path) ?? transport(request);
  });
  try {
    fireEvent.click(await screen.findByRole("button", { name: "入库" }));
    expect(await screen.findByRole("dialog", { name: "下载数据集入库" })).toBeTruthy();
    expect(sent).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "仅预览检查" }));
    expect(await screen.findByText("清单文件齐全且大小一致")).toBeTruthy();
    expect(screen.getByText("部分下载：排除了视频")).toBeTruthy();
    const name = screen.getByLabelText("入库数据集名");
    const location = screen.getByLabelText("入库存放位置");
    expect(name).toHaveProperty("value", "repo");
    expect(location).toHaveProperty("value", "下载/org/repo@aaaaaaaaaaaa");
    fireEvent.change(name, { target: { value: "入库样本" } });
    fireEvent.change(location, { target: { value: "正式/样本" } });
    expect(screen.getByRole("button", { name: "确认入库" })).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByRole("button", { name: "仅预览检查" }));
    await waitFor(() => {
      expect(sent).toHaveLength(2);
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "确认入库" })).toHaveProperty("disabled", false);
    });
    fireEvent.click(screen.getByRole("button", { name: "确认入库" }));
    await waitFor(() => {
      expect(view.router.state.location.pathname).toBe("/jobs/83");
    });
    expect(sent[0]).toMatchObject({ auto_apply: false });
    expect(sent[1]).toMatchObject({
      dataset_name: "入库样本",
      target_subdir: "正式/样本",
      auto_apply: false,
    });
  } finally {
    view.close();
  }
});

it("转换暂存隐藏失败与不通过项的入库按钮，弹窗点开不强跑预览且可取消关闭", async () => {
  // 验证契约：仅待检查/待确认显示检查并入库；打开 Modal 不自动发预览，修改名称/位置后一次预览即可确认。
  const sent: unknown[] = [];
  const fetchImpl: FetchImplementation = async (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/conversions/staging")
      return Response.json({
        items: [
          {
            job_id: "60",
            input_dataset: "输入_mcap",
            tool: "mcap2lerobot",
            output_format: "v3.0",
            size_bytes: 1000,
            check: { result: "有警告", warning_count: 1, layers: [] },
            status: "待确认",
            in_use: false,
            deleted: false,
          },
          {
            job_id: "61",
            input_dataset: "损坏样本",
            tool: "mcap2lerobot",
            output_format: "v3.0",
            size_bytes: 500,
            check: { result: "不通过", warning_count: 0, layers: [] },
            status: "不通过",
            in_use: false,
            deleted: false,
          },
          {
            job_id: "62",
            input_dataset: "失败样本",
            tool: "mcap2lerobot",
            output_format: "v3.0",
            size_bytes: null,
            check: null,
            status: "失败",
            in_use: false,
            deleted: false,
          },
        ],
        next_before: null,
      });
    if (path === "/api/jobs/60/conversion-ingest-preview") {
      sent.push(await request.json());
      return Response.json(
        { ...completedJob, job_id: "80", type_name: "conversion_ingest_preview" },
        { status: 201 },
      );
    }
    if (path === "/api/jobs/80") return Response.json({ ...completedJob, job_id: "80" });
    if (path === "/api/jobs/80/conversion-ingest-preview")
      return Response.json({
        preview_job_id: "80",
        parameters: {
          conversion_job_id: 60,
          dataset_name: "人工名字",
          target_subdir: "转换/人工位置",
          format_entries: [{ format: "lerobot", version: "3.0" }],
        },
        fields: { FPS: "30" },
        checks: ["四层检查完成"],
        notices: [],
        check: { result: "有警告", warning_count: 1, layers: [] },
        format_entry_options: [{ format: "lerobot", version: "3.0" }],
      });
    return transport(request);
  };
  const page = mount("/conversions", fetchImpl);
  try {
    expect(await screen.findByText("有警告")).toBeTruthy();
    expect(screen.getByText("损坏样本")).toBeTruthy();
    expect(screen.getByText("失败样本")).toBeTruthy();
    expect(screen.getAllByRole("button", { name: "检查并入库" })).toHaveLength(1);
    expect(screen.getByRole("columnheader", { name: "大小" })).toBeTruthy();
    expect(screen.getByText("1.00 KB")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "检查并入库" }));
    expect(await screen.findByRole("dialog", { name: "转换检查并入库 #60" })).toBeTruthy();
    expect(sent).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(sent).toHaveLength(0);

    fireEvent.click(screen.getByRole("button", { name: "检查并入库" }));
    expect(await screen.findByRole("dialog", { name: "转换检查并入库 #60" })).toBeTruthy();
    fireEvent.change(screen.getByLabelText("入库数据集名"), { target: { value: "人工名字" } });
    fireEvent.change(screen.getByLabelText("入库存放位置"), { target: { value: "转换/人工位置" } });
    fireEvent.click(screen.getByRole("button", { name: "仅预览检查" }));
    await screen.findByText("四层检查完成");
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({
      dataset_name: "人工名字",
      target_subdir: "转换/人工位置",
      auto_apply: false,
    });
    expect(screen.getByRole("button", { name: "确认入库" })).toHaveProperty("disabled", false);
  } finally {
    page.close();
  }
});

it("入库弹窗一键检查并入库提交 auto_apply: true，等待写入作业完成后刷新列表或跳转", async () => {
  // 验证契约：一键检查并入库传递 auto_apply: true，跟踪后继 apply 作业至完成；暂存页刷新并收起弹窗，详情页跳转新作业。
  const conversionBodies: unknown[] = [];
  let applied = false;
  let applyPolls = 0;
  const stagingPage = mount("/conversions", async (request) => {
    const url = new URL(request.url);
    const path = url.pathname;
    if (path === "/api/conversions/staging") {
      return Response.json({
        items: [
          {
            job_id: "60",
            input_dataset: "输入_mcap",
            tool: "mcap2lerobot",
            output_format: "v3.0",
            size_bytes: 1000,
            check: { result: "通过", warning_count: 0, layers: [] },
            status: applied ? "已入库" : "待确认",
            in_use: false,
            deleted: false,
          },
        ],
        next_before: null,
      });
    }
    if (path === "/api/jobs/60/conversion-ingest-preview" && request.method === "POST") {
      conversionBodies.push(await request.json());
      return Response.json(
        { ...completedJob, job_id: "80", type_name: "conversion_ingest_preview" },
        { status: 201 },
      );
    }
    if (path === "/api/jobs/80") {
      return Response.json({
        ...completedJob,
        job_id: "80",
        type_name: "conversion_ingest_preview",
      });
    }
    if (path === "/api/jobs" && url.searchParams.get("type_name") === "conversion_ingest_apply") {
      return Response.json({
        items: [
          {
            ...completedJob,
            job_id: "81",
            type_name: "conversion_ingest_apply",
            state: "running",
            summary: null,
            parameters: { preview_job_id: 80 },
          },
        ],
        next_cursor: null,
      });
    }
    if (path === "/api/jobs/81") {
      applyPolls += 1;
      applied = true;
      return Response.json({
        ...completedJob,
        job_id: "81",
        type_name: "conversion_ingest_apply",
        parameters: { preview_job_id: 80 },
      });
    }
    return transport(request);
  });
  try {
    fireEvent.click(await screen.findByRole("button", { name: "检查并入库" }));
    fireEvent.change(await screen.findByLabelText("入库数据集名"), {
      target: { value: "一键数据集" },
    });
    fireEvent.change(screen.getByLabelText("入库存放位置"), {
      target: { value: "转换/一键数据集" },
    });
    fireEvent.click(screen.getByRole("button", { name: "一键检查并入库" }));
    await waitFor(() => {
      expect(conversionBodies).toEqual([
        {
          dataset_name: "一键数据集",
          target_subdir: "转换/一键数据集",
          format_entries: null,
          auto_apply: true,
        },
      ]);
    });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(applyPolls).toBeGreaterThan(0);
    expect(await screen.findByText("已入库")).toBeTruthy();
    expect(screen.getByText("转换 #60 已自动入库（作业 #81）")).toBeTruthy();
    expect(screen.getByRole("link", { name: "前往数据集" }).getAttribute("href")).toContain(
      encodeURIComponent("一键数据集"),
    );
  } finally {
    stagingPage.close();
  }

  const downloadBodies: unknown[] = [];
  const detailPage = mount("/jobs/50", async (request) => {
    const url = new URL(request.url);
    const path = url.pathname;
    if (path === "/api/jobs/50") {
      return Response.json({
        ...completedJob,
        job_id: "50",
        type_name: "download",
        display_name: "下载",
        parameters: { repo_type: "dataset", repo_id: "org/repo", storage_root: "write" },
      });
    }
    if (path.endsWith("/log")) {
      return Response.json({ tail: { status: "cleared", lines: [], truncated: false } });
    }
    if (path === "/api/jobs/50/download-adjustment") {
      return Response.json({
        requested_version: 0,
        applied_version: 0,
        requested: { max_concurrent_downloads: 4, max_overall_download_limit_bytes_per_s: 0 },
        effective: { max_concurrent_downloads: 4, max_overall_download_limit_bytes_per_s: 0 },
        speed_bytes_per_s: 0,
        total_files: 2,
        completed_files: 2,
        failed_files: 0,
        skipped_files: 0,
      });
    }
    if (path === "/api/jobs/50/download-ingest-preview" && request.method === "POST") {
      downloadBodies.push(await request.json());
      return Response.json(
        { ...completedJob, job_id: "82", type_name: "download_ingest_preview" },
        { status: 201 },
      );
    }
    if (path === "/api/jobs/82") {
      return Response.json({
        ...completedJob,
        job_id: "82",
        type_name: "download_ingest_preview",
      });
    }
    if (path === "/api/jobs" && url.searchParams.get("type_name") === "download_ingest_apply") {
      return Response.json({
        items: [
          {
            ...completedJob,
            job_id: "83",
            type_name: "download_ingest_apply",
            parameters: { preview_job_id: 82 },
          },
        ],
        next_cursor: null,
      });
    }
    if (path === "/api/jobs/83") {
      return Response.json({
        ...completedJob,
        job_id: "83",
        type_name: "download_ingest_apply",
      });
    }
    return transport(request);
  });
  try {
    fireEvent.click(await screen.findByRole("button", { name: "入库" }));
    expect(await screen.findByRole("dialog", { name: "下载数据集入库" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(downloadBodies).toHaveLength(0);

    fireEvent.click(screen.getByRole("button", { name: "入库" }));
    fireEvent.click(await screen.findByRole("button", { name: "一键检查并入库" }));
    await waitFor(() => {
      expect(detailPage.router.state.location.pathname).toBe("/jobs/83");
    });
    expect(downloadBodies[0]).toMatchObject({ dataset_name: "repo", auto_apply: true });
  } finally {
    detailPage.close();
  }
});

it("数据集下载勾选自动入库时提交 auto_ingest: true", async () => {
  let downloadBody: unknown = null;
  const page = mount("/downloads", async (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/jobs/download-preview" && request.method === "POST") {
      return Response.json(
        { ...completedJob, job_id: "42", type_name: "download_preview" },
        { status: 201 },
      );
    }
    if (path === "/api/jobs/download" && request.method === "POST") {
      downloadBody = await request.json();
      return Response.json(
        { ...completedJob, job_id: "90", type_name: "download" },
        { status: 201 },
      );
    }
    return transport(request);
  });
  try {
    fireEvent.change(await screen.findByLabelText("仓库编号"), { target: { value: "org/repo" } });
    await waitFor(() => {
      expect(screen.getAllByText("write").length).toBeGreaterThanOrEqual(2);
    });
    fireEvent.click(screen.getByLabelText("下载完成后自动入库（无路径冲突时）"));
    fireEvent.click(screen.getByRole("button", { name: "预览" }));
    expect(await screen.findByText(/aaaaaaaaaaaaaaaa/)).toBeTruthy();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "确认下载" })).toHaveProperty("disabled", false);
    });
    fireEvent.click(screen.getByRole("button", { name: "确认下载" }));
    await waitFor(() => {
      expect(downloadBody).not.toBeNull();
    });
    expect(downloadBody).toMatchObject({
      repo_type: "dataset",
      repo_id: "org/repo",
      storage_root: "write",
      auto_ingest: true,
    });
  } finally {
    page.close();
  }
});

it("仓库编号粘贴 Hugging Face 或 hf-mirror 链接时自动剥离前缀并同步仓库类型", async () => {
  // 验证契约：粘贴/输入完整 URL 自动填入 org/repo，含 /models/ 或 /datasets/ 时同步切换 repo_type。
  const page = mount("/downloads", transport);
  try {
    const repoInput = await screen.findByLabelText<HTMLInputElement>("仓库编号");
    fireEvent.change(repoInput, {
      target: { value: "https://hf-mirror.com/models/Qwen/Qwen2.5-7B/tree/main" },
    });
    await waitFor(() => {
      expect(repoInput.value).toBe("Qwen/Qwen2.5-7B");
    });
    expect(await screen.findByLabelText("子目录")).toBeTruthy();

    fireEvent.change(repoInput, {
      target: { value: "https://huggingface.co/datasets/lerobot/aloha" },
    });
    await waitFor(() => {
      expect(repoInput.value).toBe("lerobot/aloha");
    });
    expect(screen.queryByLabelText("子目录")).toBeNull();
  } finally {
    page.close();
  }
});

it("切换仓库或粘贴新链接时清空旧预览相机排除项，并支持重置参数与非法参数恢复", async () => {
  // 验证契约（P1-5）：前次预览取消勾选相机后，改填或粘贴新仓库再确认下载不会携带旧仓库 exclude_cameras。
  const downloads: unknown[] = [];
  const page = mount("/downloads", async (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/jobs/download-preview" && request.method === "POST") {
      return Response.json(
        { ...completedJob, job_id: "42", type_name: "download_preview" },
        { status: 201 },
      );
    }
    if (path === "/api/jobs/download" && request.method === "POST") {
      downloads.push(await request.json());
      return Response.json(
        { ...completedJob, job_id: "91", type_name: "download" },
        { status: 201 },
      );
    }
    return transport(request);
  });
  try {
    const main = within(await screen.findByRole("main"));
    expect(
      (await main.findByRole("link", { name: "查看下载作业" })).getAttribute("href"),
    ).toContain("type_name=download");
    expect(main.getByRole("link", { name: "转换暂存" }).getAttribute("href")).toBe("/conversions");

    fireEvent.change(screen.getByLabelText("仓库编号"), { target: { value: "lerobot/pusht" } });
    await waitFor(() => {
      expect(screen.getAllByText("write").length).toBeGreaterThanOrEqual(2);
    });
    fireEvent.click(screen.getByRole("button", { name: "预览" }));
    const frontCheckbox = await screen.findByRole("checkbox", { name: "front" });
    fireEvent.click(frontCheckbox);

    // 预览导航后重新获取当前挂载表单输入框，粘贴另一个数据集链接后直接点确认下载，不应残留 exclude_cameras: ["front"]。
    const activeRepoInput = screen.getByLabelText<HTMLInputElement>("仓库编号");
    fireEvent.paste(activeRepoInput, {
      clipboardData: { getData: () => "https://huggingface.co/datasets/lerobot/aloha" },
    });
    await waitFor(() => {
      expect(activeRepoInput.value).toBe("lerobot/aloha");
    });
    expect(screen.queryByRole("checkbox", { name: "front" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "确认下载" }));
    await waitFor(() => {
      expect(downloads).toHaveLength(1);
    });
    expect(downloads[0]).toMatchObject({
      repo_id: "lerobot/aloha",
      exclude_cameras: [],
    });
  } finally {
    page.close();
  }

  const resetPage = mount("/downloads", transport);
  try {
    const repoField = await screen.findByLabelText<HTMLInputElement>("仓库编号");
    await waitFor(() => {
      expect(screen.getAllByText("write").length).toBeGreaterThanOrEqual(2);
    });
    fireEvent.change(repoField, { target: { value: "custom/repo" } });
    fireEvent.change(screen.getByLabelText("版本"), { target: { value: "v1.0" } });
    fireEvent.click(screen.getByRole("button", { name: "重置参数" }));
    expect(screen.getByLabelText<HTMLInputElement>("仓库编号").value).toBe("");
    expect(screen.getByLabelText<HTMLInputElement>("版本").value).toBe("main");
    expect(screen.getAllByText("write").length).toBeGreaterThanOrEqual(2);
  } finally {
    resetPage.close();
  }

  const invalid = mount("/downloads?preview_job_id=bad", transport);
  try {
    expect(await screen.findByText("下载页面参数不合法")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "重置页面参数" }));
    expect(await screen.findByRole("heading", { name: "下载" })).toBeTruthy();
    expect(invalid.router.state.location.search).toEqual({});
  } finally {
    invalid.close();
  }
});

it("暂存区单行提交删除后不锁死其余空闲行，且每行提供关联作业入口", async () => {
  // 验证契约（P1-5）：按行记录已提交清理状态，删除第一行后第二行仍可继续删除；所有行可跳下载作业列表。
  const deletes: unknown[] = [];
  let nextDeleteId = 44;
  const view = mount("/downloads", async (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/auth/me") return Response.json({ ...account, role: "administrator" });
    if (path === "/api/jobs/download-staging/live") {
      return Response.json({
        created_at: preview.created_at,
        items: [
          {
            storage_root: "write",
            repo_type: "dataset",
            repo_id: "org/free-a",
            commit_prefix: "aaaaaaaaaaaa",
            size_bytes: 100,
            modified_at: preview.created_at,
            in_use: false,
          },
          {
            storage_root: "write",
            repo_type: "dataset",
            repo_id: "org/free-b",
            commit_prefix: "bbbbbbbbbbbb",
            size_bytes: 200,
            modified_at: preview.created_at,
            in_use: false,
          },
        ],
      });
    }
    if (path === "/api/jobs/download-staging-delete" && request.method === "POST") {
      deletes.push(await request.json());
      const id = String(nextDeleteId++);
      return Response.json(
        { ...completedJob, job_id: id, type_name: "download_staging_delete" },
        { status: 201 },
      );
    }
    return transport(request);
  });
  try {
    expect(await screen.findByText("org/free-a")).toBeTruthy();
    const jobLinks = screen.getAllByRole("link", { name: "关联作业" });
    expect(jobLinks).toHaveLength(2);
    expect(jobLinks[0]?.getAttribute("href")).toContain("type_name=download");
    expect(jobLinks[0]?.getAttribute("href")).toContain(encodeURIComponent("org/free-a"));

    fireEvent.click(screen.getByRole("button", { name: "删除 org/free-a" }));
    fireEvent.click(await screen.findByRole("button", { name: "确认删除" }));
    expect(await screen.findByRole("link", { name: "查看清理作业 #44" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "删除 org/free-a" })).toHaveProperty(
      "disabled",
      true,
    );
    expect(screen.getByRole("button", { name: "删除 org/free-b" })).toHaveProperty(
      "disabled",
      false,
    );

    fireEvent.click(screen.getByRole("button", { name: "删除 org/free-b" }));
    fireEvent.click(await screen.findByRole("button", { name: "确认删除" }));
    expect(await screen.findByRole("link", { name: "查看清理作业 #45" })).toBeTruthy();
    expect(deletes).toHaveLength(2);
  } finally {
    view.close();
  }
});
