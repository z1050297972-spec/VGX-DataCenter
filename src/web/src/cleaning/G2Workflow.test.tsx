// 真实详情入口 + HTTP 替身：验证请求字段、可见报告、图片引用及确认状态。
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { mountPage } from "../scheduling/pageTestSupport";
import { detail, datasetFetch, taskEntry } from "../datasets/testSupport";
import { job } from "../jobs/testSupport";
import { account } from "../accounts/testSupport";
import type { components } from "../api/schema";
type Report = components["schemas"]["FrozenReport"];
const base = "/api/agibot-workflows";
const digest = "1".repeat(64);
const report: Report = {
  dataset_id: "dataset-14",
  preview_id: "71",
  depth: "remove",
  version: "v2.1",
  digest,
  source_scope: [["input", "registered"]],
  diagnostics: [],
  tasks: [
    {
      task_key: "task_1",
      proposed_dir: "搬运",
      executable: true,
      depth: "remove",
      depth_action: "去除深度",
      robot_model: "g2a",
      config_digest: digest,
      diagnostics: [],
      subsets: [
        {
          relative_dir: "sub/data",
          source_ids: ["input"],
          inputs: ["extracted"],
          preparation: "direct",
          diagnostics: [],
          episodes: [
            {
              source_episode: 3,
              status: "ok",
              before: 4,
              after: 2,
              kept: [2, 3],
              diagnostics: [],
              intervals: [
                {
                  action: "cut",
                  first: 0,
                  last: 1,
                  source_seconds: [0, 0.03],
                  reason: "首段静止",
                  sheet_id: "image-one",
                  diagnostics: [],
                },
              ],
            },
          ],
        },
      ],
    },
  ],
};
type Mode = "restore" | "running" | "ready" | "empty" | "expired" | "missing";
function fixtureReport(mode: Mode) {
  const copy = structuredClone(report);
  if (mode === "empty") copy.tasks = [];
  if (mode === "missing") {
    const interval = copy.tasks[0]?.subsets[0]?.episodes[0]?.intervals[0];
    if (!interval) throw new Error("夹具缺少区间");
    interval.sheet_id = null;
    interval.diagnostics = [
      {
        error_chain: [],
        level: "warning",
        category: "input",
        stage: "复核",
        source: "平台",
        objects: [],
        rule: "missing",
        actual: "缺少手腕相机",
        expected: "六路",
        consequence: "无法复核",
        next_step: "补充",
      },
    ];
  }
  return copy;
}
const respond = (data: unknown, status = 200) => Promise.resolve(Response.json(data, { status }));
function datasetResponse(path: string, mode: Mode) {
  if (path.endsWith("/g2-tasks"))
    return respond([
      { task_key: "task_1", label: "搬运任务", source_count: 2, formats: ["archives"] },
    ]);
  if (path.endsWith("/g2-latest"))
    return respond({
      preview_id: mode === "restore" ? "71" : null,
      edit_id: null,
      confirmation_id: null,
      execution_id: null,
    });
  return undefined;
}
function workflowResponse(path: string, mode: Mode) {
  if (path === `${base}/tasks/78/recheck`) return respond({ ...job, job_id: "89" }, 201);
  if (path === "/api/jobs/conversion-ingest") return respond({ ...job, job_id: "88" }, 201);
  if (path.endsWith("/datasets/dataset-14/previews")) return respond({ ...job, job_id: "71" }, 201);
  if (["/api/jobs/71", "/api/jobs/72", "/api/jobs/73"].includes(path))
    return respond({
      ...job,
      state: mode === "running" ? "running" : "completed",
      summary: { outcome: "succeeded" },
    });
  if (path === `${base}/previews/71`) return respond(fixtureReport(mode));
  if (path.endsWith("/confirm")) return confirmResponse(mode);
  if (path.endsWith("/confirmations/72/execution")) return respond("73");
  if (path.endsWith("/executions/73/tasks")) return respond(taskResults);
  return undefined;
}
function confirmResponse(mode: Mode) {
  return mode === "expired"
    ? respond({ detail: "expired" }, 409)
    : respond({ ...job, job_id: "72" }, 201);
}
const taskResults = ["blocked", "failed", "awaiting_warning", "ingested"].map((status, i) => ({
  task_key: `任务${String(i)}`,
  status,
  checks: [],
  diagnostics: [],
  ingest_preview_id: status === "awaiting_warning" ? "79" : null,
  recheck_job_id: status === "failed" ? "78" : null,
  dataset_id: status === "ingested" ? "dataset-ingested-3" : null,
}));

afterEach(() => {
  vi.useRealTimers();
});
function mount(mode: Mode = "ready", override?: (path: string) => Promise<Response> | undefined) {
  const requests: Request[] = [];
  const fallback = datasetFetch([]);
  const page = mountPage(
    `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
    (req) => {
      const path = new URL(req.url).pathname;
      if (path === "/api/auth/me") return respond(account);
      if (path === "/api/datasets/detail")
        return respond({ ...detail, entry: { ...taskEntry, name: "AgiBot World 2026" } });
      if (path.startsWith(base) || path === "/api/jobs/conversion-ingest")
        requests.push(req.clone());
      return (
        override?.(path) ??
        datasetResponse(path, mode) ??
        workflowResponse(path, mode) ??
        fallback(req)
      );
    },
  );
  return { ...page, requests };
}
async function openDrawer() {
  fireEvent.click(await screen.findByRole("button", { name: "World 2026 清洗与转换" }));
}
async function start() {
  if (!screen.queryByRole("dialog")) await openDrawer();
  fireEvent.click(await screen.findByLabelText("去除深度"));
  const submit = screen.getByRole("button", { name: "生成整份预览" });
  await waitFor(() => {
    expect(submit).toHaveProperty("disabled", false);
  });
  fireEvent.click(submit);
}
it("G1：必须明确深度，提交只含 keep/remove，且以 100% 全屏工作台展示", async () => {
  const page = mount("running");
  try {
    await openDrawer();
    const dialog = await screen.findByRole("dialog");
    expect(dialog.closest<HTMLElement>(".ant-drawer-content-wrapper")?.style.width).toBe("100%");
    expect(dialog.querySelector(".cleaning-workbench")).not.toBeNull();
    const submit = await screen.findByRole("button", { name: "生成整份预览" });
    expect(submit).toHaveProperty("disabled", true);
    expect(
      within(screen.getByRole("radiogroup", { name: "深度策略" })).getAllByRole("radio"),
    ).toHaveLength(2);
    expect(screen.getByLabelText("保留深度")).toHaveProperty("checked", true);
    await start();
    await waitFor(() => {
      expect(page.requests.filter((r) => r.method === "POST").length).toBe(1);
    });
    expect(await page.requests.find((r) => r.method === "POST")?.json()).toEqual({
      depth: "remove",
      auto_confirm: false,
      output_root: "nas_platform",
    });
  } finally {
    page.close();
  }
});
it("G3/G4：展示完整源集、拟名、区间及保留序列", async () => {
  const page = mount();
  try {
    await start();
    expect(await screen.findByText("task_1 → 搬运")).toBeTruthy();
    fireEvent.click(screen.getByText(/原集 3/));
    for (const text of ["sub/data", "原集 3", "[0, 1]", "0 – 0.03 秒", "2–3（共 2 帧）"])
      expect(screen.getByText(text, { exact: false })).toBeTruthy();
  } finally {
    page.close();
  }
});
it("G8：仅使用当前报告图片 URL，缺图明确原因", async () => {
  const page = mount();
  try {
    await start();
    fireEvent.click(await screen.findByText(/原集 3/));
    expect((await screen.findByRole("img", { name: "六路复核图" })).getAttribute("src")).toBe(
      `${base}/previews/71/${digest}/sheets/image-one`,
    );
  } finally {
    page.close();
  }
  const missing = mount("missing");
  try {
    await start();
    fireEvent.click(await screen.findByText(/原集 3/));
    expect(await screen.findByText("缺少手腕相机")).toBeTruthy();
    expect(screen.queryByRole("img", { name: "六路复核图" })).toBeNull();
  } finally {
    missing.close();
  }
});
it("G9/G11：准备中和全阻断禁确认；过期不替换计划", async () => {
  for (const mode of ["running", "empty", "expired"] as const) {
    const page = mount(mode);
    try {
      await start();
      if (mode === "expired") {
        await screen.findByText("task_1 → 搬运");
        fireEvent.click(screen.getByRole("button", { name: "确认整份报告" }));
        expect(await screen.findByText(/请重新预览/)).toBeTruthy();
        expect(page.requests.filter((r) => r.url.endsWith("/confirm"))).toHaveLength(1);
      } else {
        await screen.findByText(mode === "empty" ? "没有可执行任务" : "正在准备预览", {
          exact: false,
        });
        if (mode === "running") {
          expect(screen.queryByRole("button", { name: "确认整份报告" })).toBeNull();
        } else {
          expect(screen.getByRole("button", { name: "确认整份报告" })).toHaveProperty(
            "disabled",
            true,
          );
        }
      }
    } finally {
      page.close();
    }
  }
});
it("G11/G12：确认只发摘要，独立显示任务的四种结果", async () => {
  const page = mount();
  try {
    await start();
    await screen.findByText("task_1 → 搬运");
    // 验证最终路径预览去掉了多余的 /data，并支持确认前自定义目标路径。
    expect(screen.getByText(/\/mnt\/nas_platform\/agibot_world_2026\/搬运\/sub\//)).toBeTruthy();
    const targetInput = screen.getByLabelText("目标路径");
    fireEvent.change(targetInput, { target: { value: "../escape" } });
    expect(screen.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", true);
    fireEvent.change(targetInput, { target: { value: "agibot_world_2026" } });
    fireEvent.click(screen.getByRole("button", { name: "确认整份报告" }));
    expect(await screen.findByText("任务3：已入库")).toBeTruthy();
    for (const text of ["任务0：预览阻断", "任务1：执行失败", "任务2：等待入库警告确认"])
      expect(screen.getByText(text)).toBeTruthy();
    expect(await page.requests.find((r) => r.url.endsWith("/confirm"))?.json()).toEqual({
      digest,
      output_root: "nas_platform",
      target_dir: "agibot_world_2026",
    });
    expect(page.requests.some((r) => r.url.endsWith("/conversion-ingest"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "确认检查警告并入库" }));
    expect(await screen.findByRole("link", { name: "查看入库作业" })).toHaveProperty(
      "pathname",
      "/jobs/88",
    );
    expect(await page.requests.find((r) => r.url.endsWith("/conversion-ingest"))?.json()).toEqual({
      preview_job_id: "79",
    });
  } finally {
    page.close();
  }
});

it("只复验失败任务的已有暂存，并链接到新作业", async () => {
  const page = mount();
  try {
    await start();
    await screen.findByText("task_1 → 搬运");
    fireEvent.click(screen.getByRole("button", { name: "确认整份报告" }));
    fireEvent.click(await screen.findByRole("button", { name: "复验已有暂存并入库" }));
    expect(await screen.findByRole("link", { name: "查看复验作业" })).toHaveProperty(
      "pathname",
      "/jobs/89",
    );
    const calls = page.requests.filter((r) => r.url.endsWith("/recheck"));
    expect(calls).toHaveLength(1);
    expect(calls[0]?.method).toBe("POST");
    expect(calls[0]?.body).toBeNull();
    expect(page.requests.some((r) => r.url.endsWith("/conversion-ingest"))).toBe(false);
  } finally {
    page.close();
  }
});

it("指定任务时必须选择登记任务，提交包含 task_keys", async () => {
  const page = mount("running");
  try {
    await openDrawer();
    fireEvent.click(await screen.findByLabelText("去除深度"));
    fireEvent.click(screen.getByLabelText("指定任务"));
    const submit = screen.getByRole("button", { name: "生成整份预览" });
    expect(submit).toHaveProperty("disabled", true);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "选择任务" }));
    fireEvent.click(await screen.findByText("搬运任务 · task_1"));
    fireEvent.click(submit);
    await waitFor(() => {
      expect(page.requests.some((r) => r.method === "POST")).toBe(true);
    });
    expect(await page.requests.find((r) => r.method === "POST")?.json()).toEqual({
      depth: "remove",
      auto_confirm: false,
      task_keys: ["task_1"],
      output_root: "nas_platform",
    });
  } finally {
    page.close();
  }
});

function revisedReport(revision: string) {
  const revised = fixtureReport("ready");
  revised.digest = revision;
  const ep = revised.tasks[0]?.subsets[0]?.episodes[0];
  if (!ep) throw new Error("缺少原集夹具");
  Object.assign(ep, { intervals: [], kept: [0, 1, 2, 3], after: 4 });
  return revised;
}

it("从最近预览恢复，编辑与重新冻结期间禁确认，确认使用新摘要", async () => {
  let editing = false,
    finished = false;
  const revision = "2".repeat(64);
  const page = mount("restore", (path) => {
    if (path.endsWith("/edit-intervals")) {
      editing = true;
      return respond({ ...job, job_id: "74" }, 201);
    }
    if (path === "/api/jobs/74")
      return respond({
        ...job,
        state: finished ? "completed" : "running",
        summary: finished ? { outcome: "succeeded" } : null,
        ended_at: null,
      });
    if (path.endsWith("/previews/71") && editing && finished) {
      return respond(revisedReport(revision));
    }
    return undefined;
  });
  try {
    await openDrawer();
    const summary = await screen.findByText(/原集 3/);
    expect(screen.queryByRole("button", { name: "移除区间" })).toBeNull();
    fireEvent.click(summary);
    fireEvent.click(await screen.findByRole("button", { name: "移除区间" }));
    const confirm = () => screen.getByRole("button", { name: "确认整份报告" });
    expect(confirm()).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByRole("button", { name: "重置修改" }));
    expect(confirm()).toHaveProperty("disabled", false);
    fireEvent.click(screen.getByRole("button", { name: "移除区间" }));
    fireEvent.click(screen.getByRole("button", { name: "保存区间调整并重新冻结" }));
    await screen.findByText("正在重新冻结");
    expect(confirm()).toHaveProperty("disabled", true);
    const body: unknown = await page.requests
      .find((r) => r.url.endsWith("/edit-intervals"))
      ?.json();
    expect(body).toEqual({
      digest,
      edits: [{ task_key: "task_1", subset_dir: "sub/data", source_episode: 3, delete_ranges: [] }],
    });
    finished = true;
    await page.cache.invalidateQueries({ queryKey: ["g2-job", "74"] });
    await waitFor(() => {
      expect(confirm()).toHaveProperty("disabled", false);
    });
    fireEvent.click(confirm());
    await waitFor(() => {
      expect(page.requests.some((r) => r.url.endsWith("/confirm"))).toBe(true);
    });
    expect(await page.requests.find((r) => r.url.endsWith("/confirm"))?.json()).toEqual({
      digest: revision,
      output_root: "nas_platform",
      target_dir: "agibot_world_2026",
    });
  } finally {
    page.close();
  }
});

it("抽屉重开时从最新关联恢复确认、执行及逐任务入库结果", async () => {
  let executed = false;
  const page = mount("restore", (path) => {
    if (executed && path.endsWith("/g2-latest"))
      return respond({
        preview_id: "71",
        edit_id: "74",
        confirmation_id: "72",
        execution_id: "73",
      });
    if (path === "/api/jobs/74")
      return respond({ ...job, state: "completed", summary: { outcome: "succeeded" } });
    return undefined;
  });
  try {
    await openDrawer();
    expect(await screen.findByText("task_1 → 搬运")).toBeTruthy();
    const drawer = screen.getByRole("dialog");
    fireEvent.click(within(drawer).getByRole("button", { name: /close|关闭/i }));
    executed = true;
    await openDrawer();
    expect(await screen.findByText("任务3：已入库")).toBeTruthy();
    expect(screen.getByRole("link", { name: "查看执行作业" })).toHaveProperty(
      "pathname",
      "/jobs/73",
    );
    expect(screen.getByText("区间编辑作业")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "确认整份报告" })).toBeNull();
  } finally {
    page.close();
  }
});

it("关闭抽屉时不请求工作流，重开已执行批次先显示复验，再按需查看冻结报告", async () => {
  const page = mount("restore", (path) =>
    path.endsWith("/g2-latest")
      ? respond({ preview_id: "71", confirmation_id: "72", edit_id: null, execution_id: "73" })
      : undefined,
  );
  try {
    await screen.findByRole("button", { name: "World 2026 清洗与转换" });
    expect(page.requests).toHaveLength(0);
    await openDrawer();
    await screen.findByRole("button", { name: "复验已有暂存并入库" });
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: /close/i }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    await openDrawer();
    const retry = await screen.findByRole("button", { name: "复验已有暂存并入库" });
    const view = screen.getByRole("button", { name: "查看冻结报告" });
    expect(retry.compareDocumentPosition(view) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.queryByRole("button", { name: "确认整份报告" })).toBeNull();
    expect(page.requests.filter((r) => r.url.endsWith("/previews/71"))).toHaveLength(0);
    fireEvent.click(view);
    expect(await screen.findByText("task_1 → 搬运")).toBeTruthy();
    expect(screen.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", true);
    expect(page.requests.filter((r) => r.url.endsWith("/previews/71"))).toHaveLength(1);
  } finally {
    page.close();
  }
});

it("同批两个未完成任务可独立重跑，结果刷新后仍可查看各自的新作业", async () => {
  const submitted = new Set<string>();
  const failed = (task_key: string, id: string, canRecheck: boolean) => ({
    task_key,
    status: "failed",
    checks: [],
    diagnostics: [],
    dataset_id: null,
    ingest_preview_id: id,
    recheck_job_id: canRecheck ? id : null,
    retry_job_id: id,
  });
  const page = mount("restore", (path) => {
    if (path.endsWith("/g2-latest"))
      return respond({
        preview_id: "71",
        confirmation_id: "72",
        edit_id: null,
        execution_id: "73",
      });
    if (path.endsWith("/executions/73/tasks"))
      return respond(
        [failed("苹果", "78", true), failed("梨", "80", false)].filter(
          (t) => !submitted.has(t.retry_job_id),
        ),
      );
    for (const [old, fresh] of [
      ["78", "91"],
      ["80", "92"],
    ] as const) {
      if (path === `${base}/tasks/${old}/retry`) {
        submitted.add(old);
        return respond({ ...job, job_id: fresh, resubmitted_from: old }, 201);
      }
    }
    return undefined;
  });
  try {
    await openDrawer();
    const retry = { name: "重新清洗并入库" };
    const rows = await screen.findAllByRole("button", retry);
    const first = rows[0]?.closest("section");
    const second = rows[1]?.closest("section");
    if (!first || !second) throw new Error("应显示两个可重跑的任务");
    expect(within(first).getByRole("button", { name: "复验已有暂存并入库" })).toBeTruthy();
    expect(within(second).queryByRole("button", { name: "复验已有暂存并入库" })).toBeNull();
    fireEvent.click(within(first).getByRole("button", retry));
    await waitFor(() => {
      expect(screen.queryByText("苹果：执行失败")).toBeNull();
    });
    fireEvent.click(screen.getByRole("button", retry));
    await waitFor(() => {
      expect(screen.queryByText("梨：执行失败")).toBeNull();
    });
    expect(
      screen.getAllByRole("link", { name: "查看重跑作业" }).map((a) => a.getAttribute("href")),
    ).toEqual(["/jobs/91", "/jobs/92"]);
    const calls = page.requests.filter((r) => r.url.endsWith("/retry"));
    expect(calls.map((r) => [r.method, new URL(r.url).pathname, r.body])).toEqual([
      ["POST", `${base}/tasks/78/retry`, null],
      ["POST", `${base}/tasks/80/retry`, null],
    ]);
  } finally {
    page.close();
  }
});

it("勾选自动确认时预览请求附带 auto_confirm 与目标目录", async () => {
  const page = mount("running");
  try {
    await openDrawer();
    fireEvent.click(await screen.findByLabelText("去除深度"));
    fireEvent.click(screen.getByLabelText("预览完成后自动确认并执行入库"));
    const submit = screen.getByRole("button", { name: "生成整份预览" });
    await waitFor(() => {
      expect(submit).toHaveProperty("disabled", false);
    });
    fireEvent.click(submit);
    await waitFor(() => {
      expect(page.requests.filter((r) => r.method === "POST").length).toBe(1);
    });
    expect(await page.requests.find((r) => r.method === "POST")?.json()).toEqual({
      depth: "remove",
      output_root: "nas_platform",
      auto_confirm: true,
      target_dir: "agibot_world_2026",
    });
  } finally {
    page.close();
  }
});

it("支持一键确认全部待入库和一键重试全部失败任务", async () => {
  let confirmSeq = 0;
  const recovered: string[] = [];
  const page = mount("restore", (path) => {
    if (path.endsWith("/g2-latest"))
      return respond({
        preview_id: "71",
        confirmation_id: "72",
        edit_id: null,
        execution_id: "73",
      });
    if (path.endsWith("/executions/73/tasks"))
      return respond([
        {
          task_key: "警告A",
          status: "awaiting_warning",
          checks: [],
          diagnostics: [],
          dataset_id: null,
          ingest_preview_id: "79",
          recheck_job_id: null,
          retry_job_id: null,
        },
        {
          task_key: "警告B",
          status: "awaiting_warning",
          checks: [],
          diagnostics: [],
          dataset_id: null,
          ingest_preview_id: "80",
          recheck_job_id: null,
          retry_job_id: null,
        },
        {
          task_key: "失败A",
          status: "failed",
          checks: [],
          diagnostics: [],
          dataset_id: null,
          ingest_preview_id: "81",
          recheck_job_id: "81",
          retry_job_id: "81",
        },
        {
          task_key: "失败B",
          status: "failed",
          checks: [],
          diagnostics: [],
          dataset_id: null,
          ingest_preview_id: "82",
          recheck_job_id: null,
          retry_job_id: "82",
        },
      ]);
    if (path === "/api/jobs/conversion-ingest") {
      confirmSeq += 1;
      return respond({ ...job, job_id: `10${String(confirmSeq)}` }, 201);
    }
    if (path === `${base}/tasks/81/recheck` || path === `${base}/tasks/82/retry`) {
      recovered.push(path);
      return respond({ ...job, job_id: `20${String(recovered.length)}` }, 201);
    }
    return undefined;
  });
  try {
    await openDrawer();
    fireEvent.click(await screen.findByRole("button", { name: "一键确认全部待入库（2）" }));
    expect(await screen.findByText("已批量提交 2 个入库作业")).toBeTruthy();
    const confirmCalls = page.requests.filter(
      (r) => new URL(r.url).pathname === "/api/jobs/conversion-ingest" && r.method === "POST",
    );
    expect(await Promise.all(confirmCalls.map((r) => r.json()))).toEqual([
      { preview_job_id: "79" },
      { preview_job_id: "80" },
    ]);
    fireEvent.click(screen.getByRole("button", { name: "一键重试全部失败任务（2）" }));
    await waitFor(() => {
      expect(recovered).toEqual([`${base}/tasks/81/recheck`, `${base}/tasks/82/retry`]);
    });
  } finally {
    page.close();
  }
});

it("已执行批次未加载冻结报告且仅含终态与失败任务时停止轮询，已入库 dataset_id 可点击跳转", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  let taskFetches = 0;
  const page = mount("restore", (path) => {
    if (path.endsWith("/g2-latest"))
      return respond({
        preview_id: "71",
        confirmation_id: "72",
        edit_id: null,
        execution_id: "73",
      });
    if (path.endsWith("/executions/73/tasks")) {
      taskFetches += 1;
      return respond([
        {
          task_key: "阻断项",
          status: "blocked",
          checks: [],
          diagnostics: [],
          dataset_id: null,
          ingest_preview_id: null,
          recheck_job_id: null,
          retry_job_id: null,
        },
        {
          task_key: "失败项",
          status: "failed",
          checks: [],
          diagnostics: [],
          dataset_id: null,
          ingest_preview_id: "78",
          recheck_job_id: "78",
          retry_job_id: "78",
        },
        {
          task_key: "成功项",
          status: "ingested",
          checks: [],
          diagnostics: [],
          dataset_id: "dataset-g2-new",
          ingest_preview_id: "79",
          recheck_job_id: null,
          retry_job_id: null,
        },
      ]);
    }
    return undefined;
  });
  try {
    await openDrawer();
    const datasetLink = await screen.findByRole("link", { name: "dataset-g2-new" });
    expect(datasetLink.getAttribute("href")).toContain("dataset-g2-new");
    // 等待主执行作业 #73 终态快照就绪后，后续推进时钟不应继续轮询结果接口。
    await waitFor(() => {
      expect(page.cache.getQueryData(["g2-job", "73"])).toBeTruthy();
    });
    const settledFetches = taskFetches;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(25_000);
    });
    expect(taskFetches).toBe(settledFetches);
  } finally {
    page.close();
  }
});

it("G2 开启 auto_confirm 完成预览后自动回查 g2-latest 接管确认与执行进度，重跑新预览严格隔离", async () => {
  let previewCount = 0;
  const page = mount("ready", (path) => {
    if (path.endsWith("/datasets/dataset-14/previews")) {
      previewCount += 1;
      const nextId = previewCount === 1 ? "71" : "95";
      return respond({ ...job, job_id: nextId }, 201);
    }
    if (path.endsWith("/g2-latest")) {
      if (previewCount === 0)
        return respond({
          preview_id: null,
          edit_id: null,
          confirmation_id: null,
          execution_id: null,
        });
      if (previewCount === 1)
        return respond({
          preview_id: "71",
          edit_id: null,
          confirmation_id: "72",
          execution_id: null,
        });
      // 模拟重跑新预览 #95 时，即使旧结果或空关联返回也不会把 #72/#73 串入 #95。
      return respond({
        preview_id: "71",
        edit_id: "74",
        confirmation_id: "72",
        execution_id: "73",
      });
    }
    if (path === "/api/jobs/95")
      return respond({
        ...job,
        job_id: "95",
        state: "completed",
        summary: { outcome: "succeeded" },
      });
    if (path === `${base}/previews/95`)
      return respond({ ...fixtureReport("ready"), preview_id: "95" });
    return undefined;
  });
  try {
    await openDrawer();
    fireEvent.click(await screen.findByLabelText("去除深度"));
    fireEvent.click(screen.getByLabelText("预览完成后自动确认并执行入库"));
    const submit = screen.getByRole("button", { name: "生成整份预览" });
    await waitFor(() => {
      expect(submit).toHaveProperty("disabled", false);
    });
    fireEvent.click(submit);

    expect(await screen.findByText("确认报告作业")).toBeTruthy();
    expect(await screen.findByRole("link", { name: "查看执行作业" })).toHaveProperty(
      "pathname",
      "/jobs/73",
    );
    expect(await screen.findByText("任务3：已入库")).toBeTruthy();

    // 取消自动确认并重跑新预览 #95，验证旧预览 #71 的确认与执行状态彻底清空不串台。
    fireEvent.click(screen.getByLabelText("预览完成后自动确认并执行入库"));
    fireEvent.click(screen.getByRole("button", { name: "生成整份预览" }));
    expect(await screen.findByRole("button", { name: "确认整份报告" })).toHaveProperty(
      "disabled",
      false,
    );
    expect(screen.queryByText("确认报告作业")).toBeNull();
    expect(screen.queryByRole("link", { name: "查看执行作业" })).toBeNull();
    expect(screen.queryByText("任务3：已入库")).toBeNull();
  } finally {
    page.close();
  }
});
