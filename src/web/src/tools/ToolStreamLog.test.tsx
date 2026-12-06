// 增量流式日志面板回归契约测试：验证作业状态从 queued -> running -> completed 流转时不重置 offset 导致日志翻倍。
import { cleanup, render, screen, waitFor } from "@testing-library/react";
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
