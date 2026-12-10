// 增量流式日志面板回归契约测试：验证作业状态从 queued -> running -> completed 流转时不重置 offset 导致日志翻倍。
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AccountClientProvider } from "../accounts/runtime";
import { createAccountClient } from "../api/accounts";
import type { FetchImplementation } from "../api/client";
import type { Job } from "../api/jobs";
import { completedJob, job } from "../jobs/testSupport";
import { MAX_RENDERED_LINES, ToolStreamLog } from "./ToolStreamLog";

afterEach(() => {
  Object.defineProperty(document, "hidden", { configurable: true, value: false });
  vi.useRealTimers();
  cleanup();
});

it("回归契约：作业状态由 queued 切到 running 再切到 completed 时延续字节游标，不重复拼接历史日志行", async () => {
  const requestedOffsets: number[] = [];
  const fetchImpl: FetchImplementation = (request) => {
    const url = new URL(request.url);
    const offset = Number(url.searchParams.get("offset") ?? "0");
    requestedOffsets.push(offset);
    if (offset === 0) {
      return Promise.resolve(
        Response.json({
          chunk: {
            status: "available",
            offset: 0,
            next_offset: 24,
            total_bytes: 24,
            lines: ["line-1: start", "line-2: step"],
            has_more: false,
          },
        }),
      );
    }
    return Promise.resolve(
      Response.json({
        chunk: {
          status: "available",
          offset: 24,
          next_offset: 38,
          total_bytes: 38,
          lines:
            offset === 24 && requestedOffsets.filter((v) => v === 24).length === 1
              ? ["line-3: done"]
              : [],
          has_more: false,
        },
      }),
    );
  };
  const client = createAccountClient({ fetchImpl, onUnauthorized: () => undefined });
  const baseJob: Job = { ...job, job_id: "77", type_name: "tool_run", state: "queued" };

  const view = render(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={baseJob} />
    </AccountClientProvider>,
  );

  expect(await screen.findByText("line-1: start")).toBeTruthy();

  // 状态流转为 running，再流转为 completed
  view.rerender(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={{ ...baseJob, state: "running" }} />
    </AccountClientProvider>,
  );
  expect(await screen.findByText("line-3: done")).toBeTruthy();

  view.rerender(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={{ ...completedJob, job_id: "77", type_name: "tool_run" }} />
    </AccountClientProvider>,
  );

  await waitFor(() => {
    expect(screen.getByText("输出已结束")).toBeTruthy();
  });

  const logBox = screen.getByRole("log", { name: "工具流式日志" });
  expect(logBox.textContent).toBe("line-1: startline-2: stepline-3: done");
  expect(requestedOffsets.filter((v) => v === 0)).toHaveLength(1);
});

it("验证契约：超过 2000 行裁剪时复用单调 seq 保持既有 DOM 节点引用不变，且关闭自动滚底时冻结可见快照并提示新输出", async () => {
  let callCount = 0;
  const initialLines = Array.from({ length: 2002 }, (_, idx) => `row-${String(idx + 1)}`);
  const fetchImpl: FetchImplementation = () => {
    callCount += 1;
    if (callCount === 1) {
      return Promise.resolve(
        Response.json({
          chunk: {
            status: "available",
            offset: 0,
            next_offset: 10000,
            total_bytes: 10000,
            lines: initialLines,
            has_more: false,
          },
        }),
      );
    }
    if (callCount === 2) {
      return Promise.resolve(
        Response.json({
          chunk: {
            status: "available",
            offset: 10000,
            next_offset: 10050,
            total_bytes: 10050,
            lines: ["row-2003", "row-2004"],
            has_more: false,
          },
        }),
      );
    }
    return Promise.resolve(
      Response.json({
        chunk: {
          status: "available",
          offset: 10050,
          next_offset: 10090,
          total_bytes: 10090,
          lines: callCount === 3 ? ["row-buffered-while-paused"] : [],
          has_more: false,
        },
      }),
    );
  };

  const client = createAccountClient({ fetchImpl, onUnauthorized: () => undefined });
  const runningJob: Job = { ...job, job_id: "88", type_name: "tool_run", state: "running" };
  const view = render(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={runningJob} />
    </AccountClientProvider>,
  );

  const retainedNodeBefore = await screen.findByText("row-500");
  expect(screen.queryByText("row-1")).toBeNull();
  expect(screen.getByText("row-2002")).toBeTruthy();

  // 触发下一轮拉取（追加 row-2003、row-2004，裁剪掉 row-3、row-4），既有 row-500 的 DOM 节点实例不变。
  view.rerender(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={{ ...runningJob, state: "cancelling" }} />
    </AccountClientProvider>,
  );
  expect(await screen.findByText("row-2004")).toBeTruthy();
  expect(screen.getByText("row-500")).toBe(retainedNodeBefore);

  // 关闭自动滚底后新到达的输出仅缓冲不改动可见 DOM，并展示「已暂停滚底（有新输出）」。
  fireEvent.click(screen.getByRole("switch", { name: "自动滚底" }));
  view.rerender(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={{ ...runningJob, state: "running" }} />
    </AccountClientProvider>,
  );
  expect(await screen.findByText("已暂停滚底（有新输出）")).toBeTruthy();
  expect(screen.queryByText("row-buffered-while-paused")).toBeNull();

  // 重新开启自动滚底后立即恢复展示缓冲的新行并移除暂停提示。
  fireEvent.click(screen.getByRole("switch", { name: "自动滚底" }));
  expect(await screen.findByText("row-buffered-while-paused")).toBeTruthy();
  expect(screen.queryByText("已暂停滚底（有新输出）")).toBeNull();
});

it("验证契约：初始日志超过 256 KiB 且仍有后续分片时直接跳读末尾 256 KiB 窗口并裁去首个换行前的残缺前缀", async () => {
  const totalBytes = 10 * 1024 * 1024;
  const expectedJumpOffset = totalBytes - 256 * 1024;
  const requestedOffsets: number[] = [];
  const fetchImpl: FetchImplementation = (request) => {
    const url = new URL(request.url);
    const offset = Number(url.searchParams.get("offset") ?? "0");
    requestedOffsets.push(offset);
    if (offset === 0) {
      return Promise.resolve(
        Response.json({
          chunk: {
            status: "available",
            offset: 0,
            next_offset: 65536,
            total_bytes: totalBytes,
            lines: ["ancient-head-line-1", "ancient-head-line-2"],
            has_more: true,
          },
        }),
      );
    }
    if (offset === expectedJumpOffset) {
      return Promise.resolve(
        Response.json({
          chunk: {
            status: "available",
            offset: expectedJumpOffset,
            next_offset: totalBytes,
            total_bytes: totalBytes,
            lines: ["\ufffd半截UTF8残片", "tail-complete-1", "tail-complete-2"],
            has_more: false,
          },
        }),
      );
    }
    return Promise.resolve(
      Response.json({
        chunk: {
          status: "available",
          offset,
          next_offset: totalBytes,
          total_bytes: totalBytes,
          lines: [],
          has_more: false,
        },
      }),
    );
  };

  const client = createAccountClient({ fetchImpl, onUnauthorized: () => undefined });
  const doneToolJob: Job = { ...completedJob, job_id: "91", type_name: "tool_run" };
  render(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={doneToolJob} />
    </AccountClientProvider>,
  );

  expect(await screen.findByText("tail-complete-1")).toBeTruthy();
  expect(screen.getByText("tail-complete-2")).toBeTruthy();
  expect(screen.queryByText("ancient-head-line-1")).toBeNull();
  expect(screen.queryByText(/半截UTF8残片/)).toBeNull();
  expect(requestedOffsets).toEqual([0, expectedJumpOffset]);
  expect(screen.getByText(/仅保留最近 2000 行/)).toBeTruthy();
});

it("验证契约：document.hidden 为 true 时暂停后台轮询，visibilitychange 恢复可见后立即继续拉取", async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  let calls = 0;
  const fetchImpl: FetchImplementation = () => {
    calls += 1;
    const lines = calls === 1 ? ["visible-line-1"] : calls === 2 ? ["resumed-line-2"] : [];
    return Promise.resolve(
      Response.json({
        chunk: {
          status: "available",
          offset: (calls - 1) * 16,
          next_offset: calls * 16,
          total_bytes: calls * 16,
          lines,
          has_more: false,
        },
      }),
    );
  };

  const client = createAccountClient({ fetchImpl, onUnauthorized: () => undefined });
  const runningJob: Job = { ...job, job_id: "92", type_name: "tool_run", state: "running" };
  expect(
    render(
      <AccountClientProvider client={client}>
        <ToolStreamLog job={runningJob} />
      </AccountClientProvider>,
    ),
  ).toBeTruthy();

  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
  expect(screen.getByText("visible-line-1")).toBeTruthy();
  expect(calls).toBe(1);

  Object.defineProperty(document, "hidden", { configurable: true, value: true });
  document.dispatchEvent(new Event("visibilitychange"));

  await act(async () => {
    await vi.advanceTimersByTimeAsync(10_000);
  });
  expect(calls).toBe(1);

  Object.defineProperty(document, "hidden", { configurable: true, value: false });
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.advanceTimersByTimeAsync(0);
  });
  expect(screen.getByText("resumed-line-2")).toBeTruthy();
  expect(calls).toBe(2);
});

it("验证契约：关闭自动滚底期间新输出缓冲区上限为 MAX_RENDERED_LINES（2000 行），重开后仅保留最新 2000 行", async () => {
  let step = 0;
  const fetchImpl: FetchImplementation = () => {
    step += 1;
    if (step === 1) {
      return Promise.resolve(
        Response.json({
          chunk: {
            status: "available",
            offset: 0,
            next_offset: 32,
            total_bytes: 32,
            lines: ["before-pause-1", "before-pause-2"],
            has_more: false,
          },
        }),
      );
    }
    if (step === 2) {
      return Promise.resolve(
        Response.json({
          chunk: {
            status: "available",
            offset: 32,
            next_offset: 50000,
            total_bytes: 90000,
            lines: Array.from({ length: 1500 }, (_, idx) => `paused-${String(idx + 1)}`),
            has_more: true,
          },
        }),
      );
    }
    if (step === 3) {
      return Promise.resolve(
        Response.json({
          chunk: {
            status: "available",
            offset: 50000,
            next_offset: 90000,
            total_bytes: 90000,
            lines: Array.from({ length: 1200 }, (_, idx) => `paused-${String(idx + 1501)}`),
            has_more: false,
          },
        }),
      );
    }
    return Promise.resolve(
      Response.json({
        chunk: {
          status: "available",
          offset: 90000,
          next_offset: 90000,
          total_bytes: 90000,
          lines: [],
          has_more: false,
        },
      }),
    );
  };

  const client = createAccountClient({ fetchImpl, onUnauthorized: () => undefined });
  const runningJob: Job = { ...job, job_id: "93", type_name: "tool_run", state: "running" };
  const view = render(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={runningJob} />
    </AccountClientProvider>,
  );

  expect(await screen.findByText("before-pause-2")).toBeTruthy();
  fireEvent.click(screen.getByRole("switch", { name: "自动滚底" }));

  // 触发暂停态两轮连续分片（合计 2700 行，超过 MAX_RENDERED_LINES = 2000）
  view.rerender(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={{ ...runningJob, state: "cancelling" }} />
    </AccountClientProvider>,
  );
  await waitFor(() => {
    expect(step).toBeGreaterThanOrEqual(3);
  });
  expect(screen.getByText("已暂停滚底（有新输出）")).toBeTruthy();
  expect(screen.getByText("before-pause-1")).toBeTruthy();
  expect(screen.queryByText("paused-2700")).toBeNull();

  // 重新开启自动滚底后，旧暂停输出已按 2000 行上限淘汰前 700 行，仅保留 paused-701..paused-2700
  fireEvent.click(screen.getByRole("switch", { name: "自动滚底" }));
  expect(await screen.findByText("paused-2700")).toBeTruthy();
  expect(screen.getByText("paused-701")).toBeTruthy();
  expect(screen.queryByText("paused-700")).toBeNull();
  expect(screen.queryByText("before-pause-1")).toBeNull();
  const logBox = screen.getByRole("log", { name: "工具流式日志" });
  expect(logBox.children).toHaveLength(MAX_RENDERED_LINES);
});

it("验证契约：工具运行失败或 preflight 结束后醒目展示阶段、退出码与末尾关键报错摘要", async () => {
  const fetchImpl: FetchImplementation = () =>
    Promise.resolve(
      Response.json({
        chunk: {
          status: "available",
          offset: 0,
          next_offset: 160,
          total_bytes: 160,
          lines: [
            "2026-12-09T00:00:01Z stdout tool│loading dataset...",
            "2026-12-09T00:00:02Z stderr tool│ValueError: missing video episode_000001.mp4",
            "2026-12-09T00:00:03Z stderr tool│FATAL: conversion aborted",
          ],
          has_more: false,
        },
      }),
    );

  const client = createAccountClient({ fetchImpl, onUnauthorized: () => undefined });
  const baseSummary = completedJob.summary;
  if (!baseSummary) throw new Error("completedJob 缺少 summary");
  const failedJob: Job = {
    ...completedJob,
    job_id: "94",
    type_name: "tool_run_gpu",
    progress: {
      stage_index: 1,
      stage_count: 2,
      stage_name: "运行独立工具",
      done: 0,
      total: null,
      unit: "阶段",
      total_items: 0,
      failed_items: 1,
      warning_count: 0,
    },
    summary: {
      ...baseSummary,
      outcome: "failed",
      aborted: true,
      tool_exit_code: 2,
    },
    diagnostics: [
      {
        error_count: 1,
        warning_count: 0,
        source: "tool",
        rule: "PROCESS_NONZERO_EXIT",
        total: 1,
        samples: [
          {
            level: "error",
            category: "external",
            stage: "运行独立工具",
            source: "tool",
            objects: [],
            rule: "PROCESS_NONZERO_EXIT",
            actual: "工具以退出码 2 结束",
            expected: "退出码 0",
            consequence: "本次转换失败",
            next_step: "检查缺失视频文件后重试",
            error_chain: [],
          },
        ],
      },
    ],
  };

  render(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={failedJob} />
    </AccountClientProvider>,
  );

  expect(await screen.findByText("执行失败 · 阶段：运行独立工具 · 退出码 2")).toBeTruthy();
  expect(screen.getByText("工具以退出码 2 结束")).toBeTruthy();
  const tailBox = screen.getByLabelText("末尾关键输出摘要");
  expect(tailBox.textContent).toContain("ValueError: missing video episode_000001.mp4");
  expect(tailBox.textContent).toContain("FATAL: conversion aborted");

  cleanup();

  // preflight 结束同样展示阶段与末尾输出摘要。
  const preflightJob: Job = {
    ...completedJob,
    job_id: "95",
    type_name: "tool_preflight",
    summary: {
      ...baseSummary,
      outcome: "succeeded",
      aborted: false,
      tool_exit_code: 0,
      progress: {
        stage_index: 1,
        stage_count: 1,
        stage_name: "执行只读预检",
        done: 1,
        total: 1,
        unit: "命令",
        total_items: 1,
        failed_items: 0,
        warning_count: 0,
      },
    },
  };
  render(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={preflightJob} />
    </AccountClientProvider>,
  );
  expect(await screen.findByText("只读预检已完成 · 阶段：执行只读预检 · 退出码 0")).toBeTruthy();
  expect(screen.getByLabelText("末尾关键输出摘要").textContent).toContain("loading dataset...");
});

it("验证契约：流式日志支持仅看 stderr/报错筛选与从 offset=0 顺序拉片下载完整日志", async () => {
  const requestedOffsets: number[] = [];
  const fetchImpl: FetchImplementation = (request) => {
    const url = new URL(request.url);
    const offset = Number(url.searchParams.get("offset") ?? "0");
    requestedOffsets.push(offset);
    if (offset === 0) {
      return Promise.resolve(
        Response.json({
          chunk: {
            status: "available",
            offset: 0,
            next_offset: 120,
            total_bytes: 240,
            lines: [
              "2026-12-10T00:00:01Z stdout tool│step 1 ok",
              "2026-12-10T00:00:02Z stderr tool│Traceback: bad frame 7",
            ],
            has_more: true,
          },
        }),
      );
    }
    return Promise.resolve(
      Response.json({
        chunk: {
          status: "available",
          offset: 120,
          next_offset: 240,
          total_bytes: 240,
          lines: [
            "2026-12-10T00:00:03Z stdout tool│step 2 ok",
            "2026-12-10T00:00:04Z stdout tool│ERROR: checksum mismatch",
          ],
          has_more: false,
        },
      }),
    );
  };

  let downloadedText = "";
  const createUrlSpy = vi.fn((blob: Blob) => {
    void blob.text().then((text) => {
      downloadedText = text;
    });
    return "blob:mock-job-log";
  });
  const revokeUrlSpy = vi.fn();
  vi.stubGlobal(
    "URL",
    Object.assign(URL, { createObjectURL: createUrlSpy, revokeObjectURL: revokeUrlSpy }),
  );
  const anchorClickSpy = vi
    .spyOn(HTMLAnchorElement.prototype, "click")
    .mockImplementation(() => undefined);

  const client = createAccountClient({ fetchImpl, onUnauthorized: () => undefined });
  render(
    <AccountClientProvider client={client}>
      <ToolStreamLog job={{ ...completedJob, job_id: "96" }} />
    </AccountClientProvider>,
  );

  try {
    expect(await screen.findByText(/ERROR: checksum mismatch/)).toBeTruthy();
    const logBox = screen.getByRole("log", { name: "工具流式日志" });
    expect(logBox.textContent).toContain("step 1 ok");
    expect(logBox.textContent).toContain("step 2 ok");

    // 开启「仅看 stderr / 报错」后隐藏普通 stdout，仅保留 stderr 与报错关键词行。
    fireEvent.click(screen.getByRole("switch", { name: "仅看 stderr / 报错" }));
    expect(logBox.textContent).not.toContain("step 1 ok");
    expect(logBox.textContent).not.toContain("step 2 ok");
    expect(logBox.textContent).toContain("Traceback: bad frame 7");
    expect(logBox.textContent).toContain("ERROR: checksum mismatch");
    expect(screen.getByText(/筛选后 2 \/ 4 行/)).toBeTruthy();

    // 点击「下载完整日志」从 offset=0 顺序拉取全部分片并导出完整全文。
    requestedOffsets.length = 0;
    fireEvent.click(screen.getByRole("button", { name: "下载完整日志" }));
    await waitFor(() => {
      expect(createUrlSpy).toHaveBeenCalledTimes(1);
      expect(downloadedText).toContain("step 1 ok");
      expect(downloadedText).toContain("ERROR: checksum mismatch");
    });
    expect(requestedOffsets).toEqual([0, 120]);
  } finally {
    anchorClickSpy.mockRestore();
  }
});
