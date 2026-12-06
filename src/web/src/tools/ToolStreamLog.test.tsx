// 增量流式日志面板回归契约测试：验证作业状态从 queued -> running -> completed 流转时不重置 offset 导致日志翻倍。
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { AccountClientProvider } from "../accounts/runtime";
import { createAccountClient } from "../api/accounts";
import type { FetchImplementation } from "../api/client";
import type { Job } from "../api/jobs";
import { completedJob, job } from "../jobs/testSupport";
import { ToolStreamLog } from "./ToolStreamLog";

afterEach(() => {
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
