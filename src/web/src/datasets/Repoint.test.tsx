// M1-09 页面验收：真实路由和 HTTP 边界验证。
import { describe, it, expect } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { mountPage } from "../scheduling/pageTestSupport";
import { account, problemResponse } from "../accounts/testSupport";
import { repointFetch, repointPreview, oldPrefix, newPrefix } from "./repointTestSupport";

describe("改指向与移除撤回入口的页面契约", () => {
  // 验证详情入口、前缀表单和逐处替换预览，确认前不提交写入。
  it("详情进入改指向，展示字段计数、正文替换与原本缺失的路径", async () => {
    const requests: Request[] = [];
    const page = mountPage('/datasets?selected="按任务/libero_10"', repointFetch(requests));
    try {
      fireEvent.click(await screen.findByRole("button", { name: "改指向" }));
      expect(screen.getByRole("textbox", { name: "旧前缀" })).toHaveProperty("value", oldPrefix);
      expect(screen.getByRole("combobox", { name: "选择现有链接目标" })).toBeTruthy();
      fireEvent.change(screen.getByRole("textbox", { name: "新前缀" }), {
        target: { value: newPrefix },
      });
      fireEvent.click(screen.getByRole("button", { name: "预览改指向" }));
      const report = await screen.findByRole("region", { name: "导航写入预览差异" });
      expect(within(report).getByText("tasks[].notes[]")).toBeTruthy();
      expect(within(report).getByText("tasks[0].notes[0]")).toBeTruthy();
      expect(within(report).getByText(newPrefix)).toBeTruthy();
      expect(await screen.findByRole("region", { name: "旧位置原本不存在" })).toBeTruthy();
      expect(
        requests.filter((r) => new URL(r.url).pathname === "/api/navigation/writes"),
      ).toHaveLength(0);
      const sent = requests.find(
        (r) => new URL(r.url).pathname === "/api/datasets/repoint-previews",
      );
      expect(await sent?.clone().json()).toEqual({
        dataset_id: "dataset-14",
        old_prefix: oldPrefix,
        new_prefix: newPrefix,
      });
    } finally {
      page.close();
    }
  });
  // 验证存在并发排队作业时展示非阻塞警告，无需逐条勾选即可直接点击确认，且瞬时报错后可直接重试。
  it("确认改指向在有排队作业时展示非阻塞提示并可直接提交，瞬时报错后可重试", async () => {
    const requests: Request[] = [];
    let writes = 0;
    const page = mountPage(
      '/datasets?selected="按任务/libero_10"',
      repointFetch(requests, (request) => {
        const path = new URL(request.url).pathname;
        if (path === "/api/navigation/previews/301") {
          return Response.json({
            ...repointPreview,
            queued_jobs: [
              { job_id: "501", dataset_ids: ["dataset-14"] },
              { job_id: "502", dataset_ids: ["dataset-14"] },
            ],
          });
        }
        if (path === "/api/navigation/writes" && writes++ === 0) {
          return problemResponse(502);
        }
        return undefined;
      }),
    );
    try {
      fireEvent.click(await screen.findByRole("button", { name: "改指向" }));
      fireEvent.change(screen.getByRole("textbox", { name: "新前缀" }), {
        target: { value: newPrefix },
      });
      fireEvent.click(screen.getByRole("button", { name: "预览改指向" }));
      const confirm = await screen.findByRole("button", { name: "确认导航写入" });
      expect(screen.getByText("当前有相关作业在队列中，提交后将按顺序排队执行")).toBeTruthy();
      expect(screen.getByRole("link", { name: "作业 #501" }).getAttribute("href")).toBe(
        "/jobs/501",
      );
      expect(screen.getByRole("link", { name: "作业 #502" }).getAttribute("href")).toBe(
        "/jobs/502",
      );
      expect(screen.queryByRole("checkbox", { name: /确认排队作业/ })).toBeNull();
      expect(confirm).toHaveProperty("disabled", false);

      // 第一次提交遇到 502 后不锁死按钮，再次点击可直接成功。
      fireEvent.click(confirm);
      await waitFor(() => {
        expect(writes).toBe(1);
        expect(confirm).toHaveProperty("disabled", false);
      });
      fireEvent.click(confirm);
      expect(await screen.findByRole("region", { name: "修改指向 #402" })).toBeTruthy();
      expect(page.router.state.location.pathname).toBe("/datasets");
      const sent = requests.filter((r) => new URL(r.url).pathname === "/api/navigation/writes");
      expect(sent).toHaveLength(2);
      expect(await sent[1]?.clone().json()).toEqual({
        preview_job_id: "301",
        acknowledged_queue_job_ids: ["501", "502"],
      });
    } finally {
      page.close();
    }
  });
  // 验证契约：写导航层作业详情和操作日志保留记录，但不再提供撤回入口。
  it("作业详情及操作日志中的写导航层作业没有撤回入口", async () => {
    const requests: Request[] = [];
    const page = mountPage("/jobs/401", repointFetch(requests));
    try {
      expect(await screen.findByRole("heading", { name: "写导航层 #401" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: /撤回/ })).toBeNull();
      expect(screen.queryByRole("link", { name: /撤回/ })).toBeNull();
      expect(requests.filter((request) => request.method === "POST")).toHaveLength(0);
    } finally {
      page.close();
    }
    const logs = mountPage(
      "/audit/operations",
      repointFetch(requests, (request) => {
        const path = new URL(request.url).pathname;
        if (path === "/api/auth/me") return Response.json({ ...account, role: "administrator" });
        if (path === "/api/audit/retention") return Response.json({ days: 30 });
        if (path === "/api/audit/operations")
          return Response.json({
            items: [
              {
                log_id: "11",
                occurred_at: "2026-10-30T07:00:00Z",
                actor: { account_id: "1", name: "甲", deleted: false },
                target: {
                  kind: "navigation_write",
                  object_id: "401",
                  name: "写导航层 #401",
                  deleted: false,
                },
                operation: "repoint_dataset",
                result: "success",
                failure_category: null,
                request_id: null,
                source_ip: null,
                details: { version: 1, before: {}, after: { change_record_id: "401" } },
              },
              {
                log_id: "12",
                occurred_at: "2026-10-30T07:00:00Z",
                actor: { account_id: "1", name: "甲", deleted: false },
                target: {
                  kind: "navigation_write",
                  object_id: "402",
                  name: "写导航层 #402",
                  deleted: false,
                },
                operation: "edit_dataset_fields",
                result: "success",
                failure_category: null,
                request_id: null,
                source_ip: null,
                details: { version: 1, before: {}, after: { change_record_id: "402" } },
              },
            ],
            next_cursor: null,
          });
        return undefined;
      }),
    );
    try {
      expect(await screen.findByText("写导航层 #401")).toBeTruthy();
      expect(screen.getByText("写导航层 #402")).toBeTruthy();
      expect(screen.queryByRole("link", { name: /撤回/ })).toBeNull();
      expect(screen.queryByRole("button", { name: /撤回/ })).toBeNull();
    } finally {
      logs.close();
    }
  });
});

// 验证契约（P0-6）：auto_apply 预览完成后若未查到后继 nav_write_apply 作业，禁止静默关闭弹窗谎报成功，必须展示红色错误 Alert 与作业列表链接，且按 limit=50 查询。
it("自动生效未查到后继写作业时保持弹窗打开并展示明确错误与作业列表入口", async () => {
  const requests: Request[] = [];
  const page = mountPage(
    '/datasets?selected="按任务/libero_10"',
    repointFetch(requests, (request) => {
      if (new URL(request.url).pathname === "/api/jobs") {
        return Response.json({ items: [], next_cursor: null });
      }
      return undefined;
    }),
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "改指向" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "新前缀" }), {
      target: { value: newPrefix },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存并立即生效" }));
    expect(
      await within(dialog).findByText(
        "预览已完成，但未找到自动派发的导航写入作业，请前往作业列表核查或手动确认写入",
      ),
    ).toBeTruthy();
    expect(within(dialog).getByRole("link", { name: "前往作业列表" }).getAttribute("href")).toBe(
      "/jobs",
    );
    expect(dialog.className).not.toContain("ant-zoom-leave");
    const followupReq = requests.find((r) => new URL(r.url).pathname === "/api/jobs");
    expect(new URL(followupReq?.url ?? "").searchParams.get("limit")).toBe("50");
  } finally {
    page.close();
  }
});

// 验证修改前缀后立刻丢弃旧预览，不能把新表单与旧报告一起确认。
it("修改前缀立即取消旧预览确认资格", async () => {
  const requests: Request[] = [];
  const page = mountPage('/datasets?selected="按任务/libero_10"', repointFetch(requests));
  try {
    fireEvent.click(await screen.findByRole("button", { name: "改指向" }));
    fireEvent.change(screen.getByRole("textbox", { name: "新前缀" }), {
      target: { value: newPrefix },
    });
    fireEvent.click(screen.getByRole("button", { name: "预览改指向" }));
    expect(await screen.findByRole("button", { name: "确认导航写入" })).toBeTruthy();
    fireEvent.change(screen.getByRole("textbox", { name: "新前缀" }), {
      target: { value: newPrefix + "/changed" },
    });
    expect(screen.queryByRole("button", { name: "确认导航写入" })).toBeNull();
    expect(
      requests.filter((request) => new URL(request.url).pathname === "/api/navigation/writes"),
    ).toHaveLength(0);
  } finally {
    page.close();
  }
});

// 验证按格式入口不提前发规范入口请求，点击改指向打开弹窗后才按需加载，且可关闭重置表单。
it("按格式详情打开改指向弹窗时才从规范入口加载链接目标，取消关闭后重置状态", async () => {
  const { detail, formatEntry } = await import("./testSupport");
  const requests: Request[] = [];
  const page = mountPage(
    '/datasets?selected="按格式/lerobot/2.1/libero_10"',
    repointFetch(requests, (request) => {
      const url = new URL(request.url);
      if (
        url.pathname === "/api/datasets/detail" &&
        url.searchParams.get("entry_path") === formatEntry.entry_path
      )
        return Response.json({ ...detail, entry: formatEntry, links: [] });
      return undefined;
    }),
  );
  try {
    const openButton = await screen.findByRole("button", { name: "改指向" });
    // 未打开弹窗时不提前请求规范入口，也不在详情页头闪加载 Alert。
    expect(screen.queryByText("正在读取规范入口的链接目标")).toBeNull();
    expect(
      requests.some((request) => {
        const url = new URL(request.url);
        return (
          url.pathname === "/api/datasets/detail" &&
          url.searchParams.get("entry_path") === "按任务/libero_10"
        );
      }),
    ).toBe(false);
    fireEvent.click(openButton);
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByRole("textbox", { name: "旧前缀" })).toHaveProperty(
      "value",
      oldPrefix,
    );
    expect(
      requests.some((request) => {
        const url = new URL(request.url);
        return (
          url.pathname === "/api/datasets/detail" &&
          url.searchParams.get("entry_path") === "按任务/libero_10"
        );
      }),
    ).toBe(true);
    fireEvent.change(within(dialog).getByRole("textbox", { name: "新前缀" }), {
      target: { value: newPrefix },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    await waitFor(() => {
      expect(dialog.className).toContain("ant-zoom-leave");
    });
    // 再次打开弹窗，新前缀已重置为空。
    fireEvent.click(openButton);
    const reopened = await screen.findByRole("dialog");
    await waitFor(() => {
      expect(within(reopened).getByRole("textbox", { name: "新前缀" })).toHaveProperty("value", "");
    });
  } finally {
    page.close();
  }
});

// 验证契约：改指向弹窗主按钮“保存并立即生效”提交 auto_apply: true，后台写入终态后自动刷新详情并关闭弹窗。
it("点击保存并立即生效提交 auto_apply: true，写入完成后刷新详情并关闭弹窗", async () => {
  const { writeJob } = await import("./repointTestSupport");
  const requests: Request[] = [];
  let applied = false;
  const page = mountPage(
    '/datasets?selected="按任务/libero_10"',
    repointFetch(requests, (request) => {
      const path = new URL(request.url).pathname;
      if (path === "/api/jobs") {
        return Response.json({ items: [writeJob], next_cursor: null });
      }
      if (path === "/api/jobs/401") {
        applied = true;
        return Response.json(writeJob);
      }
      return undefined;
    }),
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "改指向" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "新前缀" }), {
      target: { value: newPrefix },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "保存并立即生效" }));
    await waitFor(() => {
      expect(applied).toBe(true);
      expect(dialog.className).toContain("ant-zoom-leave");
    });
    const sent = requests.find((r) => new URL(r.url).pathname === "/api/datasets/repoint-previews");
    expect(await sent?.clone().json()).toEqual({
      dataset_id: "dataset-14",
      old_prefix: oldPrefix,
      new_prefix: newPrefix,
      auto_apply: true,
    });
  } finally {
    page.close();
  }
});

// 验证契约：手动预览后点击「确认写入」，作业卡片展示排队等待原因与 done/total，写作业成功完成时自动关闭弹窗。
it("手动确认改指向在卡片展示等待原因与总数进度，后台写作业完成后自动关闭弹窗", async () => {
  const { writeJob } = await import("./repointTestSupport");
  const requests: Request[] = [];
  let writeFinished = false;
  const queuedWithProgress = {
    ...writeJob,
    job_id: "402",
    state: "queued" as const,
    wait_reason: "navigation_lock" as const,
    summary: null,
    progress: {
      stage_index: 1,
      stage_count: 1,
      stage_name: "写入导航层",
      done: 1,
      total: 2,
      unit: "步",
      total_items: 1,
      failed_items: 0,
      warning_count: 0,
    },
  };
  const page = mountPage(
    '/datasets?selected="按任务/libero_10"',
    repointFetch(requests, (request) => {
      const path = new URL(request.url).pathname;
      if (path === "/api/jobs/402") {
        return Response.json(writeFinished ? { ...writeJob, job_id: "402" } : queuedWithProgress);
      }
      return undefined;
    }),
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "改指向" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("textbox", { name: "新前缀" }), {
      target: { value: newPrefix },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "预览改指向" }));
    fireEvent.click(await within(dialog).findByRole("button", { name: "确认导航写入" }));
    expect(dialog.className).not.toContain("ant-zoom-leave");

    const card = await screen.findByRole("region", { name: "修改指向 #402" });
    expect(await within(card).findByText("排队中 · 等待导航层写锁")).toBeTruthy();
    expect(within(card).getByText("写入导航层：1/2 步")).toBeTruthy();

    writeFinished = true;
    await waitFor(
      () => {
        expect(dialog.className).toContain("ant-zoom-leave");
      },
      { timeout: 4500 },
    );
  } finally {
    page.close();
  }
});
