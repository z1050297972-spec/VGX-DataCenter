// 工单 02 的公开边界测试；传输显式注入，缓存和 DOM 在测试结束时清理。
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { account } from "./accounts/testSupport";

beforeEach(() => {
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
});
afterEach(cleanup);

it("验证契约：代码式路由树在登录后将 / 映射到健康页面", async () => {
  const { router: applicationRouter, createAppRouter } = await import("./router");
  const originalHistory = applicationRouter.history;
  const originalState = applicationRouter.state;
  // 独立工厂同时隔离路由、传输和查询缓存，不能复用闭包绑定到另一实例的路由树。
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl: (request) =>
      Promise.resolve(
        Response.json(
          new URL(request.url).pathname === "/api/auth/me" ? account : { status: "ok" },
        ),
      ),
    history: createMemoryHistory({ initialEntries: ["/"] }),
  });
  try {
    await router.load();
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("后端正常")).toBeTruthy();
    expect(router.state.location.pathname).toBe("/");
  } finally {
    cleanup();
    queryClient.clear();
  }
  expect(applicationRouter.history).toBe(originalHistory);
  expect(applicationRouter.state).toBe(originalState);
  expect(router.options.defaultPreload).toBe("intent");
});

it("验证契约：子页面分包加载失败时保留顶部导航栏并提供重新加载页面按钮，点导航可恢复", async () => {
  const { createAppRouter } = await import("./router");
  const consoleError = vi.spyOn(console, "error").mockImplementation(() => undefined);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createAppRouter({
    queryClient,
    fetchImpl: (request) => {
      const path = new URL(request.url).pathname;
      if (path === "/api/auth/me") return Promise.resolve(Response.json(account));
      if (path === "/api/worker/status")
        return Promise.resolve(Response.json({ online: true, last_heartbeat_at: null }));
      if (path === "/api/navigation/recovery-block")
        return Promise.resolve(Response.json({ blocked: false }));
      if (path === "/api/version") return Promise.resolve(Response.json({ version: "1.0.0" }));
      return Promise.resolve(Response.json({ status: "ok" }));
    },
    history: createMemoryHistory({ initialEntries: ["/tools"] }),
  });
  router.routesById["/tools"].update({
    component: () => {
      throw new Error("Failed to fetch dynamically imported module: /assets/ToolsPage.js");
    },
  });
  try {
    await router.load();
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    expect(await screen.findByRole("button", { name: "重新加载页面" })).toBeTruthy();
    expect(screen.getByText("页面资源加载失败")).toBeTruthy();
    expect(screen.getByRole("navigation", { name: "主菜单" })).toBeTruthy();
    fireEvent.click(screen.getByRole("link", { name: "VGX-DataCenter" }));
    expect(await screen.findByText("后端正常")).toBeTruthy();
  } finally {
    consoleError.mockRestore();
    cleanup();
    queryClient.clear();
  }
});
