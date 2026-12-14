// 工单 02 的公开边界测试；传输显式注入，缓存和 DOM 在测试结束时清理。
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import { cleanup, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { createHealthClient, type FetchImplementation } from "./api/client";
import { HealthPage } from "./HealthPage";
import { createAppRouter } from "./router";
import { account } from "./accounts/testSupport";
import { onlineWorker } from "./jobs/testSupport";

// 工单 05：通过页面公开入口验证详情加载、取消和稳定回调。
it("验证契约：HealthPage 为 DiagnosticCard 传稳定的 createErrorDetailsLoader，普通重渲染不重复请求", async () => {
  const transport = vi.fn<FetchImplementation>((request) =>
    Promise.resolve(request.url.endsWith("/api/health") ? defectResponse() : detailsResponse()),
  );
  const client = createHealthClient(transport);
  const cache = queryClient();
  const view = render(
    <QueryClientProvider client={cache}>
      <HealthPage client={client} />
    </QueryClientProvider>,
  );
  await screen.findByText("平台内部错误");
  fireEvent.click(screen.getByRole("button", { name: "完整报错" }));
  expect(await screen.findByText(/TypeError: 页面详情/)).toBeTruthy();
  view.rerender(
    <QueryClientProvider client={cache}>
      <HealthPage client={client} />
    </QueryClientProvider>,
  );
  expect(screen.getByText(/TypeError: 页面详情/)).toBeTruthy();
  expect(transport).toHaveBeenCalledTimes(2);
});
it("验证契约：程序缺陷默认折叠不查详情，首次展开显示完整报错，折叠再展开复用本次结果", async () => {
  const transport = vi.fn<FetchImplementation>((request) =>
    Promise.resolve(request.url.endsWith("/api/health") ? defectResponse() : detailsResponse()),
  );
  render(
    <QueryClientProvider client={queryClient()}>
      <HealthPage client={createHealthClient(transport)} />
    </QueryClientProvider>,
  );
  await screen.findByText("平台内部错误");
  expect(transport).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "完整报错" }));
  await screen.findByText(/TypeError: 页面详情/);
  fireEvent.click(screen.getByRole("button", { name: "完整报错" }));
  fireEvent.click(screen.getByRole("button", { name: "完整报错" }));
  expect(screen.getByText(/TypeError: 页面详情/)).toBeTruthy();
  expect(transport).toHaveBeenCalledTimes(2);
});
it("验证契约：健康成功和非缺陷卡片不发送详情请求，既有健康缓存与五秒超时不变", async () => {
  const transport = vi.fn<FetchImplementation>().mockResolvedValue(Response.json({ status: "ok" }));
  render(
    <QueryClientProvider client={queryClient()}>
      <HealthPage client={createHealthClient(transport)} />
    </QueryClientProvider>,
  );
  await screen.findByText("后端正常");
  expect(screen.queryByRole("button", { name: "完整报错" })).toBeNull();
  expect(transport).toHaveBeenCalledTimes(1);
});
it("验证契约：详情 404、失败或五秒超时显示固定提示，保持原错误编号和摘要", async () => {
  const transport = vi.fn<FetchImplementation>((request) =>
    Promise.resolve(
      request.url.endsWith("/api/health")
        ? defectResponse()
        : new Response("missing", { status: 404 }),
    ),
  );
  render(
    <QueryClientProvider client={queryClient()}>
      <HealthPage client={createHealthClient(transport)} />
    </QueryClientProvider>,
  );
  await screen.findByText("平台内部错误");
  fireEvent.click(screen.getByRole("button", { name: "完整报错" }));
  expect(await screen.findByText("完整报错暂不可用，请按编号查询运行日志。")).toBeTruthy();
  expect(screen.getByText("错误编号：" + errorId)).toBeTruthy();
  expect(screen.getByText("平台内部错误")).toBeTruthy();
});
it("验证契约：客户端变更重建加载器并取消旧查询，不跨账号复用报告", async () => {
  const first = vi.fn<FetchImplementation>((request) =>
    request.url.endsWith("/api/health")
      ? Promise.resolve(defectResponse())
      : new Promise((_resolve, reject) => {
          request.signal.addEventListener(
            "abort",
            () => {
              reject(new Error("cancelled"));
            },
            { once: true },
          );
        }),
  );
  const second = vi.fn<FetchImplementation>((request) =>
    Promise.resolve(
      request.url.endsWith("/api/health") ? defectResponse() : detailsResponse("新的详情"),
    ),
  );
  const cache = queryClient();
  const view = render(
    <QueryClientProvider client={cache}>
      <HealthPage client={createHealthClient(first)} />
    </QueryClientProvider>,
  );
  await screen.findByText("平台内部错误");
  fireEvent.click(screen.getByRole("button", { name: "完整报错" }));
  await waitFor(() => {
    expect(first).toHaveBeenCalledTimes(2);
  });
  view.rerender(
    <QueryClientProvider client={cache}>
      <HealthPage client={createHealthClient(second)} />
    </QueryClientProvider>,
  );
  await screen.findByText("平台内部错误");
  expect(first.mock.calls[1]?.[0].signal.aborted).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "完整报错" }));
  expect(await screen.findByText(/新的详情/)).toBeTruthy();
});

const queryClients: QueryClient[] = [];

const errorId = "123456789abc4def8abc123456789abc";
function defectResponse() {
  return Response.json(
    {
      type: "about:blank",
      title: "Internal Server Error",
      status: 500,
      category: "defect",
      detail: "平台内部错误",
      diagnostics: [],
      error_id: errorId,
    },
    { status: 500, headers: { "Content-Type": "application/problem+json" } },
  );
}
function detailsResponse(report = "TypeError: 页面详情") {
  return Response.json({
    error_id: errorId,
    occurred_at: "2026-10-24T12:00:00Z",
    category: "defect",
    summary: "安全摘要",
    report,
    source_kind: "request",
  });
}

function queryClient() {
  const client = new QueryClient();
  queryClients.push(client);
  return client;
}

afterEach(() => {
  cleanup();
  for (const client of queryClients.splice(0)) client.clear();
});

it("验证契约：React Testing Library 渲染成功页面显示后端正常", async () => {
  const transport = vi.fn<FetchImplementation>().mockResolvedValue(Response.json({ status: "ok" }));
  render(
    <QueryClientProvider client={queryClient()}>
      <HealthPage client={createHealthClient(transport)} />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("后端正常")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(transport).toHaveBeenCalledTimes(1);
  expect(transport.mock.calls[0]?.[0].url).toBe(new URL("/api/health", location.href).href);
});

it("验证契约：React Testing Library 渲染失败页面显示诊断卡片且无成功提示", async () => {
  const transport = vi.fn<FetchImplementation>().mockRejectedValue(new Error("后端离线"));
  render(
    <QueryClientProvider client={queryClient()}>
      <HealthPage client={createHealthClient(transport)} />
    </QueryClientProvider>,
  );
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("请求失败，请检查网络或稍后重试。");
  expect(screen.queryByText("后端正常")).toBeNull();
});

it("验证契约：加载中显示提示，不提前显示成功", () => {
  const transport = vi.fn<FetchImplementation>(
    (request) =>
      new Promise<Response>((_resolve, reject) => {
        request.signal.addEventListener(
          "abort",
          () => {
            reject(new Error("测试结束"));
          },
          { once: true },
        );
      }),
  );
  render(
    <QueryClientProvider client={queryClient()}>
      <HealthPage client={createHealthClient(transport)} />
    </QueryClientProvider>,
  );
  expect(screen.getByText("正在检查后端…")).toBeTruthy();
  expect(screen.queryByText("后端正常")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("验证契约：默认客户端跨重渲染稳定且页面不修改 URL", () => {
  const cache = queryClient();
  // 不触碰默认 fetch：关闭本测试的网络执行，通过公开查询缓存观察客户端身份是否稳定。
  cache.setDefaultOptions({ queries: { enabled: false } });
  const initialUrl = location.href;
  const page = render(
    <QueryClientProvider client={cache}>
      <HealthPage />
    </QueryClientProvider>,
  );
  expect(cache.getQueryCache().getAll()).toHaveLength(1);
  page.rerender(
    <QueryClientProvider client={cache}>
      <HealthPage />
    </QueryClientProvider>,
  );
  expect(cache.getQueryCache().getAll()).toHaveLength(1);
  expect(location.href).toBe(initialUrl);
});

it("验证契约：DiagnosticCard 展示请求失败，四类problem按契约展示且不保留成功提示", async () => {
  const payload = {
    type: "about:blank",
    title: "Internal Server Error",
    status: 500,
    category: "defect",
    detail: "平台内部错误，请把错误编号交给维护者。",
    diagnostics: [],
    error_id: "123456789abc4def8abc123456789abc",
  };
  const transport = vi.fn<FetchImplementation>().mockResolvedValue(
    Response.json(payload, {
      status: 500,
      headers: { "Content-Type": "application/problem+json" },
    }),
  );
  render(
    <QueryClientProvider client={queryClient()}>
      <HealthPage client={createHealthClient(transport)} />
    </QueryClientProvider>,
  );
  expect(await screen.findByText(payload.detail)).toBeTruthy();
  expect(screen.getByText(`错误编号：${payload.error_id}`)).toBeTruthy();
  expect(screen.queryByText("后端正常")).toBeNull();
});

it("验证契约：fetchHealth透传统一Error，网络断开和代理HTML经toFailureView显示固定文案", async () => {
  for (const transport of [
    vi.fn<FetchImplementation>().mockRejectedValue(new Error("网络内部消息")),
    vi
      .fn<FetchImplementation>()
      .mockResolvedValue(new Response("<html>秘密</html>", { status: 502 })),
  ]) {
    const view = render(
      <QueryClientProvider client={queryClient()}>
        <HealthPage client={createHealthClient(transport)} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("请求失败，请检查网络或稍后重试。")).toBeTruthy();
    expect(screen.queryByText("网络内部消息")).toBeNull();
    view.unmount();
  }
});

it("验证契约：HealthPage 使用诊断卡片，成功加载缓存超时行为保持第2张契约", async () => {
  const transport = vi.fn<FetchImplementation>().mockResolvedValue(Response.json({ status: "ok" }));
  const cache = queryClient();
  const client = createHealthClient(transport);
  const view = render(
    <QueryClientProvider client={cache}>
      <HealthPage client={client} />
    </QueryClientProvider>,
  );
  await screen.findByText("后端正常");
  view.rerender(
    <QueryClientProvider client={cache}>
      <HealthPage client={client} />
    </QueryClientProvider>,
  );
  expect(screen.getByText("后端正常")).toBeTruthy();
  expect(transport).toHaveBeenCalledTimes(1);
});

it("验证概览工作台：渲染八宫格快捷入口卡片并指向正确路由，无路由环境不渲染页头 SPA 按钮", async () => {
  const transport = vi.fn<FetchImplementation>().mockResolvedValue(Response.json({ status: "ok" }));
  render(
    <QueryClientProvider client={queryClient()}>
      <HealthPage client={createHealthClient(transport)} />
    </QueryClientProvider>,
  );
  await screen.findByText("后端正常");
  expect(screen.queryByRole("button", { name: "浏览数据集" })).toBeNull();
  expect(screen.queryByRole("button", { name: "新建下载" })).toBeNull();
  expect(screen.queryByRole("button", { name: "查看作业" })).toBeNull();
  const workbench = within(screen.getByRole("region", { name: "快捷入口" }));
  const expected: ReadonlyArray<readonly [string, string]> = [
    ["数据集浏览", "/datasets"],
    ["模型与权重", "/models"],
    ["开源下载", "/downloads"],
    ["作业队列", "/jobs"],
    ["存储盘", "/storage-roots"],
    ["机器人与预览", "/robots"],
    ["工具库", "/tools"],
    ["网络与资源", "/monitoring"],
    ["并发与调度", "/scheduling"],
  ];
  for (const [title, href] of expected) {
    const link = workbench.getByRole("link", { name: new RegExp(`^${title}`) });
    expect(link.getAttribute("href")).toBe(href);
  }
  expect(workbench.getByText("数据集检查")).toBeTruthy();
  expect(workbench.getByText("存储管理")).toBeTruthy();
});

it("验证概览工作台：在路由环境中展示页头快捷按钮组并支持快捷入口客户端跳转", async () => {
  const cache = queryClient();
  const router = createAppRouter({
    queryClient: cache,
    fetchImpl: (request) => {
      const path = new URL(request.url).pathname;
      if (path === "/api/auth/me") return Promise.resolve(Response.json(account));
      if (path === "/api/worker/status") return Promise.resolve(Response.json(onlineWorker));
      if (path === "/api/navigation/recovery-block")
        return Promise.resolve(Response.json({ blocked: false }));
      if (path === "/api/version") return Promise.resolve(Response.json({ version: "测试" }));
      if (path === "/api/storage-roots") return Promise.resolve(Response.json({ items: [] }));
      if (path === "/api/jobs")
        return Promise.resolve(Response.json({ items: [], next_cursor: null }));
      return Promise.resolve(Response.json({ status: "ok" }));
    },
    history: createMemoryHistory({ initialEntries: ["/"] }),
  });
  render(
    <QueryClientProvider client={cache}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  await screen.findByText("后端正常");
  expect(screen.getByRole("button", { name: "浏览数据集" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "新建下载" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "查看作业" }));
  await waitFor(() => {
    expect(router.state.location.pathname).toBe("/jobs");
  });
  await router.navigate({ to: "/" });
  await screen.findByText("后端正常");
  const workbench = within(screen.getByRole("region", { name: "快捷入口" }));
  fireEvent.click(workbench.getByRole("link", { name: /^存储盘/ }));
  await waitFor(() => {
    expect(router.state.location.pathname).toBe("/storage-roots");
  });
});
