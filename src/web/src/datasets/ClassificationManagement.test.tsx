// M1.5-16 管理入口的关键验收；通过真实页面和 HTTP 边界，不替换内部组件。
import { expect, it } from "vitest";
import { fireEvent, screen, within, waitFor } from "@testing-library/react";
import { mountPage } from "../scheduling/pageTestSupport";
import { originFetch, originPreview, previewJob, writtenJob } from "./originTestSupport";
import { filters } from "./testSupport";

// 契约：成员可以管理分类；内置零计数项保留且不能删除，未标注不是可删除的值。
it("零计数场景禁删并显示内置词表说明", async () => {
  const requests: Request[] = [];
  const page = mountPage("/datasets", originFetch(requests));
  try {
    fireEvent.click(await screen.findByRole("button", { name: "管理场景/任务" }));
    const dialog = within(await screen.findByRole("dialog", { name: "管理场景/任务" }));
    const row = within(await dialog.findByRole("row", { name: /家居-厨房/ }));
    expect(row.getByText("kitchen")).toBeTruthy();
    expect(row.getByText("0")).toBeTruthy();
    expect(row.getByText("内置词表项，没有数据集在用")).toBeTruthy();
    expect(row.getByRole("button", { name: /删除/ }).hasAttribute("disabled")).toBe(true);
    expect(row.getByRole("button", { name: /重命名/ }).hasAttribute("disabled")).toBe(true);
    expect(dialog.queryByRole("row", { name: /未标注/ })).toBeNull();
    expect(requests.filter((request) => request.method === "POST")).toHaveLength(0);
  } finally {
    page.close();
  }
});

// 契约：点击删除经 Popconfirm 确认后默认传 auto_apply: true 一键生效，完成后自动刷新分类候选。
it.each([
  { kind: "scene", tab: "场景", value: "实验室" },
  { kind: "tasks", tab: "任务", value: "洗碗" },
] as const)("删除 $tab 经气泡确认后一键生效并刷新候选", async ({ kind, tab, value }) => {
  const requests: Request[] = [];
  let applied = false;
  const page = mountPage(
    "/datasets",
    originFetch(requests, {
      "/api/datasets/filters": () =>
        Response.json({
          ...filters,
          [kind === "scene" ? "scenes" : "tasks"]: applied
            ? []
            : [{ value, label: value, count: 2 }],
        }),
      "/api/navigation/classification/remove/preview": () =>
        Response.json({ ...previewJob, state: "queued", summary: null }),
      "/api/jobs": () => Response.json({ items: [writtenJob], next_cursor: null }),
      "/api/jobs/302": () => {
        applied = true;
        return Response.json(writtenJob);
      },
    }),
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "管理场景/任务" }));
    const dialog = within(await screen.findByRole("dialog", { name: "管理场景/任务" }));
    fireEvent.click(dialog.getByRole("tab", { name: tab }));
    fireEvent.click(await dialog.findByRole("button", { name: `删除 ${value}` }));
    fireEvent.click(await screen.findByRole("button", { name: /确认删除/ }));
    await waitFor(() => {
      expect(dialog.queryByRole("button", { name: `删除 ${value}` })).toBeNull();
    });
    const posts = requests.filter((request) => request.method === "POST");
    expect(posts).toHaveLength(1);
    expect(new URL(posts[0]?.url ?? "").pathname).toBe(
      "/api/navigation/classification/remove/preview",
    );
    expect(await posts[0]?.clone().json()).toEqual({ kind, value, auto_apply: true });
  } finally {
    page.close();
  }
});

// 契约：可选“预览差异”仍保留先审阅受影响数据集与未标注结果、再显式确认写入的兼容路径。
it("点击预览差异可先核对受影响数据集再确认写入", async () => {
  const requests: Request[] = [];
  let applied = false;
  const value = "实验室";
  const page = mountPage(
    "/datasets",
    originFetch(requests, {
      "/api/datasets/filters": () =>
        Response.json({
          ...filters,
          scenes: applied ? [] : [{ value, label: value, count: 2 }],
        }),
      "/api/navigation/classification/remove/preview": () =>
        Response.json({ ...previewJob, type_name: "nav_classification_remove_preview" }),
      "/api/navigation/previews/301": () =>
        Response.json({
          ...originPreview,
          parameters: { kind: "scene", value },
          dataset_ids: ["dataset-14", "dataset-15"],
          report: {
            ...originPreview.report,
            listed_changes: [
              {
                file: "按任务/libero_10/数据集信息.json",
                json_path: "scene",
                before: JSON.stringify([value]),
                after: "[]",
              },
            ],
          },
        }),
      "/api/jobs/302": () => {
        applied = true;
        return Response.json(writtenJob);
      },
    }),
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "管理场景/任务" }));
    const dialog = within(await screen.findByRole("dialog", { name: "管理场景/任务" }));
    fireEvent.click(await dialog.findByRole("button", { name: `预览差异 ${value}` }));
    const confirm = await dialog.findByRole("button", { name: "确认字段写入" });
    expect(dialog.getByText(/dataset-14.*dataset-15/)).toBeTruthy();
    expect(dialog.getByText("删除后变成未标注")).toBeTruthy();
    fireEvent.click(confirm);
    await screen.findByRole("region", { name: "删除场景/任务值 #302" });
    await waitFor(() => {
      expect(dialog.queryByRole("button", { name: `删除 ${value}` })).toBeNull();
    });
  } finally {
    page.close();
  }
});

// 契约：使用数 > 0 的标签可展开内联重命名/合并，提交 auto_apply: true 并在作业完成后自动刷新筛选与列表。
it("重命名或合并标签提交 auto_apply: true 并在完成后刷新候选", async () => {
  const requests: Request[] = [];
  let renamed = false;
  const page = mountPage(
    "/datasets",
    originFetch(requests, {
      "/api/datasets/filters": () =>
        Response.json({
          ...filters,
          scenes: renamed
            ? [{ value: "tabletop", label: "桌面", count: 3 }]
            : [
                { value: "tabletop", label: "桌面", count: 1 },
                { value: "旧桌面", label: "旧桌面", count: 2 },
              ],
        }),
      "/api/navigation/classification/rename/preview": () =>
        Response.json({
          ...previewJob,
          type_name: "nav_classification_rename_preview",
          state: "queued",
          summary: null,
        }),
      "/api/jobs": () => Response.json({ items: [writtenJob], next_cursor: null }),
      "/api/jobs/302": () => {
        renamed = true;
        return Response.json(writtenJob);
      },
    }),
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "管理场景/任务" }));
    const dialog = within(await screen.findByRole("dialog", { name: "管理场景/任务" }));
    fireEvent.click(await dialog.findByRole("button", { name: "重命名 / 合并 旧桌面" }));
    expect(dialog.getByText("输入已有标签名将自动合并去重")).toBeTruthy();
    const input = dialog.getByRole("textbox", { name: "目标标签名 旧桌面" });
    const confirmBtn = dialog.getByRole("button", { name: "确认重命名 旧桌面" });
    expect(confirmBtn.hasAttribute("disabled")).toBe(true);
    fireEvent.change(input, { target: { value: "旧桌面" } });
    expect(confirmBtn.hasAttribute("disabled")).toBe(true);
    fireEvent.change(input, { target: { value: "tabletop" } });
    expect(confirmBtn.hasAttribute("disabled")).toBe(false);
    fireEvent.click(confirmBtn);
    await waitFor(() => {
      expect(dialog.queryByRole("button", { name: "重命名 / 合并 旧桌面" })).toBeNull();
    });
    const post = requests.find(
      (request) =>
        new URL(request.url).pathname === "/api/navigation/classification/rename/preview",
    );
    expect(await post?.clone().json()).toEqual({
      kind: "scene",
      value: "旧桌面",
      target_value: "tabletop",
      auto_apply: true,
    });
  } finally {
    page.close();
  }
});

// 契约：支持在管理弹窗直接预建新增 0 计数自定义场景/任务，并允许一键删除未在用的自定义词条。
it("预建新增零计数自定义场景并支持直接删除", async () => {
  const requests: Request[] = [];
  let customAdded = false;
  const page = mountPage(
    "/datasets",
    originFetch(requests, {
      "/api/datasets/filters": () =>
        Response.json({
          ...filters,
          scenes: [
            ...filters.scenes.filter((item) => item.value !== "unlabeled"),
            ...(customAdded ? [{ value: "cleanroom", label: "洁净室", count: 0 }] : []),
            { value: "unlabeled", label: "未标注", count: 1 },
          ],
        }),
      "/api/datasets/classification-vocabulary": (request) => {
        customAdded = request.method === "POST";
        return Response.json({
          ...filters,
          scenes: [
            ...filters.scenes.filter((item) => item.value !== "unlabeled"),
            ...(customAdded ? [{ value: "cleanroom", label: "洁净室", count: 0 }] : []),
            { value: "unlabeled", label: "未标注", count: 1 },
          ],
        });
      },
    }),
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "管理场景/任务" }));
    const dialog = within(await screen.findByRole("dialog", { name: "管理场景/任务" }));
    expect(dialog.getByRole("link", { name: /管理采集方式与用途/ })).toBeTruthy();
    fireEvent.change(dialog.getByRole("textbox", { name: "新增场景编码" }), {
      target: { value: "cleanroom" },
    });
    fireEvent.change(dialog.getByRole("textbox", { name: "新增场景显示名" }), {
      target: { value: "洁净室" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "新增场景" }));
    const customRow = within(await dialog.findByRole("row", { name: /洁净室/ }));
    expect(customRow.getByText("自定义")).toBeTruthy();
    expect(customRow.getByText("0")).toBeTruthy();
    fireEvent.click(customRow.getByRole("button", { name: "删除 洁净室" }));
    fireEvent.click(await screen.findByRole("button", { name: /确认删除/ }));
    await waitFor(() => {
      expect(dialog.queryByRole("row", { name: /洁净室/ })).toBeNull();
    });
  } finally {
    page.close();
  }
});
