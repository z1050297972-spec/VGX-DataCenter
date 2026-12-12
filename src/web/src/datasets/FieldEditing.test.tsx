// M1.5-10 就地编辑关键行为；通过详情页和 HTTP 请求验证，不依赖组件内部状态。
import { it, expect } from "vitest";
import { screen, fireEvent, within, waitFor } from "@testing-library/react";
import { mountPage } from "../scheduling/pageTestSupport";
import type { EditablePage } from "../api/fieldEditing";
import { detail } from "./testSupport";
import { originFetch, originUrl, originPreview, previewJob } from "./originTestSupport";

const information: EditablePage = {
  dataset_id: "dataset-14",
  entry_path: "数据集/libero_10",
  document: "数据集信息.json",
  original_robot_types: ["franka"],
  original_fps: [30],
  sha256: "a".repeat(64),
  offset: 0,
  limit: 20,
  total: 1,
  fields: [
    { path: ["fps"], label: "FPS", value: 30, multiple: false },
    { path: ["data_origin"], label: "数据来源", value: "未知", multiple: false },
    { path: ["title"], label: "标题", value: "原来的标题", multiple: false },
    { path: ["robot_model"], label: "机器人型号", value: "Franka", multiple: false },
    { path: ["scene"], label: "场景", value: [], multiple: true },
    { path: ["tasks"], label: "任务", value: [], multiple: true },
    { path: ["subtask_notes"], label: "子任务", value: "原子任务", multiple: false },
    {
      path: ["fields", 0, "value_markdown"],
      label: "第 6 项：任务与场景",
      value: "原来的说明",
      multiple: false,
    },
    {
      path: ["fields", 1, "value_markdown"],
      label: "第 5 项：采集机器人型号",
      value: "原型号说明",
      multiple: false,
    },
    {
      path: ["fields", 2, "value_markdown"],
      label: "第 3 项：类型与组成",
      value: "原来源说明",
      multiple: false,
    },
    {
      path: ["fields", 3, "value_markdown"],
      label: "第 8 项：FPS",
      value: "原帧率说明",
      multiple: false,
    },
  ],
};
function inlinePage(requests: Request[] = []) {
  return mountPage(
    originUrl,
    originFetch(requests, {
      "/api/datasets/detail": () =>
        Response.json({
          ...detail,
          canonical_information: {
            ...detail.information,
            content: JSON.stringify({
              title: "原来的标题",
              fields: [
                { number: 6, name: "任务与场景", value_markdown: "原来的说明" },
                { number: 5, name: "采集机器人型号", value_markdown: "原型号说明" },
                { number: 4, name: "数据大小", value_markdown: "旧大小" },
              ],
            }),
          },
        }),
      "/api/datasets/dataset-14/editable-fields": (request) =>
        Response.json(
          new URL(request.url).searchParams.get("document") === "原始路径.json"
            ? { ...information, document: "原始路径.json", fields: [], total: 0 }
            : information,
        ),
      "/api/navigation/fields/preview": () =>
        Response.json({ ...previewJob, type_name: "nav_fields_preview" }),
      "/api/navigation/previews/301": () =>
        Response.json({ ...originPreview, operation: "edit_dataset_fields" }),
    }),
  );
}

// 契约：顶部结构化元数据在只读态和编辑态始终保持顶部同一位置；14项整理说明默认折叠，展开后只编辑 Markdown 正文，不再叠罗汉嵌套结构化控件；第4项只读。
it("结构化元数据固定顶部直接编辑，14项面板默认收起且展开后不堆叠结构化控件", async () => {
  const page = inlinePage();
  try {
    const summarySection = await screen.findByRole("region", { name: "基本信息" });
    const detailSection = screen.getByRole("region", { name: "数据集详情" });
    expect(detailSection.contains(summarySection)).toBe(true);
    const collapseButton = screen.getByRole("button", { name: /14 项数据集信息（原始整理说明）/ });
    expect(collapseButton.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByRole("region", { name: "14 项数据集信息" })).toBeNull();
    expect(screen.queryByRole("button", { name: "编辑导航层字段" })).toBeNull();

    fireEvent.click(within(detailSection).getByRole("button", { name: "编辑信息" }));
    const editingSummary = await screen.findByRole("region", { name: "基本信息" });
    expect(await within(editingSummary).findByRole("textbox", { name: "标题" })).toBeTruthy();
    expect(within(editingSummary).getByRole("combobox", { name: "机器人型号" })).toBeTruthy();
    expect(within(editingSummary).getByRole("spinbutton", { name: "FPS" })).toBeTruthy();
    expect(within(editingSummary).getByRole("combobox", { name: "数据来源" })).toBeTruthy();
    expect(within(editingSummary).getByRole("combobox", { name: "场景" })).toBeTruthy();
    expect(within(editingSummary).getByRole("combobox", { name: "任务" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /14 项数据集信息（原始整理说明）/ }));
    await screen.findByRole("textbox", { name: "第 6 项：任务与场景" });
    const row = within(screen.getByRole("region", { name: "14 项数据集信息" })).getByRole("row", {
      name: /任务与场景/,
    });
    expect(within(row).getByRole("textbox", { name: "第 6 项：任务与场景" })).toBeTruthy();
    expect(within(row).queryByRole("combobox", { name: "场景" })).toBeNull();
    expect(within(row).queryByRole("combobox", { name: "任务" })).toBeNull();
    expect(screen.getAllByRole("region", { name: "14 项数据集信息" })).toHaveLength(1);
    expect(screen.queryByRole("combobox", { name: "选择编辑文件" })).toBeNull();
    expect(screen.queryByRole("textbox", { name: /第 4 项/ })).toBeNull();
    expect(screen.getByText(/平台会自动统计数据大小，并更新第 4 项/)).toBeTruthy();
  } finally {
    page.close();
  }
});
// 契约：就地编辑只读取数据集信息，不展示数据块字段或请求原始路径编辑页。
it("编辑模式只读取数据集信息且没有数据块字段", async () => {
  const requests: Request[] = [];
  const page = inlinePage(requests);
  try {
    fireEvent.click(await screen.findByRole("button", { name: "编辑信息" }));
    await screen.findByRole("textbox", { name: "标题" });
    expect(
      requests
        .filter((request) => new URL(request.url).pathname.endsWith("/editable-fields"))
        .map((request) => new URL(request.url).searchParams.get("document")),
    ).toEqual(["数据集信息.json"]);
    expect(screen.queryByRole("region", { name: "数据块字段" })).toBeNull();
    expect(screen.queryByText("数据块字段")).toBeNull();
  } finally {
    page.close();
  }
});

// 契约：顶部结构化控件（场景、FPS、数据来源）与折叠面板中的 14 项 Markdown 一并按原路径提交。
it("顶部结构化控件与展开后的 14 项说明并入同一份字段编辑提交", async () => {
  const requests: Request[] = [];
  const page = inlinePage(requests);
  try {
    fireEvent.click(await screen.findByRole("button", { name: "编辑信息" }));
    const summary = within(await screen.findByRole("region", { name: "基本信息" }));
    await summary.findByRole("textbox", { name: "标题" });

    fireEvent.click(screen.getByRole("button", { name: /14 项数据集信息（原始整理说明）/ }));
    fireEvent.change(await screen.findByRole("textbox", { name: "第 6 项：任务与场景" }), {
      target: { value: "新的说明" },
    });

    fireEvent.mouseDown(summary.getByRole("combobox", { name: "场景" }));
    fireEvent.click(await screen.findByRole("option", { name: "桌面" }));
    fireEvent.mouseDown(summary.getByRole("combobox", { name: "场景" }));
    fireEvent.click(await screen.findByRole("option", { name: "家居-厨房" }));

    expect(summary.getByText("原文件 fps（索引参考）：30")).toBeTruthy();
    fireEvent.change(summary.getByRole("spinbutton", { name: "FPS" }), {
      target: { value: "50" },
    });
    fireEvent.mouseDown(summary.getByRole("combobox", { name: "数据来源" }));
    fireEvent.click(await screen.findByRole("option", { name: "仿真生成" }));
    expect(screen.queryByRole("region", { name: "数据来源标注" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "预览改动" }));
    await waitFor(() => {
      expect(
        requests.some(
          (request) => new URL(request.url).pathname === "/api/navigation/fields/preview",
        ),
      ).toBe(true);
    });
    const request = requests.find(
      (request) => new URL(request.url).pathname === "/api/navigation/fields/preview",
    );
    expect(await request?.clone().json()).toEqual({
      dataset_id: "dataset-14",
      changes: [
        {
          document: "数据集信息.json",
          expected_sha256: information.sha256,
          path: ["fields", 0, "value_markdown"],
          value: "新的说明",
        },
        {
          document: "数据集信息.json",
          expected_sha256: information.sha256,
          path: ["scene"],
          value: ["tabletop", "kitchen"],
        },
        {
          document: "数据集信息.json",
          expected_sha256: information.sha256,
          path: ["fps"],
          value: 50,
        },
        {
          document: "数据集信息.json",
          expected_sha256: information.sha256,
          path: ["data_origin"],
          value: "仿真生成",
        },
      ],
    });
  } finally {
    page.close();
  }
});

// 契约：取消只丢弃草稿，返回原只读内容，不提交导航写入，且保持已展开的 14 项面板状态。
it("取消就地编辑恢复原只读值", async () => {
  const requests: Request[] = [];
  const page = inlinePage(requests);
  try {
    fireEvent.click(await screen.findByRole("button", { name: /14 项数据集信息（原始整理说明）/ }));
    fireEvent.click(screen.getByRole("button", { name: "编辑信息" }));
    fireEvent.change(await screen.findByRole("textbox", { name: "第 6 项：任务与场景" }), {
      target: { value: "不要保存的说明" },
    });
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(await screen.findByText("原来的说明")).toBeTruthy();
    expect(screen.queryByRole("textbox", { name: "第 6 项：任务与场景" })).toBeNull();
    expect(screen.queryByRole("region", { name: "数据块字段" })).toBeNull();
    expect(screen.queryByText("不要保存的说明")).toBeNull();
    expect(requests.filter((request) => request.method === "POST")).toHaveLength(0);
  } finally {
    page.close();
  }
});

// 契约：编辑后导航层结构化值在常规详情中显示，不要求再次打开编辑器，也不覆盖原文件标签。
it("详情展示保存的导航标题型号与分类", async () => {
  const { detail } = await import("./testSupport");
  const page = mountPage(
    originUrl,
    originFetch([], {
      "/api/datasets/detail": () =>
        Response.json({
          ...detail,
          canonical_information: {
            ...detail.information,
            content: JSON.stringify({
              title: "人工维护标题",
              robot_model: "平台型号",
              scene: "实验室",
              tasks: ["抓取", "收纳"],
              fields: [],
            }),
          },
        }),
    }),
  );
  try {
    const summary = await screen.findByRole("region", { name: "基本信息" });
    for (const text of ["人工维护标题", "平台型号", "实验室", "抓取、收纳"])
      expect(within(summary).getByText(text)).toBeTruthy();
  } finally {
    page.close();
  }
});

// 契约：详情只读数据集记录的子任务，保留原始换行；空值和缺字段显示未填写。
it.each(["抓取杯子\n放到桌上\n  保留缩进", "", undefined])(
  "详情显示子任务记事本：%s",
  async (notes) => {
    const { detail } = await import("./testSupport");
    const page = mountPage(
      originUrl,
      originFetch([], {
        "/api/datasets/detail": () =>
          Response.json({
            ...detail,
            canonical_information: {
              ...detail.information,
              content: JSON.stringify({ fields: [], subtask_notes: notes }),
            },
          }),
      }),
    );
    try {
      const section = await screen.findByRole("region", { name: "子任务" });
      expect(
        within(section).getByText(notes || "未填写", { exact: true, normalizer: (text) => text })
          .textContent,
      ).toBe(notes || "未填写");
      expect(screen.queryByRole("button", { name: "打开 子任务.json" })).toBeNull();
      expect(within(section).getByRole("button", { name: "编辑子任务" })).toBeTruthy();
    } finally {
      page.close();
    }
  },
);

// 契约：点击“编辑子任务”仅在子任务卡片内切换为本地编辑并提交单字段 auto_apply: true，不触发整页编辑态。
it("编辑子任务仅局部切换并提交单字段 auto_apply: true", async () => {
  const { writtenJob } = await import("./originTestSupport");
  const requests: Request[] = [];
  let savedNotes = "初始子任务";
  const page = mountPage(
    originUrl,
    originFetch(requests, {
      "/api/datasets/detail": () =>
        Response.json({
          ...detail,
          canonical_information: {
            ...detail.information,
            sha256: "b".repeat(64),
            content: JSON.stringify({
              title: "只读标题",
              fields: [],
              subtask_notes: savedNotes,
            }),
          },
        }),
      "/api/jobs": () => Response.json({ items: [writtenJob], next_cursor: null }),
      "/api/jobs/302": () => {
        savedNotes = "更新后的子任务\n第二步";
        return Response.json(writtenJob);
      },
    }),
  );
  try {
    const section = await screen.findByRole("region", { name: "子任务" });
    fireEvent.click(within(section).getByRole("button", { name: "编辑子任务" }));
    // 不进入整页编辑态：无底部吸底操作栏，顶部标题仍为只读展示。
    expect(screen.queryByRole("region", { name: "编辑操作栏" })).toBeNull();
    expect(screen.queryByRole("textbox", { name: "标题" })).toBeNull();
    expect(screen.getByText("只读标题")).toBeTruthy();

    const textarea = within(section).getByRole("textbox", { name: "子任务" });
    fireEvent.change(textarea, { target: { value: "更新后的子任务\n第二步" } });
    fireEvent.click(within(section).getByRole("button", { name: "保存子任务" }));

    await waitFor(() => {
      expect(within(section).queryByRole("textbox", { name: "子任务" })).toBeNull();
      expect(
        within(section).getByText("更新后的子任务\n第二步", {
          exact: true,
          normalizer: (text) => text,
        }),
      ).toBeTruthy();
    });
    const post = requests.find(
      (request) => new URL(request.url).pathname === "/api/navigation/fields/preview",
    );
    expect(await post?.clone().json()).toEqual({
      dataset_id: "dataset-14",
      auto_apply: true,
      changes: [
        {
          document: "数据集信息.json",
          expected_sha256: "b".repeat(64),
          path: ["subtask_notes"],
          value: "更新后的子任务\n第二步",
        },
      ],
    });
  } finally {
    page.close();
  }
});

it("点击保存并立即生效时提交 auto_apply: true，无需二次确认", async () => {
  const requests: Request[] = [];
  const page = inlinePage(requests);
  try {
    fireEvent.click(await screen.findByRole("button", { name: "编辑信息" }));
    const input = await screen.findByRole("textbox", { name: "标题" });
    fireEvent.change(input, { target: { value: "更新后的标题" } });
    fireEvent.click(screen.getByRole("button", { name: "保存并立即生效" }));
    await waitFor(() => {
      expect(
        requests.some((r) => new URL(r.url).pathname === "/api/navigation/fields/preview"),
      ).toBe(true);
    });
    const previewReq = requests.find(
      (r) => new URL(r.url).pathname === "/api/navigation/fields/preview",
    );
    expect(await previewReq?.json()).toMatchObject({
      dataset_id: "dataset-14",
      auto_apply: true,
    });
  } finally {
    page.close();
  }
});

// 契约：编辑操作栏以吸底栏形式直挂详情容器，且编辑态按 Escape 可直接取消并恢复只读值。
it("编辑态展示吸底操作栏且支持按 Escape 取消编辑", async () => {
  const requests: Request[] = [];
  const page = inlinePage(requests);
  try {
    fireEvent.click(await screen.findByRole("button", { name: "编辑信息" }));
    const input = await screen.findByRole("textbox", { name: "标题" });
    const bar = screen.getByRole("region", { name: "编辑操作栏" });
    expect(bar.classList.contains("field-edit-sticky-bar")).toBe(true);
    expect(bar.parentElement).toBe(screen.getByRole("region", { name: "数据集详情" }));
    fireEvent.change(input, { target: { value: "按 Esc 丢弃的草稿" } });
    fireEvent.keyDown(window, { key: "Escape" });
    expect(await screen.findByText("原来的标题")).toBeTruthy();
    expect(screen.queryByRole("textbox", { name: "标题" })).toBeNull();
    expect(requests.filter((request) => request.method === "POST")).toHaveLength(0);
  } finally {
    page.close();
  }
});

// 契约：点击「保存并立即生效」后，在 auto_apply 后继写入完成前锁定输入框、按钮与 Escape，且不渲染重复静态提示。
it("自动生效写入在途期间锁定输入与取消按钮且无重复静态提示，写入完成后退出编辑", async () => {
  const { completedJob, job } = await import("../jobs/testSupport");
  const requests: Request[] = [];
  let writeFinished = false;
  const page = mountPage(
    originUrl,
    originFetch(requests, {
      "/api/datasets/detail": () =>
        Response.json({
          ...detail,
          canonical_information: {
            ...detail.information,
            content: JSON.stringify({ title: "原来的标题", fields: [] }),
          },
        }),
      "/api/datasets/dataset-14/editable-fields": () => Response.json(information),
      "/api/navigation/fields/preview": () =>
        Response.json({ ...previewJob, job_id: "301", type_name: "nav_fields_preview" }),
      "/api/jobs/301": () =>
        Response.json({ ...completedJob, job_id: "301", type_name: "nav_fields_preview" }),
      "/api/jobs": () =>
        Response.json({
          items: [
            {
              ...job,
              job_id: "409",
              type_name: "nav_write_apply",
              state: "queued",
              wait_reason: "navigation_lock",
              parameters: { preview_job_id: "301" },
            },
          ],
          next_cursor: null,
        }),
      "/api/jobs/409": () =>
        Response.json(
          writeFinished
            ? { ...completedJob, job_id: "409", type_name: "nav_write_apply" }
            : {
                ...job,
                job_id: "409",
                type_name: "nav_write_apply",
                state: "queued",
                wait_reason: "navigation_lock",
              },
        ),
    }),
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "编辑信息" }));
    const titleInput = await screen.findByRole<HTMLInputElement>("textbox", { name: "标题" });
    fireEvent.change(titleInput, { target: { value: "锁定期间标题" } });
    fireEvent.click(screen.getByRole("button", { name: "保存并立即生效" }));

    expect(
      await screen.findByText(/已提交修改，作业 #409 排队中（等待目录写入保护锁）/),
    ).toBeTruthy();
    expect(screen.queryByText("已提交修改，预览通过后将自动写入生效")).toBeNull();
    expect(titleInput.disabled).toBe(true);
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "取消" }).disabled).toBe(true);

    // 在途期间按 Escape 不得退出编辑态
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.getByRole("textbox", { name: "标题" })).toBeTruthy();

    writeFinished = true;
    await waitFor(
      () => {
        expect(screen.queryByRole("textbox", { name: "标题" })).toBeNull();
      },
      { timeout: 4500 },
    );
  } finally {
    page.close();
  }
});
