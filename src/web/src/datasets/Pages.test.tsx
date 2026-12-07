// M1-04 通过真实 Router、Query 和 HTTP 边界验证可见浏览行为。
import { describe, it, expect } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { mountPage } from "../scheduling/pageTestSupport";
import { completedJob } from "../jobs/testSupport";
import { account } from "../accounts/testSupport";
import { datasetFetch, taskEntry, formatEntry, panel, detail } from "./testSupport";

describe("数据集布局 A", () => {
  // 契约：一次性回填移除后，管理员工具栏也不再提供回填入口，其他管理操作保留。
  it("管理员工具栏不再提供回填数据集信息", async () => {
    const fallback = datasetFetch();
    const page = mountPage("/datasets", (request) =>
      new URL(request.url).pathname === "/api/auth/me"
        ? Promise.resolve(Response.json(account))
        : fallback(request),
    );
    try {
      expect(await screen.findByText("共 2 个数据集")).toBeTruthy();
      expect(screen.getByRole("button", { name: "管理场景/任务" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "回填数据集信息" })).toBeNull();
    } finally {
      page.close();
    }
  });
  // 契约：登录成员通过菜单进入，看到两棵树的入口及按永久编号去重的列表数量。
  it("菜单进入数据集页面，显示两棵树和列表数量", async () => {
    const page = mountPage("/", datasetFetch());
    try {
      fireEvent.click(await screen.findByRole("link", { name: "数据集" }));
      expect(await screen.findByRole("heading", { name: "数据集浏览" })).toBeTruthy();
      // 先读布局偏好再画布局，页面标题出现时树还没出现。
      expect(await screen.findByRole("tab", { name: "按格式" })).toBeTruthy();
      expect(screen.getByRole("tab", { name: "按任务" })).toBeTruthy();
      expect(await screen.findByText("共 2 个数据集")).toBeTruthy();
      expect(screen.getByRole("button", { name: "打开 libero_10" })).toBeTruthy();
      expect(screen.queryByText(/10-12 记录/)).toBeNull();
      expect(page.router.state.location.pathname).toBe("/datasets");
    } finally {
      page.close();
    }
  });
  // 契约：型号候选来自导航层信息，选择条件写入 URL，并由服务端筛选列表及两棵树。
  it("机器人型号筛选写入路由并更新数量", async () => {
    const requests: Request[] = [];
    const page = mountPage("/datasets", datasetFetch(requests));
    try {
      fireEvent.mouseDown(await screen.findByRole("combobox", { name: "机器人型号" }));
      fireEvent.click(await screen.findByRole("option", { name: "franka（1）" }));
      expect(await screen.findByText("共 1 个数据集")).toBeTruthy();
      await waitFor(() => {
        expect(page.router.state.location.search).toMatchObject({ robot_model: "franka" });
      });
      expect(
        requests.some(
          (request) =>
            new URL(request.url).pathname === "/api/datasets/trees" &&
            new URL(request.url).searchParams.get("robot_model") === "franka",
        ),
      ).toBe(true);
      expect(screen.queryByRole("button", { name: "打开 other" })).toBeNull();
    } finally {
      page.close();
    }
  });
  // 契约：Router 会将 fps=20 解码为 number；直达与交互更改均按整数 FPS 发请求。
  it("数字 FPS URL 和交互筛选都保留正确数量", async () => {
    const requests: Request[] = [];
    const page = mountPage("/datasets?fps=20", datasetFetch(requests));
    try {
      expect(await screen.findByText("共 1 个数据集")).toBeTruthy();
      expect(screen.getByRole("button", { name: "打开 libero_10" })).toBeTruthy();
      fireEvent.mouseDown(screen.getByRole("combobox", { name: "FPS" }));
      fireEvent.click(await screen.findByRole("option", { name: "30（1）" }));
      expect(await screen.findByRole("button", { name: "打开 other" })).toBeTruthy();
      await waitFor(() => {
        expect(page.router.state.location.search).toMatchObject({ fps: 30 });
      });
      expect(
        requests.some((request) => new URL(request.url).searchParams.get("fps") === "30"),
      ).toBe(true);
    } finally {
      page.close();
    }
  });

  // 契约：非法 URL 条件留在可修正页面，不请求后端，不把错误条件悄悄变成全量结果。
  it("非法 FPS 参数显示提示而不发数据请求", async () => {
    const requests: Request[] = [];
    const page = mountPage("/datasets?fps=-1", datasetFetch(requests));
    try {
      expect(await screen.findByText("数据集筛选参数不合法")).toBeTruthy();
      expect(
        requests.filter((request) => new URL(request.url).pathname.startsWith("/api/datasets")),
      ).toHaveLength(0);
      fireEvent.click(screen.getByRole("button", { name: "重置筛选" }));
      expect(await screen.findByText("共 2 个数据集")).toBeTruthy();
    } finally {
      page.close();
    }
  });

  // 契约：打开详情不预取子任务，跨视图定位保持永久身份与筛选，只显示平台统计值。
  it("打开详情并跨视图跳转，保留筛选且不预取子任务", async () => {
    const requests: Request[] = [];
    const page = mountPage("/datasets?robot_model=franka", datasetFetch(requests));
    try {
      fireEvent.click(await screen.findByRole("button", { name: "打开 libero_10" }));
      expect(await screen.findByRole("heading", { name: "libero_10" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "使用工具处理" })).toBeNull();
      expect(await screen.findByText("dataset-14")).toBeTruthy();
      expect(screen.getByText(/统计大小：2.05 KB/)).toBeTruthy();
      expect(screen.queryByText(/10-12 记录/)).toBeNull();
      expect(
        requests.filter((request) => new URL(request.url).pathname === "/api/datasets/subtasks"),
      ).toHaveLength(0);
      expect(page.router.state.location.search).toMatchObject({ selected: taskEntry.entry_path });
      fireEvent.click(screen.getByRole("button", { name: `跳转到 ${formatEntry.entry_path}` }));
      await waitFor(() => {
        expect(page.router.state.location.search).toMatchObject({
          selected: formatEntry.entry_path,
          tree_view: "format",
          robot_model: "franka",
        });
      });
      await waitFor(() => {
        expect(
          requests
            .filter((request) => new URL(request.url).pathname === "/api/datasets/detail")
            .some(
              (request) =>
                new URL(request.url).searchParams.get("entry_path") === formatEntry.entry_path,
            ),
        ).toBe(true);
      });
    } finally {
      page.close();
    }
  });

  // 契约：列表去除与名称下方重复的型号标签列，大小列不附加冗余“· 统计值”后缀。
  it("列表不重复展示型号标签列且大小无冗余后缀", async () => {
    const page = mountPage("/datasets", datasetFetch());
    try {
      expect(await screen.findByText("共 2 个数据集")).toBeTruthy();
      expect(screen.queryByRole("columnheader", { name: "型号标签" })).toBeNull();
      expect(screen.getAllByText("2.05 KB").length).toBeGreaterThan(0);
      expect(screen.queryByText(/· 统计值/)).toBeNull();
    } finally {
      page.close();
    }
  });

  // 契约：关键词 q 写入 URL 并同时筛列表与树，清空后归一化为 undefined，重置筛选一键清空全部条件。
  it("关键词搜索与一键重置筛选联动 URL 及列表和树", async () => {
    const requests: Request[] = [];
    const page = mountPage("/datasets?offset=20", datasetFetch(requests));
    try {
      const searchInput = await screen.findByPlaceholderText("搜索名称、编号、路径、型号或任务…");
      expect(screen.queryByRole("button", { name: "重置筛选" })).toBeNull();
      fireEvent.change(searchInput, { target: { value: "libero" } });
      fireEvent.keyDown(searchInput, { key: "Enter" });
      await waitFor(() => {
        expect(page.router.state.location.search).toMatchObject({ q: "libero" });
        expect(page.router.state.location.search.offset).toBeUndefined();
      });
      expect(await screen.findByText("共 1 个数据集")).toBeTruthy();
      expect(
        requests.some(
          (request) =>
            new URL(request.url).pathname === "/api/datasets/trees" &&
            new URL(request.url).searchParams.get("q") === "libero",
        ),
      ).toBe(true);
      const reset = screen.getByRole("button", { name: "重置筛选" });
      fireEvent.click(reset);
      await waitFor(() => {
        expect(page.router.state.location.search.q).toBeUndefined();
      });
      expect(await screen.findByText("共 2 个数据集")).toBeTruthy();
    } finally {
      page.close();
    }
  });

  // 契约：低频采集筛选默认收起在“更多筛选”内，点击展开。
  it("采集筛选默认折叠在更多筛选按钮下，点击后展开", async () => {
    const page = mountPage("/datasets", datasetFetch());
    try {
      const more = await screen.findByRole("button", { name: "更多筛选" });
      expect(more.getAttribute("aria-expanded")).toBe("false");
      expect(screen.queryByRole("combobox", { name: "筛选采集状态" })).toBeNull();
      fireEvent.click(more);
      expect(more.getAttribute("aria-expanded")).toBe("true");
      expect(screen.getByRole("combobox", { name: "筛选采集状态" })).toBeTruthy();
    } finally {
      page.close();
    }
  });

  // 契约：面板仅展示存在问题的分组与级别，空分组默认隐藏；全部无问题时展示绿色摘要。
  it("一致性面板默认隐藏 0 问题空分组，无问题时展示绿色摘要", async () => {
    const page = mountPage("/datasets", datasetFetch());
    try {
      fireEvent.click(await screen.findByRole("button", { name: "一致性面板" }));
      expect(await screen.findByRole("heading", { name: "JSON 本身" })).toBeTruthy();
      for (const emptyGroup of ["两个视图之间", "JSON 和磁盘之间", "存储状况"])
        expect(screen.queryByRole("heading", { name: emptyGroup })).toBeNull();
      expect(screen.getAllByText("需要处理")).toHaveLength(1);
      expect(screen.queryByText("提示")).toBeNull();
      expect(screen.getByText("TOP_LEVEL_UNREGISTERED · 共 7 条（展示 1 条）")).toBeTruthy();
      expect(screen.getByText(/VGX_video/)).toBeTruthy();
      expect(screen.getByText(/核对是否需要登记/)).toBeTruthy();
    } finally {
      page.close();
    }
    const fallback = datasetFetch();
    const cleanPage = mountPage("/datasets?panel=true", (request) =>
      new URL(request.url).pathname === "/api/datasets/panel"
        ? Promise.resolve(Response.json({ ...panel, findings: [] }))
        : fallback(request),
    );
    try {
      expect(await screen.findByText("未发现一致性问题")).toBeTruthy();
      expect(screen.queryByRole("heading", { name: "JSON 本身" })).toBeNull();
    } finally {
      cleanPage.close();
    }
  });

  // 契约：重新检查只提交选中永久编号的扫描，成功后原页卡片显示完成状态。
  it("重新检查提交单数据集扫描并显示已完成卡片", async () => {
    const requests: Request[] = [];
    const fallback = datasetFetch(requests);
    const page = mountPage(
      `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
      (request) => {
        const path = new URL(request.url).pathname;
        if (request.method === "POST" || path === `/api/jobs/${completedJob.job_id}`) {
          requests.push(request);
          return Promise.resolve(
            Response.json(completedJob, { status: request.method === "POST" ? 201 : 200 }),
          );
        }
        return fallback(request);
      },
    );
    try {
      fireEvent.click(await screen.findByRole("button", { name: "重新检查" }));
      expect(
        await screen.findByRole("region", { name: `重新检查 #${completedJob.job_id}` }),
      ).toBeTruthy();
      expect(page.router.state.location.pathname).toBe("/datasets");
      expect(await screen.findByText("成功")).toBeTruthy();
      const submissions = requests.filter((request) => request.method === "POST");
      expect(submissions).toHaveLength(1);
      expect(new URL(submissions[0]?.url ?? "").pathname).toBe("/api/datasets/dataset-14/rescan");
    } finally {
      page.close();
    }
  });
  // 契约：树节点名字单行显示，放不下用省略号，悬停给全名；大小是人读单位，悬停给精确字节，保留出处标记。
  it("树节点名字带省略号 class 和全名提示，大小换算并带精确字节提示", async () => {
    const page = mountPage("/datasets", datasetFetch());
    try {
      expect(await screen.findByText("共 2 个数据集")).toBeTruthy();
      const root = document.querySelector<HTMLElement>('.dataset-tree-name[title="按格式"]');
      expect(root).not.toBeNull();
      expect(root?.textContent).toBe("按格式");
      const meta = root?.parentElement?.querySelector<HTMLElement>(".dataset-tree-meta");
      expect(meta?.textContent).toBe("1 个 · 2.05 KB");
      expect(meta?.getAttribute("title")).toBe("2,048 B");
      expect(document.body.textContent).not.toMatch(/2,048 B(?! )/);
    } finally {
      page.close();
    }
  });
  // 契约：详情页里所有表格在自己的容器里横向滚动，不撑宽整页。
  it("详情页每张表格都带横向滚动容器", async () => {
    const page = mountPage("/datasets", datasetFetch());
    try {
      fireEvent.click(await screen.findByRole("button", { name: "打开 libero_10" }));
      expect(await screen.findByRole("heading", { name: "libero_10" })).toBeTruthy();
      await screen.findByRole("region", { name: "链接状态" });
      const main = document.querySelector("main") as HTMLElement;
      const tables = main.querySelectorAll(".ant-table");
      // 数据块表已移除，详情只保留链接状态表。
      expect(tables).toHaveLength(1);
      tables.forEach((table) => {
        const scroller = table.querySelector<HTMLElement>(".ant-table-content");
        expect(scroller?.style.overflowX).toBe("auto");
      });
    } finally {
      page.close();
    }
  });

  // 契约：顶栏提供快捷刷新与开源下载入口；详情页顶栏前置查看原文件与关联作业按钮，空跳转与空诊断区块自动隐藏，有诊断时前置醒目汇总。
  it("顶栏快捷入口与详情前置按钮、一致性诊断汇总及空区块隐藏均生效", async () => {
    const requests: Request[] = [];
    const fallback = datasetFetch(requests);
    let withDiagnostic = false;
    const page = mountPage("/datasets", (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/datasets/detail") {
        return Promise.resolve(
          Response.json({
            ...detail,
            entries: [taskEntry],
            diagnostics: withDiagnostic
              ? [
                  {
                    level: "warning",
                    category: "input",
                    stage: "检查导航一致性",
                    source: "平台",
                    objects: [{ key: "entry_path", value: taskEntry.entry_path }],
                    rule: "INFO_FPS_MISMATCH",
                    actual: "20",
                    expected: "30",
                    consequence: "索引帧率与原文件不同",
                    next_step: "核对数据集信息中的 FPS",
                    error_chain: [],
                  },
                ]
              : [],
          }),
        );
      }
      return fallback(request);
    });
    try {
      expect(await screen.findByText("共 2 个数据集")).toBeTruthy();
      expect(screen.getByRole("link", { name: "开源下载" }).getAttribute("href")).toBe(
        "/downloads",
      );
      const listBeforeRefresh = requests.filter(
        (r) => new URL(r.url).pathname === "/api/datasets",
      ).length;
      const filtersBeforeRefresh = requests.filter(
        (r) => new URL(r.url).pathname === "/api/datasets/filters",
      ).length;
      fireEvent.click(screen.getByRole("button", { name: "刷新" }));
      await waitFor(() => {
        expect(
          requests.filter((r) => new URL(r.url).pathname === "/api/datasets").length,
        ).toBeGreaterThan(listBeforeRefresh);
        expect(
          requests.filter((r) => new URL(r.url).pathname === "/api/datasets/filters").length,
        ).toBeGreaterThan(filtersBeforeRefresh);
      });

      fireEvent.click(screen.getByRole("button", { name: "打开 libero_10" }));
      const detailSection = await screen.findByRole("region", { name: "数据集详情" });
      const header = detailSection.querySelector("header") as HTMLElement;
      expect(within(header).getByRole("button", { name: "查看原文件" })).toBeTruthy();
      expect(screen.getAllByRole("button", { name: "查看原文件" })).toHaveLength(1);
      // 仅单一入口时隐藏空的跨视图跳转区块，0 诊断时不留空 .browser-detail-section。
      expect(screen.queryByRole("heading", { name: "跨视图跳转" })).toBeNull();
      expect(screen.queryByText(/项数据集检查提示/)).toBeNull();
      detailSection.querySelectorAll(".browser-detail-section").forEach((section) => {
        expect(section.children.length).toBeGreaterThan(0);
      });

      withDiagnostic = true;
      fireEvent.click(screen.getByRole("button", { name: "编辑" }));
      fireEvent.click(await screen.findByRole("button", { name: "取消" }));
      expect(await screen.findByText("发现 1 项数据集检查提示")).toBeTruthy();
      expect(screen.getByText(/核对数据集信息中的 FPS/)).toBeTruthy();

      fireEvent.click(screen.getByRole("button", { name: "关联作业" }));
      await waitFor(() => {
        expect(page.router.state.location.pathname).toBe("/jobs");
        expect(page.router.state.location.search).toMatchObject({ q: "libero_10" });
      });
    } finally {
      page.close();
    }
  });

  // 契约：跨分页勾选数据集不丢失前序页选择，批量分类等待后继写作业终态，关闭重开弹窗清空旧进度与提示。
  it("跨分页勾选保留全部已选数据集，批量分类等待写作业完成且重开弹窗清空残留进度", async () => {
    const requests: Request[] = [];
    const fallback = datasetFetch(requests);
    const page1Item = {
      ...detail.entry,
      dataset_id: "dataset-p1",
      name: "page1_alpha",
      canonical_entry_path: "按任务/page1_alpha",
      entries: [{ ...taskEntry, dataset_id: "dataset-p1", name: "page1_alpha" }],
      robot_model: "franka",
      storage_roots: ["dataset1"],
      data_origin: "unknown",
      fps: [30],
      scene: [],
      tasks: [],
      indexed_at: "2026-10-29T12:00:00Z",
      size: detail.dataset_size,
    };
    const page2Item = {
      ...page1Item,
      dataset_id: "dataset-p2",
      name: "page2_beta",
      canonical_entry_path: "按任务/page2_beta",
      entries: [{ ...taskEntry, dataset_id: "dataset-p2", name: "page2_beta" }],
    };
    let writePolls = 0;
    const submittedDatasetIds: string[] = [];
    const page = mountPage("/datasets", async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/datasets") {
        requests.push(request);
        const offset = Number(url.searchParams.get("offset") ?? "0");
        return Response.json({
          items: offset >= 1 ? [page2Item] : [page1Item],
          total: 2,
          offset,
          limit: 1,
          indexed_at: "2026-10-29T12:00:00Z",
        });
      }
      if (url.pathname.endsWith("/editable-fields")) {
        return Response.json({
          dataset_id: url.pathname.split("/")[3],
          document: "数据集信息.json",
          sha256: "sha-batch",
          offset: 0,
          limit: 50,
          total: 2,
          fields: [
            { path: ["scene"], label: "场景", value: [], editable: true },
            { path: ["data_origin"], label: "数据来源", value: "未知", editable: true },
          ],
        });
      }
      if (url.pathname === "/api/navigation/fields/preview" && request.method === "POST") {
        const body = (await request.clone().json()) as { dataset_id: string };
        submittedDatasetIds.push(body.dataset_id);
        const previewId = body.dataset_id === "dataset-p1" ? "701" : "702";
        return Response.json({
          ...completedJob,
          job_id: previewId,
          type_name: "nav_fields_preview",
        });
      }
      if (url.pathname === "/api/jobs" && url.searchParams.get("type_name") === "nav_write_apply") {
        return Response.json({
          items: [
            {
              ...completedJob,
              job_id: "801",
              type_name: "nav_write_apply",
              state: "running",
              summary: null,
              parameters: { preview_job_id: "701" },
            },
            {
              ...completedJob,
              job_id: "802",
              type_name: "nav_write_apply",
              state: "running",
              summary: null,
              parameters: { preview_job_id: "702" },
            },
          ],
          next_cursor: null,
        });
      }
      if (url.pathname === "/api/jobs/801" || url.pathname === "/api/jobs/802") {
        writePolls += 1;
        const done = writePolls >= 2;
        return Response.json({
          ...completedJob,
          job_id: url.pathname.slice("/api/jobs/".length),
          type_name: "nav_write_apply",
          state: done ? "completed" : "running",
          summary: done ? completedJob.summary : null,
        });
      }
      if (url.pathname === "/api/jobs/701" || url.pathname === "/api/jobs/702") {
        return Response.json({
          ...completedJob,
          job_id: url.pathname.slice("/api/jobs/".length),
          type_name: "nav_fields_preview",
        });
      }
      return fallback(request);
    });
    try {
      expect(await screen.findByText("page1_alpha")).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "批量分类标注" }));
      const rowCheckboxP1 = screen.getAllByRole("checkbox").at(-1);
      if (!rowCheckboxP1) throw new Error("第 1 页行勾选框缺失");
      fireEvent.click(rowCheckboxP1);
      expect(screen.getByRole("button", { name: "编辑所选分类（1）" })).toBeTruthy();

      // 翻到第 2 页后第 1 页选择仍保留，继续勾选第 2 页数据集变为 2 个
      fireEvent.click(screen.getByTitle("2"));
      expect(await screen.findByText("page2_beta")).toBeTruthy();
      expect(screen.getByRole("button", { name: "编辑所选分类（1）" })).toBeTruthy();
      const rowCheckboxP2 = screen.getAllByRole("checkbox").at(-1);
      if (!rowCheckboxP2) throw new Error("第 2 页行勾选框缺失");
      fireEvent.click(rowCheckboxP2);
      fireEvent.click(screen.getByRole("button", { name: "编辑所选分类（2）" }));

      const modal = await screen.findByRole("dialog");
      expect(within(modal).getByText("批量分类标注（已选 2 个数据集）")).toBeTruthy();
      fireEvent.mouseDown(within(modal).getByRole("combobox", { name: "批量数据来源" }));
      fireEvent.click(await screen.findByRole("option", { name: "开源下载" }));
      fireEvent.click(within(modal).getByRole("button", { name: "提交批量标注" }));

      expect(await within(modal).findByText("已完成 2 个数据集的分类标注更新。")).toBeTruthy();
      expect(submittedDatasetIds).toEqual(["dataset-p1", "dataset-p2"]);
      expect(writePolls).toBeGreaterThanOrEqual(2);

      // 关闭弹窗后再选中打开，不应残留上次的完成横幅或 100% 进度条
      fireEvent.click(within(modal).getByRole("button", { name: /关\s*闭/ }));
      await waitFor(() => {
        expect(modal.className).toContain("ant-zoom-leave");
      });
      const rowCheckboxReopen = screen.getAllByRole("checkbox").at(-1);
      if (!rowCheckboxReopen) throw new Error("重开勾选框缺失");
      fireEvent.click(rowCheckboxReopen);
      fireEvent.click(screen.getByRole("button", { name: "编辑所选分类（1）" }));
      const reopenedModal = await screen.findByRole("dialog");
      expect(
        await within(reopenedModal).findByRole("button", { name: "提交批量标注" }),
      ).toBeTruthy();
      expect(within(reopenedModal).queryByText(/已完成 .* 个数据集的分类标注更新/)).toBeNull();
      expect(within(reopenedModal).queryByRole("progressbar")).toBeNull();
    } finally {
      page.close();
    }
  });
});
