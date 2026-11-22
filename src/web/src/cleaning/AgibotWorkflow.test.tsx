// 从真实详情入口验证深度选择、冻结报告确认和任务终态；只替换 HTTP 传输。
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { expect, it } from "vitest";
import { account } from "../accounts/testSupport";
import { datasetFetch, detail, taskEntry } from "../datasets/testSupport";
import { completedJob, job } from "../jobs/testSupport";
import { mountPage } from "../scheduling/pageTestSupport";

it.each(["keep", "remove"] as const)(
  "整份预览 %s 只提交深度，准备中或零任务不能确认",
  async (depth) => {
    const requests: Request[] = [];
    const fallback = datasetFetch([]);
    const report = {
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
            sources: [{ ...detail.sources[0], format: "agibot_native", source_id: "a" }],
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
      const panel = within(await screen.findByRole("dialog"));
      const preview = panel.getByRole("button", { name: "预览" });
      expect(preview).toHaveProperty("disabled", true);
      expect(panel.queryByRole("combobox")).toBeNull();
      expect(panel.queryByRole("spinbutton")).toBeNull();
      expect(panel.queryByRole("checkbox")).toBeNull();
      expect(panel.getAllByRole("radio")).toHaveLength(2);
      fireEvent.click(
        panel.getByRole("radio", { name: depth === "keep" ? "保留深度" : "去除深度" }),
      );
      fireEvent.click(panel.getByRole("button", { name: "预览" }));
      await panel.findByText(/准备中/);
      expect(panel.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", true);
      expect(await requests[0]?.json()).toEqual({ depth });
      finish();
      await panel.findByText("任务 327 · 移动");
      const confirm = panel.getByRole("button", { name: "确认整份报告" });
      if (depth === "remove") {
        expect(confirm).toHaveProperty("disabled", true);
        expect(panel.getByText(/没有可用深度/)).toBeTruthy();
      } else {
        fireEvent.click(confirm);
        await waitFor(() => {
          expect(requests).toHaveLength(2);
        });
        expect(await requests[1]?.json()).toEqual({ report_sha256: "a".repeat(64) });
        for (const text of ["已成功入库", "预览阻断", "运行失败", "待入库警告确认"])
          expect(await panel.findByText(new RegExp(text))).toBeTruthy();
        fireEvent.click(panel.getByRole("button", { name: "确认此任务的入库警告" }));
        await waitFor(() => {
          expect(requests).toHaveLength(3);
        });
        expect(await requests[2]?.json()).toEqual({ preview_job_id: "95" });
      }
      fireEvent.click(
        panel.getByRole("radio", { name: depth === "keep" ? "去除深度" : "保留深度" }),
      );
      expect(panel.queryByText("任务 327 · 移动")).toBeNull();
      expect(panel.getByRole("button", { name: "确认整份报告" })).toHaveProperty("disabled", true);
    } finally {
      finish();
      page.close();
    }
  },
);
