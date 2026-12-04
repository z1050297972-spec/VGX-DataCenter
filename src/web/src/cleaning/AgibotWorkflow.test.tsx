// 从真实详情入口验证深度选择、冻结报告确认和任务终态；只替换 HTTP 传输。
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { expect, it } from "vitest";
import { account } from "../accounts/testSupport";
import { datasetFetch, detail, taskEntry } from "../datasets/testSupport";
import { completedJob, job } from "../jobs/testSupport";
import { mountPage } from "../scheduling/pageTestSupport";

function previewReport(depth: "keep" | "remove") {
  return {
    preview_job_id: "81",
    depth,
    version: "v2.1",
    source: { sources: [{ relative_path: "observations" }] },
    executable_ids: depth === "keep" ? ["327"] : [],
    tasks: [
      {
        task_id: "327",
        task_name: "移动",
        output_dir: "移动",
        robot_model: "G1",
        depth_action: depth,
        preparation: "准备完成",
        before_frames: 5,
        after_frames: 3,
        blockers: depth === "keep" ? [] : [{ actual: "没有可用深度" }],
        episodes: [
          {
            source_episode_id: "2",
            before_frames: 5,
            after_frames: 3,
            blockers: [],
            kept_indices: [2, 3, 4],
            intervals: [
              { action: "cut", first: 0, last: 1, start_ns: 0, end_ns: 10, reason: "首段静止" },
            ],
          },
        ],
      },
    ],
  };
}

async function verifyConfirmAndWarning(
  dialog: HTMLElement,
  confirm: HTMLElement,
  requests: Request[],
) {
  const panel = within(dialog);
  // 验证确认前仍可修改目标路径并拦截非法路径。
  const targetInput = panel.getByLabelText("目标路径");
  fireEvent.change(targetInput, { target: { value: "/bad/abs" } });
  expect(confirm).toHaveProperty("disabled", true);
  fireEvent.change(targetInput, { target: { value: "custom_alpha/v1" } });
  expect(panel.getByText(/\/mnt\/nas_platform\/custom_alpha\/v1\//)).toBeTruthy();
  fireEvent.click(confirm);
  await waitFor(() => {
    expect(requests).toHaveLength(2);
  });
  expect(await requests[1]?.json()).toEqual({
    report_sha256: "a".repeat(64),
    output_root: "nas_platform",
    target_dir: "custom_alpha/v1",
  });
  for (const text of ["已成功入库", "预览阻断", "运行失败", "待入库警告确认"])
    expect(await panel.findByText(new RegExp(text))).toBeTruthy();
  fireEvent.click(panel.getByRole("button", { name: "确认此任务的入库警告" }));
  await waitFor(() => {
    expect(requests).toHaveLength(3);
  });
  expect(await requests[2]?.json()).toEqual({ preview_job_id: "95" });
}

it.each(["keep", "remove"] as const)(
  "整份预览 %s 只提交深度，准备中或零任务不能确认",
  async (depth) => {
    const requests: Request[] = [];
    const fallback = datasetFetch([]);
    const report = previewReport(depth);
    let finish = () => {};
    const ready = new Promise<void>((resolve) => {
      finish = resolve;
    });
    const page = mountPage(
      `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
      async (request) => {
        const path = new URL(request.url).pathname;
        if (path === "/api/auth/me") return Response.json(account);
        if (path === "/api/datasets/detail")
          return Response.json({
            ...detail,
            entry: { ...detail.entry, name: "agibot_world_alpha" },
            sources: [
              {
                ...detail.sources[0],
                format: "agibot_native",
                source_id: "a",
                direct_path: "/tmp/agibot_world_alpha",
              },
            ],
          });
        if (
          [
            "/api/agibot-workflows/datasets/dataset-14/preview",
            "/api/agibot-workflows/81/confirm",
          ].includes(path)
        ) {
          requests.push(request.clone());
          return Response.json(
            { ...job, job_id: path.endsWith("preview") ? "81" : "82" },
            { status: 201 },
          );
        }
        if (path === "/api/jobs/conversion-ingest") {
          requests.push(request.clone());
          return Response.json({ ...job, job_id: "96" }, { status: 201 });
        }
        if (path === "/api/jobs/81") {
          await ready;
          return Response.json({ ...completedJob, job_id: "81" });
        }
        if (path === "/api/jobs/82") return Response.json({ ...completedJob, job_id: "82" });
        if (path === "/api/agibot-workflows/81/report")
          return Response.json({ report, report_sha256: "a".repeat(64) });
        if (path === "/api/agibot-workflows/81/tasks")
          return Response.json(
            ["ingested", "blocked", "failed", "awaiting_warning"].map((status, i) => ({
              task_id: String(i),
              status,
              check_job_id: status === "awaiting_warning" ? "95" : null,
              diagnostics: [],
            })),
          );
        return fallback(request);
      },
    );
    try {
      fireEvent.click(await screen.findByRole("button", { name: "AgiBot 清洗与转换" }));
      const dialog = await screen.findByRole("dialog");
      expect(dialog.closest<HTMLElement>(".ant-drawer-content-wrapper")?.style.width).toBe("100%");
      expect(dialog.querySelector(".cleaning-workbench")).not.toBeNull();
      const panel = within(dialog);
      const preview = panel.getByRole("button", { name: "预览" });
      expect(preview).toHaveProperty("disabled", true);
      expect(panel.queryByRole("spinbutton")).toBeNull();
      expect(panel.queryByRole("checkbox")).toBeNull();
      expect(panel.getAllByRole("radio")).toHaveLength(2);
      expect(panel.getByRole("radio", { name: "保留深度" })).toHaveProperty("checked", true);
      // 等待存储根扫描完成后再提交，确认目标路径与最终输出预览可见。
      expect(await panel.findByText(/\/mnt\/nas_platform\/agibot_world_alpha\//)).toBeTruthy();
      fireEvent.click(
        panel.getByRole("radio", { name: depth === "keep" ? "保留深度" : "去除深度" }),
      );
      fireEvent.click(panel.getByRole("button", { name: "预览" }));
      await panel.findByText(/准备中/);
      expect(panel.queryByRole("button", { name: "确认整份报告" })).toBeNull();
      expect(await requests[0]?.json()).toEqual({ depth, output_root: "nas_platform" });
      finish();
      await panel.findByText("任务 327 · 移动");
      const confirm = panel.getByRole("button", { name: "确认整份报告" });
      if (depth === "remove") {
        expect(confirm).toHaveProperty("disabled", true);
        expect(panel.getByText(/没有可用深度/)).toBeTruthy();
      } else {
        await verifyConfirmAndWarning(dialog, confirm, requests);
      }
      fireEvent.click(
        panel.getByRole("radio", { name: depth === "keep" ? "去除深度" : "保留深度" }),
      );
      expect(panel.queryByText("任务 327 · 移动")).toBeNull();
      expect(panel.queryByRole("button", { name: "确认整份报告" })).toBeNull();
    } finally {
      finish();
      page.close();
    }
  },
);

const workflow = "/api/agibot-workflows";
const dataset = workflow + "/datasets/dataset-14";
const fallback = datasetFetch([]);

// 所有调用都经实际详情页和类型化客户端，只替换 HTTP 传输。
function openAlpha(
  answer: (request: Request, path: string) => Promise<Response> | Response | undefined,
) {
  return mountPage(
    `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
    async (request) => {
      const path = new URL(request.url).pathname;
      if (path === "/api/auth/me") return Response.json(account);
      if (path === "/api/datasets/detail")
        return Response.json({
          ...detail,
          entry: { ...detail.entry, name: "agibot_world_alpha" },
          sources: [
            {
              ...detail.sources[0],
              format: "agibot_native",
              source_id: "a",
              direct_path: "/tmp/agibot_world_alpha",
            },
          ],
        });
      if (path === dataset + "/alpha-tasks")
        return Response.json([
          {
            task_id: "327",
            task_name: "超市取货",
            source_count: 1,
            has_native: true,
            has_archives: false,
            robot_model: "agibot_g1",
          },
          {
            task_id: "475",
            task_name: "灵巧手",
            source_count: 2,
            has_native: true,
            has_archives: true,
            robot_model: "agibot_g1_dexhand",
          },
        ]);
      return answer(request, path) ?? fallback(request);
    },
  );
}

it("指定单个登记任务时发送任务号，准备进度显示实际计数和作业链接", async () => {
  const sent: Request[] = [];
  const page = openAlpha((request, path) => {
    if (path === dataset + "/alpha-latest")
      return Response.json({ preview_job_id: null, edit_job_id: null, confirm_job_id: null });
    if (path === dataset + "/preview") {
      sent.push(request.clone());
      return Response.json({ ...job, job_id: "42" }, { status: 201 });
    }
    if (path === "/api/jobs/42") return Response.json({ ...job, job_id: "42" });
  });
  try {
    fireEvent.click(await screen.findByRole("button", { name: "AgiBot 清洗与转换" }));
    const panel = within(await screen.findByRole("dialog"));
    expect(await panel.findByRole("button", { name: "全量任务（共 2 个）" })).toBeTruthy();
    fireEvent.click(panel.getByRole("radio", { name: "去除深度" }));
    fireEvent.click(panel.getByRole("button", { name: "指定任务" }));
    expect(panel.getByRole("button", { name: "预览" })).toHaveProperty("disabled", true);
    fireEvent.mouseDown(panel.getByRole("combobox", { name: "选择任务" }));
    fireEvent.click(await screen.findByText("327 · 超市取货 · agibot_g1"));
    fireEvent.click(panel.getByRole("button", { name: "预览" }));
    await panel.findByText("2 / 4 条");
    expect(panel.getByRole("link", { name: "查看作业 42" }).getAttribute("href")).toContain(
      "/jobs/42",
    );
    expect(await sent[0]?.json()).toEqual({
      depth: "remove",
      task_ids: ["327"],
      output_root: "nas_platform",
    });
  } finally {
    page.close();
  }
});

function editedReport(published: boolean, confirmed: boolean): Response {
  return Response.json({
    report_sha256: (published ? "b" : "a").repeat(64),
    confirmed,
    report: {
      preview_job_id: "81",
      version: "v2.1",
      depth: "remove",
      source: { sources: [] },
      executable_ids: ["327"],
      tasks: [
        {
          task_id: "327",
          task_name: "移动",
          before_frames: 181,
          after_frames: published ? 181 : 75,
          depth_action: "remove",
          blockers: [],
          episodes: [
            {
              source_episode_id: "1",
              before_frames: 181,
              after_frames: published ? 181 : 75,
              blockers: [],
              kept_indices: Array.from({ length: published ? 181 : 75 }, (_, i) =>
                published ? i : i + 106,
              ),
              intervals: published
                ? []
                : [
                    {
                      action: "cut",
                      first: 0,
                      last: 105,
                      start_ns: 0,
                      end_ns: 3533333299,
                      reason: "静止",
                    },
                  ],
            },
          ],
        },
      ],
    },
  });
}

it("重开恢复冻结报告，编辑期间禁确认，重新冻结后只提交新摘要", async () => {
  const bodies: Request[] = [];
  let published = false;
  let confirmed = false;
  let finish = () => {};
  const completion = new Promise<void>((resolve) => {
    finish = resolve;
  });
  const answer = async (request: Request, path: string) => {
    if (path === dataset + "/alpha-latest")
      return Response.json({
        preview_job_id: "81",
        edit_job_id: published ? "83" : null,
        confirm_job_id: confirmed ? "84" : null,
      });
    if (["/api/jobs/81", "/api/jobs/84"].includes(path))
      return Response.json({ ...completedJob, job_id: path.split("/").at(-1) });
    if (path === workflow + "/81/tasks")
      return Response.json([{ task_id: "327", status: "ingested", diagnostics: [] }]);
    if (path === workflow + "/81/edit-intervals") {
      bodies.push(request.clone());
      return Response.json({ ...job, job_id: "83" }, { status: 201 });
    }
    if (path === "/api/jobs/83") {
      await completion;
      published = true;
      return Response.json({ ...completedJob, job_id: "83" });
    }
    if (path === workflow + "/81/confirm") {
      bodies.push(request.clone());
      confirmed = true;
      return Response.json({ ...job, job_id: "84" }, { status: 201 });
    }
    if (path === workflow + "/81/report") return editedReport(published, confirmed);
    return fallback(request);
  };
  const page = openAlpha(answer);
  try {
    fireEvent.click(await screen.findByRole("button", { name: "AgiBot 清洗与转换" }));
    const panel = within(await screen.findByRole("dialog"));
    fireEvent.click(await panel.findByText(/原集 1 ·/));
    expect(await panel.findByText(/106–180（共 75 帧）/)).toBeTruthy();
    expect(panel.getByText(/0.00 s – 3.53 s · 0 至 3533333299 ns/)).toBeTruthy();
    fireEvent.click(panel.getByRole("button", { name: "移除" }));
    expect(panel.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", true);
    fireEvent.click(panel.getByRole("button", { name: "重置修改" }));
    expect(panel.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", false);
    fireEvent.click(panel.getByRole("button", { name: "移除" }));
    fireEvent.click(panel.getByRole("button", { name: "保存区间调整并重新冻结" }));
    await waitFor(() => {
      expect(bodies).toHaveLength(1);
    });
    expect(await bodies[0]?.json()).toEqual({
      report_sha256: "a".repeat(64),
      edits: [{ task_id: "327", source_episode_id: "1", cut_ranges: [] }],
    });
    expect(panel.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", true);
    finish();
    await panel.findByText(/原集 1 · 181 → 181/);
    fireEvent.click(panel.getByRole("button", { name: "确认整份报告" }));
    await panel.findByText(/已成功入库/);
    expect(await bodies[1]?.json()).toEqual({
      report_sha256: "b".repeat(64),
      output_root: "nas_platform",
      target_dir: "agibot_world_alpha",
    });
  } finally {
    finish();
    page.close();
  }
  // 新挂载没有任何本地 Mutation 状态，只靠 latest 恢复已确认任务及其执行结果。
  const reopened = openAlpha(answer);
  try {
    fireEvent.click(await screen.findByRole("button", { name: "AgiBot 清洗与转换" }));
    const panel = within(await screen.findByRole("dialog"));
    expect(await panel.findByText(/已成功入库/)).toBeTruthy();
    expect(panel.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", true);
  } finally {
    reopened.close();
  }
});

it("自动剔除缺失集时展示保留/剔除汇总且仍允许确认可执行任务", async () => {
  const page = openAlpha((_request, path) => {
    if (path === dataset + "/alpha-latest")
      return Response.json({ preview_job_id: "91", edit_job_id: null, confirm_job_id: null });
    if (path === "/api/jobs/91") return Response.json({ ...completedJob, job_id: "91" });
    if (path === workflow + "/91/report")
      return Response.json({
        report_sha256: "c".repeat(64),
        confirmed: false,
        report: {
          preview_job_id: "91",
          version: "v2.1",
          depth: "remove",
          source: { sources: [] },
          executable_ids: ["327"],
          tasks: [
            {
              task_id: "327",
              task_name: "超市取货",
              output_dir: "pickup__task_327",
              robot_model: "agibot_g1",
              depth_action: "remove",
              preparation: "已准备观测 1 集，自动剔除缺失/异常 1 集（保留 1 集）",
              before_frames: 180,
              after_frames: 150,
              blockers: [],
              episodes: [
                {
                  source_episode_id: "1",
                  before_frames: 180,
                  after_frames: 150,
                  blockers: [],
                  kept_indices: [0, 1, 2],
                  intervals: [],
                },
                {
                  source_episode_id: "9",
                  before_frames: null,
                  after_frames: null,
                  blockers: [{ actual: "没有观测目录" }],
                  kept_indices: null,
                  intervals: [],
                },
              ],
            },
          ],
        },
      });
  });
  try {
    fireEvent.click(await screen.findByRole("button", { name: "AgiBot 清洗与转换" }));
    const panel = within(await screen.findByRole("dialog"));
    expect(await panel.findByText(/保留 1 集，已自动剔除 1 集/)).toBeTruthy();
    expect(panel.getByText("原集 9 · 已自动剔除（不参与转换）")).toBeTruthy();
    expect(panel.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", false);
  } finally {
    page.close();
  }
});

it("Alpha 执行结果支持一键确认全部待入库警告", async () => {
  const confirmed: string[] = [];
  const page = openAlpha((request, path) => {
    if (path === dataset + "/alpha-latest")
      return Response.json({
        preview_job_id: "81",
        edit_job_id: null,
        confirm_job_id: "82",
      });
    if (["/api/jobs/81", "/api/jobs/82"].includes(path))
      return Response.json({ ...completedJob, job_id: path.split("/").at(-1) });
    if (path === workflow + "/81/report") return editedReport(false, true);
    if (path === workflow + "/81/tasks")
      return Response.json([
        { task_id: "101", status: "awaiting_warning", check_job_id: "95", diagnostics: [] },
        { task_id: "102", status: "awaiting_warning", check_job_id: "96", diagnostics: [] },
      ]);
    if (path === "/api/jobs/conversion-ingest" && request.method === "POST") {
      return request.json().then((body: { preview_job_id: string }) => {
        confirmed.push(body.preview_job_id);
        return Response.json({ job_id: `30${String(confirmed.length)}` }, { status: 201 });
      });
    }
    return undefined;
  });
  try {
    fireEvent.click(await screen.findByRole("button", { name: "AgiBot 清洗与转换" }));
    const panel = within(await screen.findByRole("dialog"));
    fireEvent.click(await panel.findByRole("button", { name: "一键确认全部待入库（2）" }));
    expect(await panel.findByText("已批量提交 2 个入库作业")).toBeTruthy();
    expect(confirmed).toEqual(["95", "96"]);
  } finally {
    page.close();
  }
});

it("Alpha 勾选自动确认时预览请求附带 auto_confirm 与目标目录", async () => {
  const bodies: unknown[] = [];
  const page = openAlpha((request, path) => {
    if (path === dataset + "/preview" && request.method === "POST") {
      return request.json().then((body) => {
        bodies.push(body);
        return Response.json({ ...job, job_id: "88" }, { status: 201 });
      });
    }
    return undefined;
  });
  try {
    fireEvent.click(await screen.findByRole("button", { name: "AgiBot 清洗与转换" }));
    const panel = within(await screen.findByRole("dialog"));
    fireEvent.click(await panel.findByLabelText("去除深度"));
    fireEvent.click(panel.getByRole("switch", { name: "预览完成后自动确认并执行入库" }));
    const previewBtn = panel.getByRole("button", { name: "预览" });
    await waitFor(() => {
      expect(previewBtn).toHaveProperty("disabled", false);
    });
    fireEvent.click(previewBtn);
    await waitFor(() => {
      expect(bodies).toHaveLength(1);
    });
    expect(bodies[0]).toEqual({
      depth: "remove",
      output_root: "nas_platform",
      auto_confirm: true,
      target_dir: "agibot_world_alpha",
    });
  } finally {
    page.close();
  }
});

it("Alpha 重跑预览时彻底隔离上一轮恢复的编辑与确认作业，不串入新预览", async () => {
  const page = openAlpha((request, path) => {
    if (path === dataset + "/alpha-latest")
      return Response.json({
        preview_job_id: "81",
        edit_job_id: "83",
        confirm_job_id: "84",
      });
    if (["/api/jobs/81", "/api/jobs/83", "/api/jobs/84", "/api/jobs/90"].includes(path))
      return Response.json({ ...completedJob, job_id: path.split("/").at(-1) });
    if (path === workflow + "/81/report") return editedReport(true, true);
    if (path === workflow + "/81/tasks")
      return Response.json([{ task_id: "327", status: "ingested", diagnostics: [] }]);
    if (path === dataset + "/preview" && request.method === "POST")
      return Response.json({ ...job, job_id: "90" }, { status: 201 });
    if (path === workflow + "/90/report")
      return Response.json({
        report_sha256: "d".repeat(64),
        confirmed: false,
        report: { ...previewReport("keep"), preview_job_id: "90" },
      });
    return undefined;
  });
  try {
    fireEvent.click(await screen.findByRole("button", { name: "AgiBot 清洗与转换" }));
    const panel = within(await screen.findByRole("dialog"));
    expect(await panel.findByText(/已成功入库/)).toBeTruthy();
    expect(panel.getByRole("link", { name: "查看作业 84" })).toBeTruthy();
    expect(panel.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", true);

    // 不修改单选框直接点击重跑预览，旧批次 #83/#84 不得串入新预览 #90。
    const previewBtn = panel.getByRole("button", { name: "预览" });
    await waitFor(() => {
      expect(previewBtn).toHaveProperty("disabled", false);
    });
    fireEvent.click(previewBtn);
    expect(await panel.findByText(/预览 #90/)).toBeTruthy();
    expect(panel.queryByRole("link", { name: "查看作业 83" })).toBeNull();
    expect(panel.queryByRole("link", { name: "查看作业 84" })).toBeNull();
    expect(panel.queryByText(/已成功入库/)).toBeNull();
    expect(panel.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", false);
  } finally {
    page.close();
  }
});

it("Alpha 开启 auto_confirm 完成预览后自动回查 alpha-latest 展示确认作业进度与跳转入口", async () => {
  let submitted = false;
  const page = openAlpha((request, path) => {
    if (path === dataset + "/alpha-latest")
      return Response.json(
        submitted
          ? { preview_job_id: "88", edit_job_id: null, confirm_job_id: "89" }
          : { preview_job_id: null, edit_job_id: null, confirm_job_id: null },
      );
    if (path === dataset + "/preview" && request.method === "POST") {
      submitted = true;
      return Response.json({ ...job, job_id: "88" }, { status: 201 });
    }
    if (path === "/api/jobs/88") return Response.json({ ...completedJob, job_id: "88" });
    if (path === "/api/jobs/89") return Response.json({ ...completedJob, job_id: "89" });
    if (path === workflow + "/88/report")
      return Response.json({
        report_sha256: "e".repeat(64),
        confirmed: true,
        report: { ...previewReport("keep"), preview_job_id: "88" },
      });
    if (path === workflow + "/88/tasks")
      return Response.json([{ task_id: "327", status: "ingested", diagnostics: [] }]);
    return undefined;
  });
  try {
    fireEvent.click(await screen.findByRole("button", { name: "AgiBot 清洗与转换" }));
    const panel = within(await screen.findByRole("dialog"));
    expect(await panel.findByText(/\/mnt\/nas_platform\/agibot_world_alpha\//)).toBeTruthy();
    fireEvent.click(panel.getByRole("switch", { name: "预览完成后自动确认并执行入库" }));
    fireEvent.click(panel.getByRole("button", { name: "预览" }));

    const confirmLink = await panel.findByRole("link", { name: "查看作业 89" });
    expect(confirmLink.getAttribute("href")).toContain("/jobs/89");
    expect(await panel.findByText(/已成功入库/)).toBeTruthy();
    expect(panel.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", true);
  } finally {
    page.close();
  }
});
