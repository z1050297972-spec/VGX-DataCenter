// M2-B 模型架构准入与权重仓库前端契约测试：通过真实 Router、Query 与内存 HTTP 替身覆盖全部三页签与数据集详情嵌入卡片。
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import type { Job } from "../api/jobs";
import { completedJob, job as baseRunningJob } from "../jobs/testSupport";
import { mountPage } from "../scheduling/pageTestSupport";
import {
  createModelsFetch,
  memberAccount,
  readonlyRootArchitecture,
  sampleArchitecture,
  sampleScanSnapshot,
  sampleStorageRoots,
  sampleWeight,
  type RecordedCall,
} from "./testSupport";

function firstElement<T extends HTMLElement>(elements: T[]): T {
  const first = elements[0];
  expect(first).toBeDefined();
  if (!first) throw new Error("未找到预期元素");
  return first;
}

describe("模型与权重页面（/models）", () => {
  // 契约：底部胶囊主菜单仅新增 1 个“模型与权重”入口；/models 支持 URL query tab 切换三页签。
  it("支持三页签 URL 切换并保留底部主菜单单一入口", async () => {
    const page = mountPage("/models", createModelsFetch());
    try {
      expect(await screen.findByRole("heading", { name: "模型与权重" })).toBeTruthy();
      const nav = screen.getByRole("navigation", { name: "主菜单" });
      expect(within(nav).getAllByRole("link", { name: /模型/ })).toHaveLength(1);
      expect(within(nav).getByRole("link", { name: "模型与权重" }).getAttribute("href")).toBe(
        "/models",
      );

      fireEvent.click(screen.getByRole("tab", { name: "数据集检查" }));
      await waitFor(() => {
        expect(page.router.state.location.search).toMatchObject({ tab: "admission" });
      });
      expect(await screen.findByRole("button", { name: "开始检查" })).toBeTruthy();
      expect(screen.getByText("一、你需要做什么")).toBeTruthy();
      expect(screen.getByText("二、都会检查哪些内容（LeRobot 12 项）")).toBeTruthy();
      expect(screen.getByText("三、你要注意什么")).toBeTruthy();
      expect(screen.getByText(/rdp inspect-lerobot --deep/)).toBeTruthy();
      expect(screen.getByText(/--rate-tol 0\.001/)).toBeTruthy();
      expect(screen.getByText(/RDP_CONFIG/)).toBeTruthy();

      fireEvent.click(screen.getByRole("tab", { name: "权重仓库" }));
      await waitFor(() => {
        expect(page.router.state.location.search).toMatchObject({ tab: "weights" });
      });
      expect(await screen.findByText("LingBot-VLA v2 基座权重")).toBeTruthy();
    } finally {
      page.close();
    }
  });

  // 契约：Tab 1 管理员可保存全局默认权重根（仅列 model_weights/mixed 且可写根）、发起补建目录、模板新建、编辑与停用恢复。
  it("Tab 1 管理员完成全局默认配置、补建目录、模板新建架构与编辑提示验证", async () => {
    const calls: RecordedCall[] = [];
    const page = mountPage("/models?tab=architectures", createModelsFetch({ calls }));
    try {
      expect(await screen.findByText("lingbot_vla_v2")).toBeTruthy();

      // 验证默认权重存储盘下拉过滤掉了 dataset 根与只读权重根。
      fireEvent.mouseDown(screen.getByRole("combobox", { name: "默认权重存储盘" }));
      expect(await screen.findByRole("option", { name: /nas_weights/ })).toBeTruthy();
      expect(screen.getByRole("option", { name: /nas_mixed/ })).toBeTruthy();
      expect(screen.queryByRole("option", { name: /dataset1/ })).toBeNull();
      expect(screen.queryByRole("option", { name: /nas_readonly_weights/ })).toBeNull();
      fireEvent.click(screen.getByRole("option", { name: /nas_mixed/ }));
      fireEvent.click(screen.getByRole("button", { name: "保存默认配置" }));
      expect(await screen.findByText("全局默认权重存储配置已保存。")).toBeTruthy();
      expect(calls.some((c) => c.method === "PUT" && c.pathname === "/api/models/settings")).toBe(
        true,
      );

      // 点击「补建目录」提交 /ensure-dir。
      fireEvent.click(firstElement(screen.getAllByRole("button", { name: "补建目录" })));
      expect(await screen.findByText(/物理目录补建作业（#501）/)).toBeTruthy();

      // 管理员新建架构：验证模板仅编辑人工清单，不再展示架构阈值。
      fireEvent.click(screen.getByRole("button", { name: "新建架构" }));
      const modal = await screen.findByRole("dialog", { name: "新建模型架构" });
      expect(within(modal).getByDisplayValue("lingbot_vla_v2")).toBeTruthy();
      expect(within(modal).getByText(/LeRobot 12 项检查独立运行/)).toBeTruthy();
      expect(within(modal).queryByLabelText("校验标量列未包裹为 list")).toBeNull();
      expect(within(modal).queryByLabelText(/action==state/)).toBeNull();

      fireEvent.click(within(modal).getByRole("button", { name: "新增清单项" }));
      expect(within(modal).getByDisplayValue("custom_check_3")).toBeTruthy();
      fireEvent.change(within(modal).getByLabelText("架构标识"), {
        target: { value: "custom_vla_v3" },
      });
      fireEvent.change(within(modal).getByLabelText("架构显示名称"), {
        target: { value: "Custom VLA v3" },
      });
      fireEvent.click(within(modal).getByRole("button", { name: "创建架构" }));
      expect(await screen.findByText(/已创建模型架构「Custom VLA v3」/)).toBeTruthy();
      const createCall = calls.find(
        (c) => c.method === "POST" && c.pathname === "/api/models/architectures",
      );
      expect(createCall?.body).toMatchObject({
        slug: "custom_vla_v3",
      });
      expect(createCall?.body).toHaveProperty(
        "check_spec.manual_checklist.2.key",
        "custom_check_3",
      );

      // 管理员编辑架构：明确提示不移动物理目录、修改规则递增 spec_version，且 slug 禁用。
      fireEvent.click(firstElement(screen.getAllByRole("button", { name: "编辑" })));
      const editDialog = await screen.findByRole("dialog", { name: /编辑模型架构/ });
      expect(within(editDialog).getByText(/修改名称不会改变磁盘目录/)).toBeTruthy();
      expect(within(editDialog).getByText(/系统会升级规则版本/)).toBeTruthy();
      expect(within(editDialog).getByLabelText<HTMLInputElement>("架构标识").disabled).toBe(true);
      fireEvent.click(within(editDialog).getByRole("button", { name: "保存修改" }));
      expect(await screen.findByText(/已更新模型架构/)).toBeTruthy();
    } finally {
      page.close();
    }
  });

  // 契约：普通成员在 Tab 1 只读查看默认权重配置、隐藏管理员按钮，仅对有写权的架构可见“补建目录”。
  it("Tab 1 普通成员隐藏管理员按钮且按存储盘写权控制补建目录按钮", async () => {
    const page = mountPage(
      "/models?tab=architectures",
      createModelsFetch({ account: memberAccount }),
    );
    try {
      expect(await screen.findByText("LingBot-VLA v2")).toBeTruthy();
      expect(screen.getByText("默认权重存放位置")).toBeTruthy();
      expect(screen.queryByRole("button", { name: "保存默认配置" })).toBeNull();
      expect(screen.queryByRole("button", { name: "新建架构" })).toBeNull();
      expect(screen.queryByRole("button", { name: "编辑" })).toBeNull();
      expect(screen.queryByRole("button", { name: "停用" })).toBeNull();
      // 成员对 nas_weights 有 read_write，对 nas_mixed 仅 read，因此只有 1 个补建目录按钮。
      expect(screen.getAllByRole("button", { name: "补建目录" })).toHaveLength(1);
    } finally {
      page.close();
    }
  });

  // 契约：当没有任何可写的模型权重/混合存储盘时，Tab 1 默认配置卡片展示引导提示并提供直达 /storage-roots 链接。
  it("Tab 1 无可用权重存储盘时提示用途规则并可跳转至存储盘页面", async () => {
    const page = mountPage(
      "/models?tab=architectures",
      createModelsFetch({
        storageRoots: sampleStorageRoots.filter(
          (root) => root.usage_kind === "dataset" || !root.writable,
        ),
        settings: {
          default_storage_root_name: null,
          default_base_rel_dir: null,
          updated_at: null,
          updated_by_account_id: null,
        },
      }),
    );
    try {
      expect(await screen.findByText("当前没有可用的模型权重存储盘")).toBeTruthy();
      const link = screen.getByRole("link", {
        name: "前往「存储盘」查看 NAS 接入流程并登记或调整用途",
      });
      expect(link.getAttribute("href")).toBe("/storage-roots");
    } finally {
      page.close();
    }
  });

  // 契约：Tab 1 状态分段筛选严格隔离启用中与已停用架构；无已停用架构时切到「已停用」展示空状态，切到「全部」时启用中排在已停用之前。
  it("Tab 1 状态分段筛选严格隔离启用中/已停用并在全部视图按启用优先排序", async () => {
    const retiredEarly = {
      ...sampleArchitecture,
      arch_id: 1,
      slug: "legacy_vla",
      name: "Legacy VLA",
      status: "retired" as const,
    };
    const activeLater = {
      ...readonlyRootArchitecture,
      arch_id: 2,
      slug: "active_vla",
      name: "Active VLA",
      status: "active" as const,
    };
    const page = mountPage(
      "/models?tab=architectures",
      createModelsFetch({ architectures: [retiredEarly, activeLater] }),
    );
    try {
      expect(await screen.findByText("active_vla")).toBeTruthy();
      expect(screen.queryByText("legacy_vla")).toBeNull();

      // 切到「已停用」仅显示已停用架构，不混入启用中架构。
      fireEvent.click(screen.getByText("已停用 (1)"));
      expect(await screen.findByText("legacy_vla")).toBeTruthy();
      expect(screen.queryByText("active_vla")).toBeNull();

      // 切到「全部」显示两者，且启用中排在已停用前面（即使已停用 arch_id 更小）。
      fireEvent.click(screen.getByText("全部 (2)"));
      expect(await screen.findByText("active_vla")).toBeTruthy();
      expect(screen.getByText("legacy_vla")).toBeTruthy();
      const rows = Array.from(document.querySelectorAll("tbody tr.ant-table-row")).map(
        (tr) => tr.textContent,
      );
      expect(rows).toHaveLength(2);
      expect(rows[0]).toContain("active_vla");
      expect(rows[1]).toContain("legacy_vla");
    } finally {
      page.close();
    }

    // 仅存在启用中架构时，切到「已停用」应为空状态而不显示启用中架构。
    const onlyActivePage = mountPage(
      "/models?tab=architectures",
      createModelsFetch({ architectures: [activeLater] }),
    );
    try {
      expect(await screen.findByText("active_vla")).toBeTruthy();
      fireEvent.click(screen.getByText("已停用 (0)"));
      expect(await screen.findByText("暂无已停用架构")).toBeTruthy();
      expect(screen.queryByText("active_vla")).toBeNull();
    } finally {
      onlyActivePage.close();
    }
  });

  // 契约：检查页默认填入 0.001 的 rate_tol（可编辑并做边界校验），运行中展示 incomplete（正在执行）而不提前读 report.json，完成后按原样展示 pass/warn 报告。
  it("检查页校验并透传 rate_tol，运行态展示 incomplete，完成后原样切换报告", async () => {
    const base = createModelsFetch();
    const rawWarn = '{  "verdict": "warn", "新字段": 7 }\n';
    const rawPass = '{"verdict":"pass","other":true}';
    let running = true;
    let reportsRequested = false;
    let submitted: unknown;
    const page = mountPage("/models?tab=admission", async (req) => {
      const url = new URL(req.url);
      if (url.pathname === "/api/jobs" && req.method === "POST") {
        submitted = await req.json();
        return Response.json({ ...baseRunningJob, job_id: "501" }, { status: 201 });
      }
      if (url.pathname === "/api/jobs/501")
        return Response.json({ ...(running ? baseRunningJob : completedJob), job_id: "501" });
      if (url.pathname === "/api/models/datasets/dataset-14/validations/501/reports") {
        reportsRequested = true;
        return Response.json(["link/a/report.json", "link/b/report.json"]);
      }
      if (
        url.pathname === "/api/datasets/dataset-14/file" &&
        url.searchParams.get("link_name") === "link"
      ) {
        return new Response(url.searchParams.get("path") === "a/report.json" ? rawWarn : rawPass);
      }
      return base(req);
    });
    try {
      const rateTolInput = await screen.findByRole<HTMLInputElement>("textbox", {
        name: /时间步长与视频帧率偏差率/,
      });
      expect(rateTolInput.value).toBe("0.001");
      expect(
        screen.getByText(/视频帧率及相邻帧时间步长相对 1\/fps 的允许偏差比例；默认 0\.001/),
      ).toBeTruthy();

      fireEvent.mouseDown(screen.getByRole("combobox", { name: "选择数据集" }));
      fireEvent.click(await screen.findByRole("option", { name: /libero_10/ }));
      const button = screen.getByRole("button", { name: "开始检查" });
      await waitFor(() => {
        expect(button.hasAttribute("disabled")).toBe(false);
      });

      // 非法或空值时给出明确提示并禁止提交。
      for (const bad of ["", "-0.1", "1.2"]) {
        fireEvent.change(rateTolInput, { target: { value: bad } });
        expect(screen.getByText(/请输入 \[0, 1\) 区间内的有限非负数值/)).toBeTruthy();
        expect(button.hasAttribute("disabled")).toBe(true);
      }

      fireEvent.change(rateTolInput, { target: { value: "0.005" } });
      await waitFor(() => {
        expect(button.hasAttribute("disabled")).toBe(false);
      });
      fireEvent.click(button);
      await waitFor(() => {
        expect(submitted).toEqual({
          type_name: "dataset_validation",
          parameters: { dataset_id: "dataset-14", rate_tol: 0.005 },
        });
      });
      expect(await screen.findByText(/数据集检查 #501/)).toBeTruthy();
      expect(screen.getByText("incomplete（正在执行）")).toBeTruthy();
      expect(reportsRequested).toBe(false);

      running = false;
      await page.cache.invalidateQueries({ queryKey: ["jobs"] });
      expect((await screen.findByText(/新字段/)).textContent).toBe(rawWarn);
      expect(screen.getByText("warn（存在告警）")).toBeTruthy();
      fireEvent.mouseDown(screen.getByRole("combobox", { name: "报告路径" }));
      fireEvent.click(await screen.findByTitle("link/b/report.json"));
      expect(await screen.findByText(rawPass)).toBeTruthy();
      expect(screen.getByText("pass（通过）")).toBeTruthy();
    } finally {
      page.close();
    }
  });

  // 契约：默认填入 0.001 可直接提交，工具致命错误时展示包含命令行、退出码、子集路径与 stderr 的完整诊断卡片。
  it("默认 rate_tol 可直接提交，致命错误时在诊断卡片完整透传 debug 原因", async () => {
    const base = createModelsFetch();
    let submitted: unknown;
    const failedJob = {
      ...completedJob,
      job_id: "502",
      state: "completed",
      summary: { ...completedJob.summary, state: "completed", outcome: "failed" },
      diagnostics: [
        {
          source: "lerobot_validator",
          rule: "工具运行必须正常完成并产出合法 report.json",
          total: 1,
          samples: [
            {
              level: "error",
              category: "external",
              stage: "数据集检查",
              source: "lerobot_validator",
              objects: [
                { key: "directory", value: "/tmp/ds/sub_err" },
                { key: "returncode", value: "2" },
                {
                  key: "command",
                  value: "python -m lerobot_validator /tmp/ds/sub_err --rate-tol 0.001",
                },
                {
                  key: "stderr_tail",
                  value: "Traceback (most recent call last):\nPermissionError: cannot read meta",
                },
              ],
              actual: "工具退出码 2：PermissionError: cannot read meta",
              expected: "12 项检查工具正常退出并返回 0 或 2",
              consequence: "该子集未生成报告，检查作业终止",
              rule: "工具运行必须正常完成并产出合法 report.json",
              next_step: "结合 stderr 与退出码排查权限或参数问题",
              error_chain: [],
            },
          ],
        },
      ],
    };
    const page = mountPage("/models?tab=admission", async (req) => {
      const url = new URL(req.url);
      if (url.pathname === "/api/jobs" && req.method === "POST") {
        submitted = await req.json();
        return Response.json(failedJob, { status: 201 });
      }
      if (url.pathname === "/api/jobs/502") return Response.json(failedJob);
      if (url.pathname === "/api/models/datasets/dataset-14/validations/502/reports")
        return Response.json([]);
      return base(req);
    });
    try {
      fireEvent.mouseDown(await screen.findByRole("combobox", { name: "选择数据集" }));
      fireEvent.click(await screen.findByRole("option", { name: /libero_10/ }));
      const button = screen.getByRole("button", { name: "开始检查" });
      await waitFor(() => {
        expect(button.hasAttribute("disabled")).toBe(false);
      });
      fireEvent.click(button);
      await waitFor(() => {
        expect(submitted).toEqual({
          type_name: "dataset_validation",
          parameters: { dataset_id: "dataset-14", rate_tol: 0.001 },
        });
      });
      expect(await screen.findByText(/实际：工具退出码 2：PermissionError/)).toBeTruthy();
      expect(screen.getByText(/directory=\/tmp\/ds\/sub_err/)).toBeTruthy();
      expect(
        screen.getByText(
          /command=python -m lerobot_validator \/tmp\/ds\/sub_err --rate-tol 0\.001/,
        ),
      ).toBeTruthy();
      expect(screen.getByText(/工具错误输出（stderr_tail）/)).toBeTruthy();
      expect(
        screen.getByText(
          /Traceback \(most recent call last\):\s*PermissionError: cannot read meta/,
        ),
      ).toBeTruthy();
    } finally {
      page.close();
    }
  });

  it("Tab 3 权重仓库验证扫描 transferring 防呆、手动占位路径复制及无删盘/多余字段契约", async () => {
    const calls: RecordedCall[] = [];
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const page = mountPage("/models?tab=weights", createModelsFetch({ calls }));
    try {
      expect(await screen.findByText("LingBot-VLA v2 基座权重")).toBeTruthy();
      expect(screen.getAllByText("5.00 GB").length).toBeGreaterThan(0);

      // 严禁出现物理删除文件按钮。
      expect(screen.queryByRole("button", { name: /删除/ })).toBeNull();

      // 关联数据集标签可跳转 /datasets。
      const datasetLink = screen.getByRole("link", { name: "dataset-14" });
      expect(datasetLink.getAttribute("href")).toContain("/datasets");

      // 打开「扫描新权重并入账」：验证 transferring 候选被防呆禁用，干净候选可一键预填登记。
      fireEvent.click(screen.getByRole("button", { name: "扫描新权重并入账" }));
      const scanDialog = await screen.findByRole("dialog", { name: /扫描新权重并入账/ });
      expect(await within(scanDialog).findByText("ckpt_syncing_now")).toBeTruthy();
      expect(within(scanDialog).getByText("检测到文件可能仍在传输中（防呆保护）")).toBeTruthy();
      expect(
        within(scanDialog).getByRole<HTMLButtonElement>("button", { name: "传输中暂禁入账" })
          .disabled,
      ).toBe(true);

      // 点击干净候选「一键预填登记」，弹出预填好的精简权重表单。
      fireEvent.click(within(scanDialog).getByRole("button", { name: "一键预填登记" }));
      const formDialog = await screen.findByRole("dialog", { name: "手动登记 / 占位模型权重" });
      expect(within(formDialog).getByLabelText<HTMLInputElement>("一级权重目录名").value).toBe(
        "ckpt_posttrain_clean",
      );
      expect(within(formDialog).getByLabelText<HTMLInputElement>("权重名称").value).toBe(
        "ckpt_posttrain_clean",
      );
      // 严禁出现 weight_format 或 source_note 字段。
      expect(
        within(formDialog).queryByText(/weight_format|权重格式|source_note|来源备注/i),
      ).toBeNull();

      fireEvent.change(within(formDialog).getByLabelText("权重名称"), {
        target: { value: "LingBot 微调实验 01" },
      });
      fireEvent.click(within(formDialog).getByRole("button", { name: "提交登记 / 占位" }));

      // 提交后突出展示完整落盘路径并提供一键复制按钮。
      expect(
        await within(formDialog).findByText(
          "/mnt/nas_weights/models/lingbot_vla_v2/weights/ckpt_posttrain_clean",
        ),
      ).toBeTruthy();
      fireEvent.click(within(formDialog).getByRole("button", { name: "一键复制路径" }));
      await waitFor(() => {
        expect(writeText).toHaveBeenCalledWith(
          "/mnt/nas_weights/models/lingbot_vla_v2/weights/ckpt_posttrain_clean",
        );
      });
      fireEvent.click(within(formDialog).getByRole("button", { name: /完\s*成/ }));

      // 编辑已有权重元信息并归档（不删盘）。
      fireEvent.click(firstElement(screen.getAllByRole("button", { name: "编辑" })));
      const editWeightDialog = await screen.findByRole("dialog", { name: /编辑权重/ });
      expect(
        within(editWeightDialog).queryByText(/weight_format|权重格式|source_note|来源备注/i),
      ).toBeNull();
      fireEvent.change(within(editWeightDialog).getByLabelText("权重说明"), {
        target: { value: "已核验基座权重" },
      });
      fireEvent.click(within(editWeightDialog).getByRole("button", { name: "保存权重信息" }));
      expect(await screen.findByText(/已更新权重/)).toBeTruthy();
      expect(
        calls.some((c) => c.method === "PATCH" && c.pathname === "/api/models/weights/101"),
      ).toBe(true);
    } finally {
      page.close();
    }
  });

  it("数据集详情页嵌入 DatasetModelsCard 只展示关联权重与反查跳转", async () => {
    const calls: RecordedCall[] = [];
    const page = mountPage(
      "/datasets?selected=%E6%8C%89%E4%BB%BB%E5%8A%A1/libero_10",
      createModelsFetch({ calls }),
    );
    try {
      const region = await screen.findByRole("region", { name: "关联权重" });
      expect(within(region).queryByText("快速检查")).toBeNull();
      const weightLink = await within(region).findByRole("link", {
        name: "LingBot-VLA v2 基座权重",
      });
      expect(weightLink.getAttribute("href")).toContain("/models?tab=weights");
    } finally {
      page.close();
    }
  });

  it("权重架构筛选不传给数据集检查", async () => {
    // 验证 /models?tab=weights&archId=1 下切换架构筛选同步更新 URL，切页签来回不回弹到旧 archId=1。
    const weightsPage = mountPage("/models?tab=weights&archId=1", createModelsFetch());
    try {
      expect(await screen.findByText("LingBot-VLA v2 基座权重")).toBeTruthy();
      fireEvent.mouseDown(screen.getByRole("combobox", { name: "按架构筛选权重" }));
      fireEvent.click(await screen.findByRole("option", { name: /Pi0 混合根架构/ }));
      await waitFor(() => {
        expect(weightsPage.router.state.location.search).toMatchObject({
          tab: "weights",
          archId: 2,
        });
      });
      fireEvent.click(screen.getByRole("tab", { name: "数据集检查" }));
      await waitFor(() => {
        expect(weightsPage.router.state.location.search).toMatchObject({
          tab: "admission",
        });
        expect(weightsPage.router.state.location.search).not.toHaveProperty("archId");
      });
      fireEvent.click(screen.getByRole("tab", { name: "权重仓库" }));
      await waitFor(() => {
        expect(weightsPage.router.state.location.search).toMatchObject({
          tab: "weights",
          archId: 2,
        });
      });
      fireEvent.click(screen.getByRole("button", { name: "刷新大小与磁盘状态" }));
      expect(await screen.findByText(/权重目录扫描 #/)).toBeTruthy();
    } finally {
      weightsPage.close();
    }
  });

  // 契约：WeightsScanModal 最近扫描失败且无快照时不显示「尚未执行过权重扫描」，且超过 50 项候选自动开启分页。
  it("WeightsScanModal 扫描失败无快照时展示错误横幅，且候选超 50 项时分页渲染", async () => {
    const baseSummary = completedJob.summary;
    if (!baseSummary) throw new Error("测试样本缺失摘要");
    const failedScanJob: Job = {
      ...completedJob,
      job_id: "79",
      state: "completed",
      summary: {
        ...baseSummary,
        outcome: "failed",
        failed_items: 1,
      },
      diagnostics: [
        {
          source: "weights_scan",
          rule: "WEIGHTS_ROOT_OFFLINE",
          total: 1,
          error_count: 1,
          warning_count: 0,
          samples: [
            {
              level: "error",
              category: "external",
              stage: "scan",
              source: "weights_scan",
              objects: [],
              rule: "WEIGHTS_ROOT_OFFLINE",
              actual: "权重存储盘挂载离线",
              expected: "在线",
              consequence: "未能生成候选快照",
              next_step: "恢复挂载后重试",
              error_chain: [],
            },
          ],
        },
      ],
    };
    const manyCandidates = Array.from({ length: 55 }, (_, idx) => ({
      storage_rel_path: `cand_${String(idx + 1).padStart(2, "0")}`,
      full_disk_path: `/mnt/nas_weights/cand_${String(idx + 1).padStart(2, "0")}`,
      size_bytes: 1024,
      file_count: 1,
      disk_status: "present" as const,
      transferring_reason: null,
      latest_mtime: "2026-12-05T09:10:00Z",
    }));

    let returnManyCandidates = false;
    const baseFetch = createModelsFetch({});
    const page = mountPage("/models?tab=weights", (req) => {
      const url = new URL(req.url);
      if (url.pathname.endsWith("/weights/scan/latest")) {
        return Promise.resolve(
          Response.json(
            returnManyCandidates
              ? {
                  arch_id: 1,
                  job: { ...completedJob, job_id: "80" },
                  snapshot: {
                    ...sampleScanSnapshot,
                    job_id: 80,
                    unregistered_candidates: manyCandidates,
                  },
                }
              : { arch_id: 1, job: failedScanJob, snapshot: null },
          ),
        );
      }
      return baseFetch(req);
    });
    try {
      expect(await screen.findByText("LingBot-VLA v2 基座权重")).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "扫描新权重并入账" }));
      const scanDialog = await screen.findByRole("dialog", { name: /扫描新权重并入账/ });
      expect(await within(scanDialog).findAllByText(/权重存储盘挂载离线/)).toBeTruthy();
      expect(within(scanDialog).queryByText(/尚未执行过权重扫描/)).toBeNull();

      // 切换为 55 项候选快照并点击刷新：首页显示 cand_01 不显示 cand_55，翻到第 2 页显示 cand_55。
      returnManyCandidates = true;
      fireEvent.click(await within(scanDialog).findByRole("button", { name: /刷新扫描结果/ }));
      expect(await within(scanDialog).findByText("cand_01")).toBeTruthy();
      expect(within(scanDialog).queryByText("cand_55")).toBeNull();
      fireEvent.click(within(scanDialog).getByTitle("2"));
      expect(await within(scanDialog).findByText("cand_55")).toBeTruthy();
      fireEvent.click(within(scanDialog).getByRole("button", { name: "Close" }));
    } finally {
      page.close();
    }
  });

  // 契约：WeightFormModal 关联训练数据集支持远端按名称搜索超百位数据集、保留已有标签且不创建裸名称非法 tag。
  it("WeightFormModal 支持远端关键词搜索超百位数据集并保留既有跨页标签", async () => {
    const calls: RecordedCall[] = [];
    const baseFetch = createModelsFetch({
      calls,
      weights: [
        {
          ...sampleWeight,
          dataset_ids: ["dataset-150"],
          dataset_names: { "dataset-150": "agibot_150" },
        },
      ],
    });
    const page = mountPage("/models?tab=weights", (req) => {
      const url = new URL(req.url);
      if (url.pathname === "/api/datasets") {
        const q = url.searchParams.get("q") ?? "";
        if (q === "dataset-150") {
          return Promise.resolve(
            Response.json({
              items: [{ dataset_id: "dataset-150", name: "agibot_150", entries: [] }],
              total: 1,
              offset: 0,
              limit: 50,
              indexed_at: "2026-12-05T00:00:00Z",
            }),
          );
        }
        if (q === "pusht_200") {
          return Promise.resolve(
            Response.json({
              items: [{ dataset_id: "dataset-200", name: "pusht_200", entries: [] }],
              total: 1,
              offset: 0,
              limit: 50,
              indexed_at: "2026-12-05T00:00:00Z",
            }),
          );
        }
      }
      return baseFetch(req);
    });
    try {
      expect(await screen.findByText(/agibot_150 \(dataset-150\)/)).toBeTruthy();
      fireEvent.click(firstElement(screen.getAllByRole("button", { name: "编辑" })));
      const dialog = await screen.findByRole("dialog", { name: /编辑权重/ });
      expect(await within(dialog).findByText("agibot_150 (dataset-150)")).toBeTruthy();

      const dsSelect = within(dialog).getByRole("combobox", { name: "关联训练数据集" });
      fireEvent.mouseDown(dsSelect);
      fireEvent.change(dsSelect, { target: { value: "pusht_200" } });
      fireEvent.click(await screen.findByRole("option", { name: "pusht_200 (dataset-200)" }));
      // 既有已选标签在远程搜索切换后依然完整保留可读名称。
      expect(within(dialog).getByText("agibot_150 (dataset-150)")).toBeTruthy();

      fireEvent.click(within(dialog).getByRole("button", { name: "保存权重信息" }));
      await waitFor(() => {
        const patchCall = calls.find(
          (c) => c.method === "PATCH" && c.pathname === "/api/models/weights/101",
        );
        expect(patchCall?.body).toMatchObject({
          dataset_ids: ["dataset-150", "dataset-200"],
        });
      });
    } finally {
      page.close();
    }
  });

  // 契约：WeightsTab 直接使用后端随权重返回的 dataset_names（零 N+1 listDatasets 请求），且超 3 个关联标签自动折叠并支持展开收起。
  it("Tab 3 权重页零 N+1 请求直接展示数据集名称并折叠超 3 个关联标签", async () => {
    const calls: RecordedCall[] = [];
    const manyIds = ["ds-1", "ds-2", "ds-3", "ds-4", "ds-5"];
    const manyNames: Record<string, string> = {
      "ds-1": "alpha_1",
      "ds-2": "alpha_2",
      "ds-3": "alpha_3",
      "ds-4": "alpha_4",
      "ds-5": "alpha_5",
    };
    const page = mountPage(
      "/models?tab=weights",
      createModelsFetch({
        calls,
        weights: [{ ...sampleWeight, dataset_ids: manyIds, dataset_names: manyNames }],
      }),
    );
    try {
      expect(await screen.findByText("alpha_1 (ds-1)")).toBeTruthy();
      expect(screen.getByText("alpha_3 (ds-3)")).toBeTruthy();
      expect(screen.queryByText("alpha_4 (ds-4)")).toBeNull();
      // 整个权重页加载不发起任何 /api/datasets N+1 请求。
      expect(calls.filter((c) => c.pathname === "/api/datasets")).toHaveLength(0);

      fireEvent.click(screen.getByRole("button", { name: /展开其余 2 个关联数据集/ }));
      expect(await screen.findByText("alpha_4 (ds-4)")).toBeTruthy();
      expect(screen.getByText("alpha_5 (ds-5)")).toBeTruthy();

      fireEvent.click(screen.getByRole("button", { name: /收起关联数据集/ }));
      expect(screen.queryByText("alpha_4 (ds-4)")).toBeNull();
    } finally {
      page.close();
    }
  });

  // 契约：区分机器人训练架构与独立通用模型（Qwen/FLUX/SAM），支持权重解绑为独立模型、免绑架构登记以及安全删除空架构。
  it("支持将通用模型权重解绑或登记为独立模型，并安全删除无关联权重的误建架构", async () => {
    const calls: RecordedCall[] = [];
    const emptyMistakenArch = {
      ...readonlyRootArchitecture,
      arch_id: 3,
      slug: "qwen",
      name: "Qwen 系列",
      weight_count: 0,
      total_weight_size_bytes: 0,
    };
    const page = mountPage(
      "/models?tab=architectures",
      createModelsFetch({
        calls,
        architectures: [sampleArchitecture, emptyMistakenArch],
      }),
    );
    try {
      expect(await screen.findByText(/这里只登记「机器人训练准入架构」/)).toBeTruthy();
      expect(screen.getByText(/Qwen、FLUX、SAM/)).toBeTruthy();

      // 有权重的架构禁用删除按钮；无关联权重的误建架构可安全删除且不删物理文件。
      const disabledDeleteBtn = await screen.findByRole("button", {
        name: "删除 LingBot-VLA v2",
      });
      expect(disabledDeleteBtn.hasAttribute("disabled")).toBe(true);
      fireEvent.click(screen.getByRole("button", { name: "删除 Qwen 系列" }));
      fireEvent.click(await screen.findByRole("button", { name: "确认删除" }));
      expect(await screen.findByText(/已删除架构「Qwen 系列」/)).toBeTruthy();
      expect(
        calls.some((c) => c.method === "DELETE" && c.pathname === "/api/models/architectures/3"),
      ).toBe(true);

      // 切换到权重仓库，新增一条独立通用模型（如 Qwen3-VL-4B-Instruct），不绑定任何训练架构。
      fireEvent.click(screen.getByRole("tab", { name: "权重仓库" }));
      expect(await screen.findByText("LingBot-VLA v2 基座权重")).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "手动登记 / 占位" }));
      const createDialog = await screen.findByRole("dialog", { name: "手动登记 / 占位模型权重" });
      fireEvent.mouseDown(within(createDialog).getByRole("combobox", { name: "所属模型架构" }));
      fireEvent.click(
        await screen.findByRole("option", {
          name: /独立模型（不绑定架构，如 Qwen \/ FLUX \/ SAM）/,
        }),
      );
      fireEvent.change(within(createDialog).getByLabelText("分类子目录"), {
        target: { value: "qwen" },
      });
      fireEvent.change(within(createDialog).getByLabelText("一级权重目录名"), {
        target: { value: "Qwen3-VL-4B-Instruct" },
      });
      fireEvent.change(within(createDialog).getByLabelText("权重名称"), {
        target: { value: "Qwen3-VL-4B-Instruct" },
      });
      fireEvent.click(within(createDialog).getByRole("button", { name: "提交登记 / 占位" }));
      expect(await within(createDialog).findByText(/已登记占位/)).toBeTruthy();
      fireEvent.click(within(createDialog).getByRole("button", { name: /完\s*成/ }));

      const createStandaloneCall = calls.find(
        (c) => c.method === "POST" && c.pathname === "/api/models/weights",
      );
      expect(createStandaloneCall?.body).toMatchObject({
        arch_id: null,
        storage_root_name: "nas_weights",
        base_rel_dir: "qwen",
        name: "Qwen3-VL-4B-Instruct",
        storage_rel_path: "Qwen3-VL-4B-Instruct",
      });

      // 按「独立模型（不绑定架构）」筛选，仅显示刚刚登记的独立模型，不混入架构权重。
      fireEvent.mouseDown(screen.getByRole("combobox", { name: "按架构筛选权重" }));
      fireEvent.click(
        await screen.findByRole("option", {
          name: /独立模型（不绑定架构，如 Qwen \/ FLUX \/ SAM）/,
        }),
      );
      expect((await screen.findAllByText("Qwen3-VL-4B-Instruct")).length).toBeGreaterThan(0);
      expect(screen.getByText("独立模型（不绑定架构）")).toBeTruthy();
      await waitFor(() => {
        expect(screen.queryByText("LingBot-VLA v2 基座权重")).toBeNull();
      });
    } finally {
      page.close();
    }
  });

  // 契约：进入数据集检查页签默认展开引导卡片，完整交代 12 项校验、三步操作与可写/只读盘约束，且支持折叠收起。
  it("进入数据集检查页默认展开 12 项校验与只读盘命令行引导并支持收起", async () => {
    const page = mountPage("/models?tab=admission", createModelsFetch());
    try {
      expect(await screen.findByText("数据集检查说明：LeRobot 12 项校验与注意事项")).toBeTruthy();
      expect(screen.getByText("一、你需要做什么")).toBeTruthy();
      expect(screen.getByText("选择数据集与偏差率")).toBeTruthy();
      expect(screen.getByText("点击「开始检查」")).toBeTruthy();
      expect(screen.getByText("切换路径查看原样报告")).toBeTruthy();

      expect(screen.getByText("二、都会检查哪些内容（LeRobot 12 项）")).toBeTruthy();
      expect(screen.getByText("目录与核心文件")).toBeTruthy();
      expect(screen.getByText("Parquet 分片与 MP4 逐流解码帧数比对")).toBeTruthy();
      expect(screen.getByText("步长 1/fps 与视频帧率对齐")).toBeTruthy();
      expect(screen.getByText("特征 names 声明完整")).toBeTruthy();

      expect(screen.getByText("三、你要注意什么")).toBeTruthy();
      expect(screen.getByText(/nas_platform/)).toBeTruthy();
      expect(screen.getByText(/dataset1/)).toBeTruthy();
      expect(
        screen.getByText(/rdp inspect-lerobot --deep <数据集目录> --rate-tol 0\.001/),
      ).toBeTruthy();
      expect(screen.getByText(/RDP_CONFIG/)).toBeTruthy();
      expect(screen.getByText(/单子集失败不覆盖旧报告/)).toBeTruthy();

      // 支持按需折叠与重新展开。
      fireEvent.click(screen.getByText("数据集检查说明：LeRobot 12 项校验与注意事项"));
      await waitFor(() => {
        const panel = document.querySelector(".models-guide-collapse .ant-collapse-item");
        expect(panel?.classList.contains("ant-collapse-item-active")).toBe(false);
      });
    } finally {
      page.close();
    }
  });
});
