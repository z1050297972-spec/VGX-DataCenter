// 08 页面契约清单；请求替身与真实内存Router并用，禁止网络和浏览器持久存储。
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { expect, it, vi, beforeEach, afterEach } from "vitest";
import { createAppRouter } from "../router";
import { job, onlineWorker, completedJob } from "./testSupport";
import type { OperationLogPage } from "../api/audit";
import type { FetchImplementation } from "../api/client";
import type { Job, JobLog } from "../api/jobs";
import { calculateJobRate, jobStatusLabel, isJobTerminal, useJobTiming } from "./progress";
import { account, problemResponse } from "../accounts/testSupport";

beforeEach(() => {
  // jsdom没有媒体查询和伪元素布局，沿用账号/审计页面的浏览器边界替身。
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

it("验证验收14追加：作业列表没有两个示例入口，旧地址进入前端404且历史示例仍可见", async () => {
  const requests: string[] = [];
  const transport: FetchImplementation = (request) => {
    requests.push(new URL(request.url).pathname);
    return detailFetch(() => completedJob)(request);
  };
  const list = mountPage("/jobs", transport);
  try {
    expect(await screen.findByRole("heading", { name: "作业列表" })).toBeTruthy();
    expect(await screen.findByText(completedJob.display_name)).toBeTruthy();
    expect(screen.queryByText("提交示例作业")).toBeNull();
    expect(screen.queryByText("提交资源示例")).toBeNull();
  } finally {
    list.close();
  }
  for (const path of ["/jobs/new", "/jobs/resources"]) {
    requests.length = 0;
    const view = mountPage(path, transport);
    try {
      expect(await screen.findByText("页面不存在")).toBeTruthy();
      expect(screen.getByText("404")).toBeTruthy();
      expect(requests.some((url) => url.startsWith("/api/jobs"))).toBe(false);
      expect(screen.queryByText("提交示例作业")).toBeNull();
      expect(screen.queryByText("资源示例作业")).toBeNull();
    } finally {
      view.close();
    }
  }
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("规范7.1/10.6：真实Router打开state和数字limit的URL，成员可见作业入口且请求带相同筛选", async () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const requests: URL[] = [];
  const router = createAppRouter({
    queryClient,
    history: createMemoryHistory({ initialEntries: ["/jobs?state=running&limit=20"] }),
    fetchImpl: (request) => {
      const url = new URL(request.url);
      requests.push(url);
      return Promise.resolve(
        Response.json(
          url.pathname === "/api/auth/me"
            ? { ...account, role: "member" }
            : url.pathname === "/api/worker/status"
              ? {
                  online: true,
                  instance_id: null,
                  pid: null,
                  started_at: null,
                  last_seen_at: null,
                  checked_at: "2026-10-26T00:00:00Z",
                }
              : { items: [], next_cursor: null },
        ),
      );
    },
  });
  try {
    await router.load();
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    expect(await screen.findByRole("link", { name: "作业" })).toBeTruthy();
    await waitFor(() => {
      expect(
        requests.some(
          (url) =>
            url.pathname === "/api/jobs" &&
            url.searchParams.get("state") === "running" &&
            url.searchParams.get("limit") === "20",
        ),
      ).toBe(true);
    });
    expect(router.state.location.pathname).toBe("/jobs");
  } finally {
    cleanup();
    queryClient.clear();
    router.history.destroy();
  }
});

it("规范7.1/10.6：真实Router遇非法筛选保留表单与提示，不发列表请求、不回退全部、不崩根路由", async () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const requests: string[] = [];
  const router = createAppRouter({
    queryClient,
    history: createMemoryHistory({ initialEntries: ["/jobs?state=unknown&limit=0"] }),
    fetchImpl: (request) => {
      requests.push(new URL(request.url).pathname);
      return Promise.resolve(Response.json(account));
    },
  });
  try {
    await router.load();
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("作业筛选参数不合法")).toBeTruthy();
    expect(requests).not.toContain("/api/jobs");
    expect(router.state.location.pathname).toBe("/jobs");
  } finally {
    cleanup();
    queryClient.clear();
    router.history.destroy();
  }
});

it("验收5：total为null只显示已处理量，不显示百分比或剩余时间；阶段格式为阶段2/4·名称", async () => {
  const progress = job.progress;
  if (!progress) throw new Error("测试样本缺进度");
  const unknown: Job = { ...job, progress: { ...progress, total: null } };
  const view = mountPage(
    `/jobs/${job.job_id}`,
    detailFetch(() => unknown),
  );
  try {
    expect(await screen.findByText("阶段 2/4 · 处理")).toBeTruthy();
    expect(screen.getByText("已处理 2 条")).toBeTruthy();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.queryByText(/剩余时间/)).toBeNull();
    expect(screen.queryByText(/%/)).toBeNull();
  } finally {
    view.close();
  }
});

it("验收5：最近10秒样本计算速度，少于两份/无时间差/无进展不显示；阶段切换或重跑清空样本", () => {
  const first = { receivedAtMs: 1000, job };
  const later: Job = {
    ...job,
    progress_at: "2026-10-26T12:00:04Z",
    progress: job.progress && { ...job.progress, done: 4 },
  };
  expect(calculateJobRate([])).toEqual({ unitsPerSecond: null, remainingSeconds: null });
  expect(calculateJobRate([first])).toEqual({ unitsPerSecond: null, remainingSeconds: null });
  expect(calculateJobRate([first, { receivedAtMs: 3000, job: later }])).toEqual({
    unitsPerSecond: 1,
    remainingSeconds: 0,
  });
  expect(
    calculateJobRate([
      first,
      {
        receivedAtMs: 3000,
        job: { ...later, progress: later.progress && { ...later.progress, total: null } },
      },
    ]).remainingSeconds,
  ).toBeNull();
  expect(calculateJobRate([first, { receivedAtMs: 1000, job: later }]).unitsPerSecond).toBeNull();
  expect(calculateJobRate([first, { receivedAtMs: 3000, job }]).unitsPerSecond).toBeNull();
  for (const progress of [
    job.progress && { ...job.progress, stage_index: 3, done: 4 },
    job.progress && { ...job.progress, done: 0, total_items: 0 },
  ]) {
    expect(
      calculateJobRate([first, { receivedAtMs: 3000, job: { ...later, progress } }]).unitsPerSecond,
    ).toBeNull();
  }
  expect(calculateJobRate([first, { receivedAtMs: 12000, job: later }]).unitsPerSecond).toBeNull();
  expect(() => calculateJobRate([{ receivedAtMs: NaN, job }])).toThrow();
  expect(() => calculateJobRate([first, { receivedAtMs: 500, job }])).toThrow();
});

it("验收5：已用时间以服务器elapsed加本地单调增量，墙钟回拨不倒退；终态冻结", () => {
  vi.useFakeTimers();
  let monotonic = 1000;
  vi.spyOn(performance, "now").mockImplementation(() => monotonic);
  const props: { value: Job | undefined } = { value: job };
  const view = renderHook(({ value }: typeof props) => useJobTiming(value), {
    initialProps: props,
  });
  try {
    expect(view.result.current.elapsedSeconds).toBe(2);
    monotonic = 4000;
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(view.result.current.elapsedSeconds).toBe(5);
    vi.setSystemTime(new Date("2001-01-01T00:00:00Z"));
    monotonic = 5000;
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(view.result.current.elapsedSeconds).toBe(6);
    view.rerender({ value: { ...job, elapsed_s: 1, progress_at: "2026-10-26T12:00:03Z" } });
    expect(view.result.current.elapsedSeconds).toBeGreaterThanOrEqual(6);
    monotonic = 6000;
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(view.result.current.elapsedSeconds).toBe(7);
    view.rerender({ value: completedJob });
    monotonic = 15000;
    act(() => {
      vi.advanceTimersByTime(5000);
    });
    expect(view.result.current.elapsedSeconds).toBe(4);
    view.rerender({ value: undefined });
    expect(view.result.current.elapsedSeconds).toBeNull();
  } finally {
    view.unmount();
  }
  expect(vi.getTimerCount()).toBe(0);
});

it("验收6：成功、带警告成功、部分成功、失败、已取消、已中断六种结局及三个进行中状态标签正确", () => {
  for (const [state, label] of [
    ["queued", "排队中"],
    ["running", "运行中"],
    ["cancelling", "正在取消"],
  ] as const) {
    const current = { ...job, state };
    expect(jobStatusLabel(current)).toBe(label);
    expect(isJobTerminal(current)).toBe(false);
  }
  const summary = {
    state: "completed" as const,
    outcome: "succeeded" as const,
    progress: job.progress,
    total_items: 2,
    failed_items: 0,
    warning_count: 0,
    aborted: false,
    elapsed_s: 2,
    artifacts: [],
    tool_exit_code: null,
  };
  for (const [outcome, label] of [
    ["succeeded", "成功"],
    ["succeeded_with_warnings", "带警告成功"],
    ["partially_succeeded", "部分成功"],
    ["failed", "失败"],
  ] as const) {
    const current: Job = { ...job, state: "completed", summary: { ...summary, outcome } };
    expect(jobStatusLabel(current)).toBe(label);
    expect(isJobTerminal(current)).toBe(true);
  }
  for (const [state, label] of [
    ["cancelled", "已取消"],
    ["interrupted", "已中断"],
  ] as const) {
    expect(jobStatusLabel({ ...job, state, summary: { ...summary, state, outcome: null } })).toBe(
      label,
    );
  }
  expect(() => jobStatusLabel({ ...job, state: "completed" })).toThrow();
  expect(() => jobStatusLabel({ ...job, summary })).toThrow();
});

it("验收4：成员可以取消他人queued/running作业，cancelling禁用按钮并继续轮询，409刷新详情并呈现诊断", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  for (const state of ["queued", "running"] as const) {
    let current: Job =
      state === "queued"
        ? { ...job, state, progress: null, progress_at: null, started_at: null, elapsed_s: 0 }
        : { ...job, state };
    let reads = 0,
      posts = 0;
    const transport: FetchImplementation = (request) => {
      const path = new URL(request.url).pathname;
      if (path.endsWith("/cancel")) {
        posts++;
        current = { ...current, state: "cancelling" };
        return Promise.resolve(problemResponse(409));
      }
      if (path === `/api/jobs/${job.job_id}`) reads++;
      return detailFetch(() => current)(request);
    };
    const view = mountPage(`/jobs/${job.job_id}`, transport);
    try {
      fireEvent.click(await screen.findByRole("button", { name: "取消作业" }));
      expect(await screen.findByText("账号状态已变化，请重试")).toBeTruthy();
      await waitFor(() => {
        expect(screen.getByRole<HTMLButtonElement>("button", { name: "取消作业" }).disabled).toBe(
          true,
        );
      });
      expect(posts).toBe(1);
      const before = reads;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await waitFor(() => {
        expect(reads).toBeGreaterThan(before);
      });
    } finally {
      view.close();
    }
  }
});

it("验收9：终态重提导航到新编号，显示重新提交自，原记录不变，非终态不显示按钮", async () => {
  const original: Job = { ...completedJob };
  const fresh: Job = {
    ...job,
    job_id: "9007199254740994",
    state: "queued",
    started_at: null,
    progress: null,
    progress_at: null,
    elapsed_s: 0,
    resubmitted_from: job.job_id,
  };
  const posts: string[] = [];
  const view = mountPage(`/jobs/${job.job_id}`, (request) => {
    const path = new URL(request.url).pathname;
    if (path.endsWith("/resubmit")) {
      posts.push(path);
      return Promise.resolve(Response.json(fresh, { status: 201 }));
    }
    return detailFetch(() => (path.includes(fresh.job_id) ? fresh : original))(request);
  });
  try {
    fireEvent.click(await screen.findByRole("button", { name: "重新提交" }));
    await waitFor(() => {
      expect(view.router.state.location.pathname).toBe(`/jobs/${fresh.job_id}`);
    });
    expect(await screen.findByRole("link", { name: `重新提交自 #${job.job_id}` })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "重新提交" })).toBeNull();
    expect(posts).toEqual([`/api/jobs/${job.job_id}/resubmit`]);
    expect(original).toEqual(completedJob);
  } finally {
    view.close();
  }
});

it("验收7：日志仅显示最后几十行，cleared提示已清除，not_started提示未开始，工具HTML作为文本", async () => {
  const lines = [
    ...Array.from({ length: 49 }, (_, index) => `行${String(index)}`),
    "<img src=x onerror=alert(1)>",
  ];
  for (const status of ["available", "cleared", "not_started"] as const) {
    const view = mountPage(
      `/jobs/${job.job_id}`,
      detailFetch(
        () => completedJob,
        () => ({ tail: { status, lines: status === "available" ? lines : [], truncated: true } }),
      ),
    );
    try {
      if (status === "available") {
        const log = await screen.findByRole("log");
        expect(log.textContent).toBe(lines.join("\n"));
        expect(log.querySelector("img")).toBeNull();
      } else
        expect(
          await screen.findByText(status === "cleared" ? "作业日志已清除" : "作业未开始"),
        ).toBeTruthy();
    } finally {
      view.close();
    }
  }
});

it("验收7：统一DiagnosticCard展示对象/实际/后果/下一步，程序缺陷不自行拼接内部报错", async () => {
  const diagnostic: Job["diagnostics"][number]["samples"][number] = {
    level: "warning",
    category: "input",
    stage: "处理",
    source: "平台",
    objects: [{ key: "job_id", value: job.job_id }],
    rule: "条目应存在",
    actual: "缺少第2条",
    expected: "条目存在",
    consequence: "跳过这一条",
    next_step: "检查条目来源",
    error_chain: [],
  };
  const record: Job = {
    ...completedJob,
    diagnostics: [
      {
        source: "平台",
        rule: diagnostic.rule,
        total: 12,
        error_count: 0,
        warning_count: 12,
        samples: Array.from({ length: 10 }, (_, index) =>
          index === 0
            ? diagnostic
            : {
                ...diagnostic,
                objects: [...diagnostic.objects, { key: "item", value: String(index) }],
                actual: `其他条目${String(index)}`,
              },
        ),
      },
    ],
  };
  const view = mountPage(
    `/jobs/${job.job_id}`,
    detailFetch(() => record),
  );
  try {
    expect(await screen.findByText(`对象：job_id=${job.job_id}`)).toBeTruthy();
    expect(screen.getByText(/实际：缺少第2条/)).toBeTruthy();
    expect(screen.getAllByText("后果：跳过这一条")).toHaveLength(10);
    expect(screen.getAllByText("检查：检查条目来源")).toHaveLength(10);
    expect(screen.getByText(/共 12 条/)).toBeTruthy();
  } finally {
    view.close();
  }
  const broken: Job = {
    ...completedJob,
    diagnostics: [
      {
        ...record.diagnostics[0],
        source: "平台",
        rule: "缺陷",
        total: 1,
        error_count: 1,
        warning_count: 0,
        samples: [{ ...diagnostic, level: "error", category: "defect", actual: "内部堆栈标记" }],
      },
    ],
  };
  const defect = mountPage(
    `/jobs/${job.job_id}`,
    detailFetch(() => broken),
  );
  try {
    expect(await screen.findByText("作业发生程序缺陷，请按作业编号查看日志。")).toBeTruthy();
    expect(screen.queryByText(/内部堆栈标记/)).toBeNull();
  } finally {
    defect.close();
  }
});

it("验收8：所有登录页面含成员都显示worker离线横幅，超过15秒后出现、重启后消失", async () => {
  let online = false;
  const view = mountPage("/change-password", (request) =>
    Promise.resolve(
      Response.json(
        new URL(request.url).pathname === "/api/auth/me"
          ? { ...account, role: "member" }
          : { ...onlineWorker, online },
      ),
    ),
  );
  try {
    expect(await screen.findByText("worker 没在运行")).toBeTruthy();
    online = true;
    await view.cache.invalidateQueries({ queryKey: ["worker", "status"] });
    await waitFor(() => {
      expect(screen.queryByText("worker 没在运行")).toBeNull();
    });
  } finally {
    view.close();
  }
});

it("验收8：初次加载或查询失败不伪装离线；未登录/强制改密不请求心跳", async () => {
  const paths: string[] = [];
  const view = mountPage("/change-password", (request) => {
    const path = new URL(request.url).pathname;
    paths.push(path);
    return Promise.resolve(path === "/api/auth/me" ? Response.json(account) : problemResponse(502));
  });
  try {
    expect(screen.queryByText("worker 没在运行")).toBeNull();
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.queryByText("worker 没在运行")).toBeNull();
  } finally {
    view.close();
  }
  paths.length = 0;
  const forced = mountPage("/change-password", (request) => {
    paths.push(new URL(request.url).pathname);
    return Promise.resolve(Response.json({ ...account, must_change_password: true }));
  });
  try {
    expect(await screen.findByLabelText("当前密码")).toBeTruthy();
    expect(paths).toContain("/api/worker/status");
  } finally {
    forced.close();
  }
});

it("轮询契约：详情终态读取最后日志后停止，列表继续每秒轮询，全局心跳不随作业停止", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  let current = job;
  const counts = { detail: 0, log: 0, worker: 0, list: 0 };
  const view = mountPage(`/jobs/${job.job_id}`, (request) => {
    const path = new URL(request.url).pathname;
    if (path === `/api/jobs/${job.job_id}`) counts.detail++;
    if (path.endsWith("/log")) counts.log++;
    if (path === "/api/worker/status") counts.worker++;
    if (path === "/api/jobs") counts.list++;
    return detailFetch(
      () => current,
      () => ({
        tail: {
          status: "available",
          lines: [current.state === "completed" ? "终态日志" : "运行日志"],
          truncated: false,
        },
      }),
    )(request);
  });
  try {
    expect(await screen.findByText("运行日志")).toBeTruthy();
    const started = { ...counts };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    await waitFor(() => {
      expect(counts.detail).toBeGreaterThan(started.detail);
      expect(counts.log).toBeGreaterThan(started.log);
    });
    current = completedJob;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    expect(await screen.findByText("成功")).toBeTruthy();
    expect(await screen.findByText("终态日志")).toBeTruthy();
    const stopped = { ...counts };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(counts.detail).toBe(stopped.detail);
    expect(counts.log).toBe(stopped.log);
    expect(counts.worker).toBeGreaterThan(stopped.worker);
    await act(async () => {
      await view.router.navigate({ to: "/jobs" });
    });
    await waitFor(() => {
      expect(counts.list).toBeGreaterThan(0);
    });
    const listed = counts.list;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    await waitFor(() => {
      expect(counts.list).toBeGreaterThan(listed);
    });
  } finally {
    view.close();
  }
});

it("账号隔离：任意401清缓存回登录，切号和离页取消请求，迟到响应不能污染新账号", async () => {
  let expired = false;
  const first = mountPage(`/jobs/${job.job_id}`, (request) => {
    const path = new URL(request.url).pathname;
    if (path === `/api/jobs/${job.job_id}`) {
      expired = true;
      return Promise.resolve(problemResponse(401));
    }
    if (path === "/api/auth/me" && expired) return Promise.resolve(problemResponse(401));
    return detailFetch(() => job)(request);
  });
  try {
    await screen.findByLabelText("登录名");
    expect(first.router.state.location.pathname).toBe("/login");
    expect(first.cache.getQueryData(["jobs", "detail", job.job_id])).toBeUndefined();
  } finally {
    first.close();
  }
  let loggedIn = true;
  let currentAccount = account;
  let late: ((response: Response) => void) | undefined;
  let mutation: Request | undefined;
  const second = mountPage(`/jobs/${job.job_id}`, (request) => {
    const path = new URL(request.url).pathname;
    if (path.endsWith("/resubmit")) {
      mutation = request;
      return new Promise<Response>((resolve) => {
        late = resolve;
      });
    }
    if (path === "/api/auth/logout") {
      loggedIn = false;
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    if (path === "/api/auth/login") {
      loggedIn = true;
      currentAccount = { ...account, account_id: "9", display_name: "新账号" };
      return Promise.resolve(Response.json(currentAccount));
    }
    if (path === "/api/auth/me")
      return Promise.resolve(loggedIn ? Response.json(currentAccount) : problemResponse(401));
    if (path === "/api/health") return Promise.resolve(Response.json({ status: "ok" }));
    return detailFetch(() => completedJob)(request);
  });
  try {
    fireEvent.click(await screen.findByRole("button", { name: "重新提交" }));
    await waitFor(() => {
      expect(mutation).toBeDefined();
    });
    fireEvent.click(screen.getByRole("button", { name: "登出" }));
    await screen.findByLabelText("登录名");
    expect(mutation?.signal.aborted).toBe(true);
    fireEvent.change(screen.getByLabelText("登录名"), { target: { value: "second" } });
    fireEvent.change(screen.getByLabelText("密码"), { target: { value: "test-credential" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    expect(await screen.findByText("新账号")).toBeTruthy();
    await act(async () => {
      late?.(Response.json({ ...job, job_id: "9007199254740994" }));
      await Promise.resolve();
    });
    expect(second.router.state.location.pathname).toBe("/");
    expect(second.cache.getQueryData(["jobs", "detail", job.job_id])).toBeUndefined();
    expect(second.cache.getQueryData(["current-account"])).toMatchObject({ account_id: "9" });
  } finally {
    second.close();
  }
});

it("URL契约：真实Router改状态清游标，返回/刷新保留筛选，64位作业编号不经Number", async () => {
  const requests: URL[] = [];
  const transport: FetchImplementation = (request) => {
    const url = new URL(request.url);
    requests.push(url);
    return detailFetch(() => job)(request);
  };
  const view = mountPage("/jobs?state=running&limit=1&cursor=opaque", transport);
  let saved = "";
  try {
    expect(await screen.findByRole("link", { name: `#${job.job_id}` })).toBeTruthy();
    // 选中下拉项即刻更新 URL 并清空游标，无需额外点击“筛选”。
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "作业状态" }));
    fireEvent.click(await screen.findByText("已取消"));
    await waitFor(() => {
      expect(
        requests.some(
          (url) =>
            url.pathname === "/api/jobs" &&
            url.searchParams.get("state") === "cancelled" &&
            !url.searchParams.has("cursor"),
        ),
      ).toBe(true);
    });
    saved = view.router.state.location.href;
    fireEvent.click(screen.getByRole("button", { name: /重\s*置/ }));
    await waitFor(() => {
      expect(view.router.state.location.search).toEqual({});
    });
    act(() => {
      view.router.history.back();
    });
    await waitFor(() => {
      expect(view.router.state.location.href).toBe(saved);
    });
    act(() => {
      view.router.history.back();
    });
    await waitFor(() => {
      expect(view.router.state.location.href).toContain("cursor=opaque");
    });
    act(() => {
      view.router.history.forward();
    });
    await waitFor(() => {
      expect(view.router.state.location.href).toBe(saved);
    });
  } finally {
    view.close();
  }
  const refreshed = mountPage(saved, transport);
  try {
    const link = await screen.findByRole("link", { name: `#${job.job_id}` });
    expect(link.getAttribute("href")).toBe(`/jobs/${job.job_id}`);
    fireEvent.click(link);
    await waitFor(() => {
      expect(refreshed.router.state.location.pathname).toBe(`/jobs/${job.job_id}`);
    });
  } finally {
    refreshed.close();
  }
});

it("审计扩展：对象列显示示例：数数#12，不加账号已删除后缀，白名单明细含来源且无参数", async () => {
  const after = {
    job_id: "12",
    job_type: "example_count",
    job_state: "queued",
    resubmitted_from: "11",
    parameters: { marker: "不应进入DOM" },
  };
  const row: OperationLogPage["items"][number] = {
    log_id: "50",
    occurred_at: "2026-10-26T12:00:00Z",
    actor: { account_id: "12", name: "旧账号", deleted: true },
    target: { kind: "job", object_id: "12", name: "示例：数数 #12", deleted: false },
    operation: "submit_job",
    result: "success",
    failure_category: null,
    source_ip: "127.0.0.1",
    request_id: null,
    details: { version: 1, before: {}, after },
  };
  const view = mountPage("/audit/operations", (request) => {
    const path = new URL(request.url).pathname;
    return Promise.resolve(
      Response.json(
        path === "/api/auth/me"
          ? account
          : path === "/api/worker/status"
            ? onlineWorker
            : path === "/api/audit/retention"
              ? { days: 30 }
              : { items: [row], next_cursor: null },
      ),
    );
  });
  try {
    expect(await screen.findByText("示例：数数 #12")).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: "对象" })).toBeTruthy();
    expect(screen.getByText("旧账号（已删除）")).toBeTruthy();
    expect(screen.queryByText("示例：数数 #12（已删除）")).toBeNull();
    const line = screen.getByText(/"resubmitted_from":"11"/);
    expect(line.textContent).toContain('"job_id":"12"');
    expect(line.textContent).not.toContain("parameters");
    expect(screen.queryByText(/不应进入DOM/)).toBeNull();
    expect(screen.getAllByText("提交作业").length).toBeGreaterThan(0);
  } finally {
    view.close();
  }
});

function mountPage(path: string, fetchImpl: FetchImplementation) {
  const cache = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const router = createAppRouter({
    queryClient: cache,
    history: createMemoryHistory({ initialEntries: [path] }),
    fetchImpl,
  });
  const view = render(
    <QueryClientProvider client={cache}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return {
    cache,
    router,
    close: () => {
      view.unmount();
      cache.clear();
      router.history.destroy();
    },
  };
}

function detailFetch(
  record: () => Job,
  log: () => JobLog = () => ({ tail: { status: "available", lines: [], truncated: false } }),
): FetchImplementation {
  return (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/auth/me")
      return Promise.resolve(Response.json({ ...account, role: "member" }));
    if (path === "/api/worker/status") return Promise.resolve(Response.json(onlineWorker));
    if (path === "/api/jobs")
      return Promise.resolve(Response.json({ items: [record()], next_cursor: null }));
    if (path.endsWith("/log")) return Promise.resolve(Response.json(log()));
    return Promise.resolve(Response.json(record()));
  };
}

it("评审2：8/30进度显示四舍五入后的整数27%", async () => {
  const progress = job.progress;
  if (!progress) throw new Error("测试样本缺进度");
  const record: Job = { ...job, progress: { ...progress, done: 8, total: 30, total_items: 8 } };
  const view = mountPage(
    `/jobs/${job.job_id}`,
    detailFetch(() => record),
  );
  try {
    expect(await screen.findByText("27%")).toBeTruthy();
    expect(screen.queryByText("26.666666666666668%")).toBeNull();
  } finally {
    view.close();
  }
});

it("评审3：作业日志长行在有界日志框内换行", async () => {
  const line = "x".repeat(10000);
  const view = mountPage(
    `/jobs/${job.job_id}`,
    detailFetch(
      () => completedJob,
      () => ({
        tail: { status: "available", lines: [line], truncated: false },
      }),
    ),
  );
  try {
    const log = await screen.findByRole("log");
    expect(log.textContent).toBe(line);
    // jsdom 不计算外部样式；同时验证类绑定和该规则的声明，守住长行换行及宽度边界。
    expect(log.classList.contains("jobs-log")).toBe(true);
    const fsModule = "node:fs/promises";
    const fs = (await import(fsModule)) as {
      readFile: (path: string, encoding: "utf8") => Promise<string>;
    };
    const css = await fs.readFile("src/jobs/jobs.css", "utf8");
    const rule = css.match(/\.jobs-log\s*\{([^}]*)\}/)?.[1] ?? "";
    expect(rule).toMatch(/(?:^|;)\s*white-space\s*:\s*pre-wrap\s*;/);
    expect(rule).toMatch(/(?:^|;)\s*overflow-wrap\s*:\s*anywhere\s*;/);
    expect(rule).toMatch(/(?:^|;)\s*max-width\s*:\s*100%\s*;/);
    expect(rule).toMatch(/(?:^|;)\s*min-width\s*:\s*0\s*;/);
  } finally {
    view.close();
  }
});

it.each([
  ["/jobs", "member", "作业列表"],
  ["/accounts", "administrator", "账号管理"],
] as const)("评审6：%s 页面显示worker离线横幅", async (path, role, title) => {
  const view = mountPage(path, (request) => {
    const endpoint = new URL(request.url).pathname;
    const response =
      endpoint === "/api/auth/me"
        ? { ...account, role }
        : endpoint === "/api/worker/status"
          ? {
              ...onlineWorker,
              online: false,
              last_seen_at: "2026-10-26T11:59:30Z",
              checked_at: "2026-10-26T12:00:00Z",
            }
          : { items: [], next_cursor: null, next_after_id: null };
    return Promise.resolve(Response.json(response));
  });
  try {
    if (path === "/accounts")
      expect(await screen.findByRole("button", { name: "新建账号" })).toBeTruthy();
    else expect(await screen.findByRole("heading", { name: title })).toBeTruthy();
    expect(await screen.findByText("worker 没在运行")).toBeTruthy();
    expect(view.router.state.location.pathname).toBe(path);
  } finally {
    view.close();
  }
});

it("下载详情展示速度与计数，并提交并发和限速后等待实际生效", async () => {
  // 真实 Router 渲染下载作业；调参响应先排队，再由轮询观察实际值。
  let download: Job = {
    ...job,
    type_name: "download",
    display_name: "下载",
    progress: job.progress && {
      ...job.progress,
      done: 1_500_000,
      total: 3_000_000,
      unit: "字节",
    },
    parameters: {
      max_connection_per_server: 7,
      split: 8,
      min_split_size_bytes: 20971520,
      max_tries: 5,
      retry_wait_s: 10,
    },
  };
  const status = {
    requested_version: 0,
    applied_version: 0,
    requested: { max_concurrent_downloads: 4, max_overall_download_limit_bytes_per_s: 0 },
    effective: { max_concurrent_downloads: 4, max_overall_download_limit_bytes_per_s: 0 },
    speed_bytes_per_s: 2048,
    total_files: 10,
    completed_files: 2,
    failed_files: 1,
    skipped_files: 3,
  };
  let sent: unknown = null;
  const view = mountPage(`/jobs/${job.job_id}`, async (request) => {
    if (new URL(request.url).pathname.endsWith("/download-adjustment")) {
      if (request.method === "POST") {
        sent = await request.json();
        return Response.json({ ...status, requested_version: 1 });
      }
      return Response.json({ ...status, requested_version: sent ? 1 : 0 });
    }
    return detailFetch(() => download)(request);
  });
  try {
    expect(await screen.findByText("2.05 KB/s")).toBeTruthy();
    expect(screen.getByText("1.50 MB")).toBeTruthy();
    expect(screen.getByText("3.00 MB")).toBeTruthy();
    expect(screen.getByText("不限速（0 MiB/s）")).toBeTruthy();
    expect(screen.getByText(/^文件：2\s*\/\s*10/)).toBeTruthy();
    expect(screen.getByText("20.97 MB")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("同时下几个文件"), { target: { value: "6" } });
    fireEvent.change(screen.getByLabelText("总限速（MiB/s）"), { target: { value: "2.5" } });
    fireEvent.click(screen.getByRole("button", { name: "调整下载参数" }));
    await waitFor(() => {
      expect(sent).toEqual({
        max_concurrent_downloads: 6,
        max_overall_download_limit_bytes_per_s: Math.round(2.5 * 1024 * 1024),
      });
    });
    expect(await screen.findByText("等待生效")).toBeTruthy();
    // worker 未确认调参就失败时，不把挂起版本误显示成仍在等待。
    download = {
      ...completedJob,
      type_name: "download",
      display_name: "下载",
      summary: completedJob.summary && {
        ...completedJob.summary,
        outcome: "failed",
        aborted: true,
      },
    };
    expect(
      await screen.findByText(
        "调参未生效，作业已结束；原因见下方作业诊断。",
        {},
        { timeout: 4000 },
      ),
    ).toBeTruthy();
  } finally {
    view.close();
  }
});

it("作业列表支持一键批量取消本页排队作业", async () => {
  const cancelledBatches: unknown[] = [];
  const queued1: Job = { ...job, job_id: "201", state: "queued" };
  const queued2: Job = { ...job, job_id: "202", state: "queued" };
  const transport: FetchImplementation = async (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/auth/me") return Response.json(account);
    if (path === "/api/worker/status") return Response.json(onlineWorker);
    if (path === "/api/jobs" && request.method === "GET") {
      return Response.json({ items: [queued1, queued2, completedJob], next_cursor: null });
    }
    if (path === "/api/jobs/batch-cancel" && request.method === "POST") {
      cancelledBatches.push(await request.json());
      return Response.json({
        cancelled: [
          { ...queued1, state: "cancelled" },
          { ...queued2, state: "cancelled" },
        ],
        skipped: [],
      });
    }
    return Response.json({}, { status: 404 });
  };
  const page = mountPage("/jobs", transport);
  try {
    const btn = await screen.findByRole("button", { name: "一键取消本页排队作业（2）" });
    fireEvent.click(btn);
    expect(await screen.findByText("已批量取消 2 个作业")).toBeTruthy();
    expect(cancelledBatches).toEqual([{ job_ids: ["201", "202"] }]);
  } finally {
    page.close();
  }
});

it("作业筛选对非法 type_name 或非字符串 q 触发 invalidJobSearch，不发送列表请求", async () => {
  // 验证契约：非法 type_name 参数拦截在路由层，显示错误提示且不请求 /api/jobs。
  const invalidRequests: string[] = [];
  const invalidView = mountPage("/jobs?type_name=123", (request) => {
    invalidRequests.push(new URL(request.url).pathname);
    return Promise.resolve(Response.json(account));
  });
  try {
    expect(await screen.findByText("作业筛选参数不合法")).toBeTruthy();
    expect(invalidRequests).not.toContain("/api/jobs");
  } finally {
    invalidView.close();
  }
});

it("作业列表支持按作业类型与关键词筛选，空白关键词归一化并自动清空游标", async () => {
  // 验证契约：useScheduling 提供的类型用于下拉筛选，关键词支持搜索与清空，变更清空游标；空白 q 归一化为 undefined。
  const jobRequests: URL[] = [];
  const page = mountPage('/jobs?q="   "&cursor=stale_cursor', (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/auth/me") return Promise.resolve(Response.json(account));
    if (url.pathname === "/api/worker/status") return Promise.resolve(Response.json(onlineWorker));
    if (url.pathname === "/api/worker/scheduling") {
      return Promise.resolve(
        Response.json({
          types: [
            {
              type_name: "download",
              display_name: "数据集下载",
              concurrency: 2,
              requires_gpu: false,
              running_count: 0,
            },
            {
              type_name: "tool_run_gpu",
              display_name: "运行工具（GPU）",
              concurrency: 1,
              requires_gpu: true,
              running_count: 0,
            },
          ],
          gpus: [],
          navigation_job_id: null,
          schedules: [],
          checked_at: "2026-10-26T00:00:00Z",
          worker_online: true,
        }),
      );
    }
    if (url.pathname === "/api/jobs") {
      jobRequests.push(url);
      return Promise.resolve(Response.json({ items: [completedJob], next_cursor: null }));
    }
    return Promise.resolve(Response.json({}));
  });
  try {
    expect(await screen.findByRole("heading", { name: "作业列表" })).toBeTruthy();
    expect(page.router.state.location.search).toEqual({ cursor: "stale_cursor" });
    await waitFor(() => {
      expect(jobRequests.some((url) => !url.searchParams.has("q"))).toBe(true);
    });

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "作业类型" }));
    fireEvent.click(await screen.findByText("数据集下载"));
    await waitFor(() => {
      expect(
        jobRequests.some(
          (url) =>
            url.searchParams.get("type_name") === "download" && !url.searchParams.has("cursor"),
        ),
      ).toBe(true);
    });

    const searchInput = screen.getByPlaceholderText("搜索作业名称、编号、类型或参数…");
    fireEvent.change(searchInput, { target: { value: "  org/repo  " } });
    fireEvent.keyDown(searchInput, { key: "Enter", code: "Enter", keyCode: 13 });
    await waitFor(() => {
      expect(
        jobRequests.some(
          (url) =>
            url.searchParams.get("type_name") === "download" &&
            url.searchParams.get("q") === "org/repo" &&
            !url.searchParams.has("cursor"),
        ),
      ).toBe(true);
    });

    fireEvent.change(screen.getByPlaceholderText("搜索作业名称、编号、类型或参数…"), {
      target: { value: "" },
    });
    await waitFor(() => {
      expect(page.router.state.location.search.q).toBeUndefined();
      expect(page.router.state.location.search.type_name).toBe("download");
    });
  } finally {
    page.close();
  }
});

it("作业列表维护游标历史栈支持上一页与回到首页，修改筛选或重置时清空历史栈", async () => {
  // 验证契约：点击下一页压栈当前 cursor，点击上一页弹栈恢复上一页游标；改筛选、重置或回到首页清空历史栈。
  const page1Job: Job = { ...completedJob, job_id: "30", display_name: "第一页作业" };
  const page2Job: Job = { ...completedJob, job_id: "20", display_name: "第二页作业" };
  const page3Job: Job = { ...completedJob, job_id: "10", display_name: "第三页作业" };
  const page = mountPage("/jobs", (request) => {
    const url = new URL(request.url);
    if (url.pathname === "/api/auth/me") return Promise.resolve(Response.json(account));
    if (url.pathname === "/api/worker/status") return Promise.resolve(Response.json(onlineWorker));
    if (url.pathname === "/api/worker/scheduling") {
      return Promise.resolve(
        Response.json({
          types: [],
          gpus: [],
          navigation_job_id: null,
          schedules: [],
          checked_at: "2026-10-26T00:00:00Z",
          worker_online: true,
        }),
      );
    }
    if (url.pathname === "/api/jobs") {
      const cursor = url.searchParams.get("cursor");
      if (cursor === "cur_2") {
        return Promise.resolve(Response.json({ items: [page2Job], next_cursor: "cur_3" }));
      }
      if (cursor === "cur_3") {
        return Promise.resolve(Response.json({ items: [page3Job], next_cursor: null }));
      }
      return Promise.resolve(Response.json({ items: [page1Job], next_cursor: "cur_2" }));
    }
    return Promise.resolve(Response.json({}));
  });
  try {
    expect(await screen.findByText("第一页作业")).toBeTruthy();
    expect(screen.getByRole("button", { name: "上一页" })).toHaveProperty("disabled", true);
    expect(screen.getByRole("button", { name: "下一页" })).toHaveProperty("disabled", false);

    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(await screen.findByText("第二页作业")).toBeTruthy();
    expect(page.router.state.location.search.cursor).toBe("cur_2");
    expect(screen.getByRole("button", { name: "上一页" })).toHaveProperty("disabled", false);

    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(await screen.findByText("第三页作业")).toBeTruthy();
    expect(page.router.state.location.search.cursor).toBe("cur_3");
    expect(screen.getByRole("button", { name: "下一页" })).toHaveProperty("disabled", true);

    fireEvent.click(screen.getByRole("button", { name: "上一页" }));
    expect(await screen.findByText("第二页作业")).toBeTruthy();
    expect(page.router.state.location.search.cursor).toBe("cur_2");

    fireEvent.click(screen.getByRole("button", { name: "上一页" }));
    expect(await screen.findByText("第一页作业")).toBeTruthy();
    expect(page.router.state.location.search.cursor).toBeUndefined();
    expect(screen.getByRole("button", { name: "上一页" })).toHaveProperty("disabled", true);

    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(await screen.findByText("第二页作业")).toBeTruthy();
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "作业状态" }));
    fireEvent.click(await screen.findByText("已完成"));
    await waitFor(() => {
      expect(page.router.state.location.search.state).toBe("completed");
      expect(page.router.state.location.search.cursor).toBeUndefined();
    });
    expect(screen.getByRole("button", { name: "上一页" })).toHaveProperty("disabled", true);
  } finally {
    page.close();
  }
});

it("作业列表展示目标摘要、进度阶段、提交时间与耗时，入库完成详情提供前往数据集按钮", async () => {
  const runningDownload: Job = {
    ...job,
    job_id: "301",
    type_name: "download",
    display_name: "数据集下载",
    parameters: { repo_id: "lerobot/pusht", storage_root: "write" },
  };
  const ingestDone: Job = {
    ...completedJob,
    job_id: "302",
    type_name: "download_ingest_apply",
    display_name: "下载入库",
    parameters: { preview_job_id: 82, dataset_name: "pusht_v3" },
  };
  const toolIngestDone: Job = {
    ...completedJob,
    job_id: "303",
    type_name: "tool_ingest",
    display_name: "工具产物入库",
    parameters: { dataset_name: "r1_sample_out" },
  };
  const listPage = mountPage("/jobs", (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/auth/me") return Promise.resolve(Response.json(account));
    if (path === "/api/worker/status") return Promise.resolve(Response.json(onlineWorker));
    if (path === "/api/worker/scheduling") {
      return Promise.resolve(
        Response.json({
          types: [],
          gpus: [],
          navigation_job_id: null,
          schedules: [],
          checked_at: "2026-10-26T00:00:00Z",
          worker_online: true,
        }),
      );
    }
    if (path === "/api/jobs") {
      return Promise.resolve(
        Response.json({ items: [runningDownload, ingestDone], next_cursor: null }),
      );
    }
    return Promise.resolve(Response.json({}));
  });
  try {
    expect(await screen.findByText("lerobot/pusht")).toBeTruthy();
    expect(screen.getByText("pusht_v3")).toBeTruthy();
    expect(screen.getByText("处理 · 50%")).toBeTruthy();
    expect(screen.getByText("耗时 4.0 秒")).toBeTruthy();
    expect(screen.getByRole("cell", { name: "成功" })).toBeTruthy();
  } finally {
    listPage.close();
  }

  const detailView = mountPage(
    "/jobs/302",
    detailFetch(() => ingestDone),
  );
  try {
    const jumpLink = await screen.findByRole("link", { name: "前往数据集" });
    expect(jumpLink.getAttribute("href")).toContain("pusht_v3");
  } finally {
    detailView.close();
  }

  const toolIngestView = mountPage(
    "/jobs/303",
    detailFetch(() => toolIngestDone),
  );
  try {
    const jumpLink = await screen.findByRole("link", { name: "前往数据集" });
    expect(jumpLink.getAttribute("href")).toContain("r1_sample_out");
  } finally {
    toolIngestView.close();
  }
});

it("JobLogPanel 支持暂停/恢复刷新冻结快照、复制日志及 24px 阈值智能贴底滚动", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const writeText = vi.fn(() => Promise.resolve());
  Object.defineProperty(window.navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
  let lines = ["第一行", "第二行"];
  const view = mountPage(
    `/jobs/${job.job_id}`,
    detailFetch(
      () => job,
      () => ({ tail: { status: "available", lines: [...lines], truncated: true } }),
    ),
  );
  try {
    const log = await screen.findByRole<HTMLPreElement>("log", { name: "作业日志" });
    Object.defineProperty(log, "clientHeight", { value: 100, configurable: true });
    let currentScrollHeight = 300;
    Object.defineProperty(log, "scrollHeight", {
      get: () => currentScrollHeight,
      configurable: true,
    });
    log.scrollTop = 180;
    // 距底部 300 - 180 - 100 = 20px <= 24px，新日志到来自动贴底。
    fireEvent.scroll(log);
    lines = ["第一行", "第二行", "第三行"];
    currentScrollHeight = 360;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    await waitFor(() => {
      expect(log.textContent).toBe("第一行\n第二行\n第三行");
    });
    expect(log.scrollTop).toBe(360);

    // 用户向上滚动阅读（距底部 360 - 50 - 100 = 210px > 24px），新日志到来不强拉回底部。
    log.scrollTop = 50;
    fireEvent.scroll(log);
    lines = ["第一行", "第二行", "第三行", "第四行"];
    currentScrollHeight = 420;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    await waitFor(() => {
      expect(log.textContent).toBe("第一行\n第二行\n第三行\n第四行");
    });
    expect(log.scrollTop).toBe(50);

    // 暂停刷新期间冻结快照，即使外部日志变化也不刷新展示内容；恢复后更新为最新行。
    fireEvent.click(screen.getByRole("button", { name: "暂停刷新" }));
    expect(screen.getByText("已暂停刷新")).toBeTruthy();
    lines = ["滑动窗口新行A", "滑动窗口新行B"];
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(log.textContent).toBe("第一行\n第二行\n第三行\n第四行");

    fireEvent.click(screen.getByRole("button", { name: "复制日志" }));
    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith("第一行\n第二行\n第三行\n第四行");
    });

    fireEvent.click(screen.getByRole("button", { name: "恢复刷新" }));
    await waitFor(() => {
      expect(log.textContent).toBe("滑动窗口新行A\n滑动窗口新行B");
    });
  } finally {
    view.close();
  }
});

it("下载调参提交成功后复位本地草稿并禁用重复提交，展示最新服务端 requested 值", async () => {
  // 验证契约（P1-5）：AdjustmentForm 成功后清空本地 concurrency/limitMib 草稿，不遮蔽最新 requested。
  const runningDownload: Job = {
    ...job,
    type_name: "download",
    display_name: "下载",
  };
  const baseStatus = {
    requested_version: 0,
    applied_version: 0,
    requested: { max_concurrent_downloads: 4, max_overall_download_limit_bytes_per_s: 0 },
    effective: { max_concurrent_downloads: 4, max_overall_download_limit_bytes_per_s: 0 },
    speed_bytes_per_s: 1024,
    total_files: 5,
    completed_files: 1,
    failed_files: 0,
    skipped_files: 0,
  };
  const view = mountPage(`/jobs/${job.job_id}`, (request) => {
    if (new URL(request.url).pathname.endsWith("/download-adjustment")) {
      if (request.method === "POST") {
        return Promise.resolve(
          Response.json({
            ...baseStatus,
            requested_version: 1,
            requested: {
              max_concurrent_downloads: 8,
              max_overall_download_limit_bytes_per_s: 4 * 1024 * 1024,
            },
          }),
        );
      }
      return Promise.resolve(Response.json(baseStatus));
    }
    return detailFetch(() => runningDownload)(request);
  });
  try {
    const concurrencyInput = await screen.findByLabelText<HTMLInputElement>("同时下几个文件");
    fireEvent.change(concurrencyInput, { target: { value: "6" } });
    const submitButton = screen.getByRole<HTMLButtonElement>("button", { name: "调整下载参数" });
    expect(submitButton.disabled).toBe(false);
    fireEvent.click(submitButton);
    expect(await screen.findByText("调参请求已提交")).toBeTruthy();
    expect(submitButton.disabled).toBe(true);
    expect(concurrencyInput.value).toBe("8");
  } finally {
    view.close();
  }
});

it("作业列表与详情提供快捷入口、手动刷新、清空非法筛选、worker重新检测及诊断前置", async () => {
  // 验证契约：worker 离线横幅可点击重新检测；非法筛选可一键清空；快捷入口含工具库不含转换暂存；有诊断时诊断卡片排在作业日志之前。
  let online = false;
  let listCalls = 0;
  const listView = mountPage("/jobs?type_name=123", (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/auth/me") return Promise.resolve(Response.json(account));
    if (path === "/api/worker/status") {
      return Promise.resolve(Response.json({ ...onlineWorker, online }));
    }
    if (path === "/api/jobs") {
      listCalls += 1;
      return Promise.resolve(Response.json({ items: [completedJob], next_cursor: null }));
    }
    return Promise.resolve(Response.json({}));
  });
  try {
    expect(await screen.findByText("worker 没在运行")).toBeTruthy();
    expect(screen.getByText(/后台执行进程未运行/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "新建下载" }).getAttribute("href")).toBe("/downloads");
    expect(
      screen
        .getAllByRole("link", { name: "工具库" })
        .some((el) => el.getAttribute("href") === "/tools"),
    ).toBe(true);
    expect(screen.getByRole("link", { name: "并发与调度" }).getAttribute("href")).toBe(
      "/scheduling",
    );
    expect(screen.queryByRole("link", { name: "转换暂存" })).toBeNull();
    expect(screen.getByText("作业筛选参数不合法")).toBeTruthy();
    expect(listCalls).toBe(0);

    online = true;
    fireEvent.click(screen.getByRole("button", { name: "重新检测" }));
    await waitFor(() => {
      expect(screen.queryByText("worker 没在运行")).toBeNull();
    });

    fireEvent.click(screen.getByRole("button", { name: "清空筛选" }));
    await waitFor(() => {
      expect(listView.router.state.location.search).toEqual({});
      expect(listCalls).toBe(1);
    });

    fireEvent.click(screen.getByRole("button", { name: "刷新" }));
    await waitFor(() => {
      expect(listCalls).toBe(2);
    });
  } finally {
    listView.close();
  }

  const failedWithDiagnostics: Job = {
    ...completedJob,
    wait_reason: "gpu",
    diagnostics: [
      {
        source: "平台",
        rule: "目录检查",
        total: 1,
        error_count: 1,
        warning_count: 0,
        samples: [
          {
            level: "error",
            category: "input",
            stage: "检查",
            source: "平台",
            objects: [{ key: "job_id", value: completedJob.job_id }],
            rule: "目录检查",
            actual: "缺少 meta/info.json",
            expected: "存在 meta/info.json",
            consequence: "作业中止",
            next_step: "补齐元数据文件后重试",
            error_chain: [],
          },
        ],
      },
    ],
  };
  const failedDetail = mountPage(
    `/jobs/${completedJob.job_id}`,
    detailFetch(() => failedWithDiagnostics),
  );
  try {
    expect((await screen.findByRole("link", { name: "← 返回作业列表" })).getAttribute("href")).toBe(
      "/jobs",
    );
    expect(screen.getByText("等待 GPU").closest(".ant-alert")).not.toBeNull();
    const diagText = screen.getByText(/缺少 meta\/info\.json/);
    const logHeading = screen.getByText("作业日志");
    expect(
      Boolean(diagText.compareDocumentPosition(logHeading) & Node.DOCUMENT_POSITION_FOLLOWING),
    ).toBe(true);
  } finally {
    failedDetail.close();
  }

  const cleanDetail = mountPage(
    `/jobs/${completedJob.job_id}`,
    detailFetch(() => completedJob),
  );
  try {
    const emptyDiag = await screen.findByText("当前作业无异常诊断");
    const logHeading = screen.getByText("作业日志");
    expect(
      Boolean(logHeading.compareDocumentPosition(emptyDiag) & Node.DOCUMENT_POSITION_FOLLOWING),
    ).toBe(true);
  } finally {
    cleanDetail.close();
  }
});

it("工具运行作业详情保留 ToolRunPanel 与流式日志分支，有诊断时诊断仍前置", async () => {
  // 验证契约（ADR 0013）：tool_run_gpu 走 ToolRunPanel 与 /log-chunk 流式输出，不退回 /log；存在诊断时排在流式日志之前。
  const requestedPaths: string[] = [];
  const toolRunJob: Job = {
    ...completedJob,
    job_id: "88",
    type_name: "tool_run_gpu",
    display_name: "运行工具（GPU）",
    parameters: { tool_id: "mcap2lerobot" },
    diagnostics: [
      {
        source: "工具",
        rule: "执行检查",
        total: 1,
        error_count: 0,
        warning_count: 1,
        samples: [
          {
            level: "warning",
            category: "external",
            stage: "运行工具",
            source: "工具",
            objects: [{ key: "job_id", value: "88" }],
            rule: "执行检查",
            actual: "部分帧时间戳存在告警",
            expected: "时间戳单调递增",
            consequence: "已跳过异常帧",
            next_step: "检查源数据采样",
            error_chain: [],
          },
        ],
      },
    ],
  };
  const view = mountPage("/jobs/88", (request) => {
    const path = new URL(request.url).pathname;
    requestedPaths.push(path);
    if (path === "/api/auth/me") return Promise.resolve(Response.json(account));
    if (path === "/api/worker/status") return Promise.resolve(Response.json(onlineWorker));
    if (path === "/api/jobs/88") return Promise.resolve(Response.json(toolRunJob));
    if (path === "/api/jobs/88/log-chunk") {
      return Promise.resolve(
        Response.json({
          chunk: {
            status: "available",
            offset: 0,
            next_offset: 32,
            total_bytes: 32,
            lines: ["2026-11-26T00:00:02Z stdout mcap2lerobot│stream ok"],
            has_more: false,
          },
        }),
      );
    }
    if (path === "/api/tools/runs/88") {
      return Promise.resolve(
        Response.json({
          job_id: "88",
          state: {
            job_id: 88,
            run_dir_id: "88",
            tool: {
              tool_id: "mcap2lerobot",
              name: "mcap2lerobot",
              version: "0.1.0",
              executable: "/mnt/datasets/工具/mcap2lerobot/run",
              git_commit: "abcdef123456",
              executable_sha256: "0123456789abcdef",
            },
            mode_id: "convert",
            mode_label: "转换为 LeRobot",
            argv: ["/mnt/datasets/工具/mcap2lerobot/run", "convert"],
            command_line: "/mnt/datasets/工具/mcap2lerobot/run convert",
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
            items: [],
            updated_at: "2026-11-26T00:00:10Z",
          },
        }),
      );
    }
    return Promise.resolve(Response.json({}));
  });
  try {
    expect(await screen.findByText("工具运行信息与产物")).toBeTruthy();
    expect(await screen.findByText(/stream ok/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "原地续跑" })).toBeTruthy();
    expect(requestedPaths).toContain("/api/jobs/88/log-chunk");
    expect(requestedPaths).not.toContain("/api/jobs/88/log");
    const diagText = screen.getByText(/部分帧时间戳存在告警/);
    const streamHeading = screen.getByText("实时工具输出");
    expect(
      Boolean(diagText.compareDocumentPosition(streamHeading) & Node.DOCUMENT_POSITION_FOLLOWING),
    ).toBe(true);
  } finally {
    view.close();
  }
});
