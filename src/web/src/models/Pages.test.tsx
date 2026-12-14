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
  sampleCheckDetail,
  sampleMatrixItems,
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

      fireEvent.click(screen.getByRole("tab", { name: "数据准入矩阵" }));
      await waitFor(() => {
        expect(page.router.state.location.search).toMatchObject({ tab: "admission" });
      });
      expect(await screen.findByText("libero_10")).toBeTruthy();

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
      expect(within(modal).getByText(/所有架构统一执行 LeRobot 11 项校验/)).toBeTruthy();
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

  // 契约：Tab 2 准入矩阵支持仅看过期筛选、勾选批量快速/深度检查、一键重检过期、导出 ACL 清单及审核抽屉完整 L1/L2/L3 与保存。
  it("Tab 2 准入矩阵筛选、批量/过期重检、导出清单与审核抽屉 L3 证据及保存", async () => {
    const calls: RecordedCall[] = [];
    const createUrlSpy = vi.fn(() => "blob:mock-manifest");
    const revokeUrlSpy = vi.fn();
    vi.stubGlobal(
      "URL",
      Object.assign(URL, { createObjectURL: createUrlSpy, revokeObjectURL: revokeUrlSpy }),
    );

    const page = mountPage("/models?tab=admission", createModelsFetch({ calls }));
    try {
      expect(await screen.findByText("libero_10")).toBeTruthy();
      expect(screen.getByText("kitchen_stale")).toBeTruthy();
      expect(screen.getByText("数据与规则均变更")).toBeTruthy();
      expect(screen.getByText("3/4")).toBeTruthy();

      // 勾选第一行发起深度全检。
      const tableBody = document.querySelector("tbody");
      expect(tableBody).not.toBeNull();
      const firstRowBox = firstElement(within(tableBody as HTMLElement).getAllByRole("checkbox"));
      fireEvent.click(firstRowBox);
      fireEvent.click(screen.getByRole("button", { name: "深度全检" }));
      expect(await screen.findByText(/已提交「批量深度全检」作业/)).toBeTruthy();
      const deepCall = calls.find(
        (c) => c.method === "POST" && c.pathname === "/api/models/architectures/1/checks",
      );
      expect(deepCall?.body).toEqual({ dataset_ids: ["dataset-14"], deep: true });

      // 一键重检过期数据集仅提交 kitchen_stale (dataset-20)。
      fireEvent.click(screen.getByRole("button", { name: /一键重检过期数据集/ }));
      await waitFor(() => {
        const staleCall = calls.filter(
          (c) => c.method === "POST" && c.pathname === "/api/models/architectures/1/checks",
        )[1];
        expect(staleCall?.body).toEqual({ dataset_ids: ["dataset-20"], deep: false });
      });

      // 导出通过子集清单并校验 3 项筛选条件透传与 ACL 权限过滤提示。
      const anchorClickSpy = vi
        .spyOn(HTMLAnchorElement.prototype, "click")
        .mockImplementation(() => undefined);
      fireEvent.click(screen.getByRole("checkbox", { name: "仅已审核「可进管线」" }));
      fireEvent.click(screen.getByRole("checkbox", { name: "排除已过期数据/规则" }));
      fireEvent.click(screen.getByRole("checkbox", { name: "仅严格通过（不含告警）" }));
      fireEvent.click(screen.getByRole("button", { name: "下载 JSON 清单" }));
      expect(
        await screen.findByText(/已按当前账号存储盘权限过滤并附带 data_signature/),
      ).toBeTruthy();
      const manifestGetCall = calls.find(
        (c) => c.method === "GET" && c.pathname === "/api/models/architectures/1/manifest",
      );
      expect(manifestGetCall?.search).toContain("include_warn=false");
      expect(manifestGetCall?.search).toContain("only_ready=true");
      expect(manifestGetCall?.search).toContain("exclude_stale=true");
      expect(createUrlSpy).toHaveBeenCalledTimes(1);
      expect(anchorClickSpy).toHaveBeenCalledTimes(1);
      anchorClickSpy.mockRestore();

      // 保存至服务器并验证绝对路径展示、复制按钮及 3 个 lingbot_pretrain_utils 快捷直达链接。
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, "clipboard", {
        value: { writeText },
        configurable: true,
      });
      fireEvent.click(screen.getByRole("button", { name: "保存至服务器 / 送往 L4 工具" }));
      const expectedSavedPath = "/var/lib/rdp/state/manifests/lingbot_vla_v2-v2-manifest.json";
      expect(await screen.findByText(expectedSavedPath)).toBeTruthy();
      const manifestSaveCall = calls.find(
        (c) => c.method === "POST" && c.pathname === "/api/models/architectures/1/manifest/save",
      );
      expect(manifestSaveCall?.body).toEqual({
        include_warn: false,
        only_ready: true,
        exclude_stale: true,
      });
      fireEvent.click(screen.getByRole("button", { name: "复制路径" }));
      await waitFor(() => {
        expect(writeText).toHaveBeenCalledWith(expectedSavedPath);
      });
      const expectedModes = [
        ["verify_group", "前往 L4 管线验收（verify_group）"],
        ["norm_stats", "前往计算归一化统计（norm_stats）"],
        ["export_txt", "前往导出 .txt 清单（export_txt）"],
      ] as const;
      for (const [mode, label] of expectedModes) {
        const href = screen.getByRole("link", { name: label }).getAttribute("href") ?? "";
        const parsed = new URL(href, "http://localhost");
        expect(parsed.pathname).toBe("/tools");
        expect(parsed.searchParams.get("toolId")).toBe("lingbot_pretrain_utils");
        expect(parsed.searchParams.get("mode")).toBe(mode);
        expect(parsed.searchParams.get("manifest")).toBe(expectedSavedPath);
        expect(parsed.searchParams.get("passOnly")).toBe("true");
        expect(parsed.searchParams.get("onlyReady")).toBe("true");
        expect(parsed.searchParams.get("excludeStale")).toBe("true");
      }

      // 点击「查看上集群 5 步流程」展开完整 5 步交付流程说明。
      fireEvent.click(screen.getByRole("button", { name: "查看上集群 5 步流程" }));
      expect(
        await screen.findByText("从本页导出到传上远端 GPU 训练集群：完整 5 步交付流程"),
      ).toBeTruthy();
      expect(screen.getByText("构建发布并传训练集群")).toBeTruthy();

      // 打开审核抽屉：验证左栏 L1/L2 与离线跳过，右栏 L3 证据、原文件直达链接与人工审核保存。
      fireEvent.click(firstElement(screen.getAllByRole("button", { name: "审核抽屉" })));
      expect(await screen.findByText("LeRobot 版本允许")).toBeTruthy();
      expect(screen.getByText("相机路数告警")).toBeTruthy();
      expect(screen.getByText(/left_joint_0, gripper/)).toBeTruthy();
      expect(screen.getByText("observation.images.top")).toBeTruthy();
      expect(screen.getByText("640×480")).toBeTruthy();
      expect(screen.getByText("0 B 帧")).toBeTruthy();
      expect(screen.getByText("pick up the red block")).toBeTruthy();
      expect(
        screen.getByRole("link", { name: "前往数据集详情 / 原文件查看器" }).getAttribute("href"),
      ).toContain("/datasets");

      // 展开第二个离线跳过子集，确认展示离线跳过提示而非失败。
      fireEvent.click(screen.getByText("/mnt/offline_nas/libero_10_sub2"));
      expect(await screen.findByText("存储盘离线已跳过（未计为不通过）")).toBeTruthy();

      // 填写备注并保存人工审核。
      fireEvent.change(screen.getByLabelText("审核总备注"), {
        target: { value: "视角与夹爪语义核验通过，可进管线" },
      });
      fireEvent.click(screen.getByRole("button", { name: "保存人工审核" }));
      expect(await screen.findByText("人工复核清单与准入结论已保存。")).toBeTruthy();
      expect(
        calls.some(
          (c) =>
            c.method === "PUT" &&
            c.pathname === "/api/models/architectures/1/checks/dataset-14/review",
        ),
      ).toBe(true);
    } finally {
      page.close();
    }
  });

  // 契约：Tab 3 权重仓库严格遵守精简表单契约（无 weight_format/source_note/物理删盘），支持扫描 transferring 防呆与手动占位复制路径。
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

  // 契约：数据集详情页嵌入「模型架构准入与关联权重」卡片，展示准入状态、支持快速检查与打开审核抽屉及权重反查跳转。
  it("数据集详情页嵌入 DatasetModelsCard 并支持快速检查、审核抽屉与权重反查跳转", async () => {
    const calls: RecordedCall[] = [];
    const page = mountPage(
      "/datasets?selected=%E6%8C%89%E4%BB%BB%E5%8A%A1/libero_10",
      createModelsFetch({ calls }),
    );
    try {
      const region = await screen.findByRole("region", { name: "模型架构准入与关联权重" });
      expect((await within(region).findAllByText("LingBot-VLA v2")).length).toBeGreaterThan(0);
      expect(within(region).getByText("部分通过")).toBeTruthy();
      const weightLink = within(region).getByRole("link", { name: "LingBot-VLA v2 基座权重" });
      expect(weightLink.getAttribute("href")).toContain("/models?tab=weights");

      fireEvent.click(within(region).getByRole("button", { name: "快速检查" }));
      expect(
        await within(region).findByText(/已提交「LingBot-VLA v2」快速准入检查作业/),
      ).toBeTruthy();

      fireEvent.click(within(region).getByRole("button", { name: "审核抽屉" }));
      expect(await screen.findByText("LeRobot 版本允许")).toBeTruthy();
    } finally {
      page.close();
    }
  });

  // 新版报告直接展示工具的项号和定位，抽样不显示为整库完成，也不提示补跑旧的证据卡。
  it("展示统一校验的失败证据和未覆盖范围", async () => {
    const checkDetail = {
      ...sampleCheckDetail,
      auto_verdict: "fail" as const,
      auto_report: {
        version: 2,
        coverage: "sampled",
        sampled_subsets: true,
        discovered_total: 42,
        subsets: [
          {
            subset_path: "/fake/part",
            verdict: "fail",
            l1_checks: [
              {
                number: 6,
                code: "lerobot_06",
                status: "fail",
                title: "6. 帧编号、全局索引与分片",
                detail: "data/file-003.parquet 行 5，index=7，期望 5",
              },
              {
                number: 11,
                code: "lerobot_11",
                status: "incomplete",
                title: "11. 时间步长与视频帧率",
                detail: "视频流损坏，无法读取帧率",
              },
            ],
          },
        ],
      },
    };
    let downloaded: Blob | undefined;
    vi.stubGlobal(
      "URL",
      Object.assign(URL, {
        createObjectURL: (blob: Blob) => {
          downloaded = blob;
          return "blob:validation";
        },
        revokeObjectURL: vi.fn(),
      }),
    );
    let filename = "";
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      filename = this.download;
    });
    const page = mountPage("/models?tab=admission", createModelsFetch({ checkDetail }));
    try {
      expect(await screen.findByText("libero_10")).toBeTruthy();
      fireEvent.click(firstElement(screen.getAllByRole("button", { name: "审核抽屉" })));
      expect(await screen.findByText("6. 帧编号、全局索引与分片")).toBeTruthy();
      expect(screen.getByText(/file-003.parquet 行 5/)).toBeTruthy();
      expect(screen.getByText("未完成")).toBeTruthy();
      expect(screen.getByText("视频流损坏，无法读取帧率")).toBeTruthy();
      expect(screen.getByText(/已发现至少 42 个/)).toBeTruthy();
      expect(screen.queryByText(/暂无 L3/)).toBeNull();
      // 下载保留失败项和覆盖度，不能误用仅含通过子集的训练清单。
      fireEvent.click(screen.getByRole("button", { name: "下载校验报告 JSON" }));
      expect(filename).toBe("dataset-14-validation-88.json");
      if (!downloaded) throw new Error("未下载校验报告");
      expect(downloaded.type).toContain("application/json");
      expect(JSON.parse(await downloaded.text()) as unknown).toEqual({
        ...checkDetail.auto_report,
        dataset_id: checkDetail.dataset_id,
        dataset_name: checkDetail.dataset_name,
        arch_slug: checkDetail.arch_slug,
        job_id: checkDetail.last_job_id,
        verdict: "fail",
      });
    } finally {
      click.mockRestore();
      vi.unstubAllGlobals();
      page.close();
    }
  });

  // 契约：审核抽屉中 L1 标量 list 封装 / v3 tasks.parquet 索引失败项渲染带参直跳 /tools 的快捷修复链接，通过项不渲染。
  it("审核抽屉 L1 失败项渲染带 toolId/mode/inputPath 的 /tools 快捷修复直达链接", async () => {
    const brokenSubsetPath = "/mnt/dataset1/lerobot/libero_10_broken";
    const failCheckDetail = {
      ...sampleCheckDetail,
      auto_verdict: "fail" as const,
      subset_total: 1,
      subset_passed: 0,
      subset_failed: 1,
      subset_skipped_offline: 0,
      auto_report: {
        version: 1,
        deep: false,
        spec_version: 2,
        checked_at: "2026-12-05T09:00:00Z",
        subsets: [
          {
            subset_path: brokenSubsetPath,
            storage_root_name: "dataset1",
            source_label: "broken",
            status: "fail",
            verdict: "fail",
            offline_reason: null,
            shallow: null,
            l1_checks: [
              {
                layer: "L1",
                code: "l1_scalar_column_list_type",
                status: "fail",
                title: "标量列未包裹为 list",
                detail: "observation.timestamp 列类型为 fixed_size_list",
                evidence: {
                  recommended_tool_id: "lerobot_lingbot_adapters",
                  recommended_mode: "fix_scalar",
                },
              },
              {
                layer: "L1",
                code: "l1_v3_tasks_parquet_index",
                status: "fail",
                title: "v3.0 tasks.parquet 字符串索引",
                detail: "meta/tasks.parquet 缺少字符串索引列",
              },
              {
                layer: "L1",
                code: "l1.version_allowed",
                status: "pass",
                title: "LeRobot 版本允许",
                detail: "v3.0 符合允许列表",
              },
            ],
            l2_checks: [],
            evidence: null,
            l1_fail_count: 2,
            l2_warn_count: 0,
          },
        ],
      },
    };
    const page = mountPage(
      "/models?tab=admission",
      createModelsFetch({ checkDetail: failCheckDetail }),
    );
    try {
      expect(await screen.findByText("libero_10")).toBeTruthy();
      fireEvent.click(firstElement(screen.getAllByRole("button", { name: "审核抽屉" })));

      const fixScalarLink = await screen.findByRole("link", {
        name: "前往工具库修复（fix_scalar）",
      });
      const fixScalarUrl = new URL(fixScalarLink.getAttribute("href") ?? "", "http://localhost");
      expect(fixScalarUrl.pathname).toBe("/tools");
      expect(fixScalarUrl.searchParams.get("toolId")).toBe("lerobot_lingbot_adapters");
      expect(fixScalarUrl.searchParams.get("mode")).toBe("fix_scalar");
      expect(fixScalarUrl.searchParams.get("inputPath")).toBe(brokenSubsetPath);

      const fixTasksLink = screen.getByRole("link", { name: "前往工具库修复（rw_rl）" });
      const fixTasksUrl = new URL(fixTasksLink.getAttribute("href") ?? "", "http://localhost");
      expect(fixTasksUrl.pathname).toBe("/tools");
      expect(fixTasksUrl.searchParams.get("toolId")).toBe("lerobot_lingbot_adapters");
      expect(fixTasksUrl.searchParams.get("mode")).toBe("rw_rl");
      expect(fixTasksUrl.searchParams.get("inputPath")).toBe(brokenSubsetPath);
      expect(screen.getAllByRole("link", { name: /前往工具库修复/ })).toHaveLength(2);
    } finally {
      page.close();
    }
  });

  // 契约：多链接数据集精确命中目标链接时跳 /tools 传 datasetId + linkName（不传 inputPath）；容器链接内部子路径保留精确 inputPath（不传 datasetId/linkName）。
  it("审核抽屉跳修：直连多链接精确传 datasetId+linkName，容器子路径保留精确 inputPath", async () => {
    const multiLinkCheck = {
      ...sampleCheckDetail,
      dataset_id: "dataset-14",
      auto_verdict: "fail" as const,
      subset_total: 2,
      subset_passed: 0,
      subset_failed: 2,
      subset_skipped_offline: 0,
      dataset_links: [
        { name: "主任务A", source_path: "/mnt/dataset1/lerobot/multi_a" },
        { name: "故障子集B", source_path: "/mnt/dataset1/lerobot/multi_b" },
        { name: "整库容器", source_path: "/mnt/dataset1/lerobot/container_box" },
      ],
      auto_report: {
        version: 1,
        deep: false,
        spec_version: 2,
        checked_at: "2026-12-05T09:00:00Z",
        subsets: [
          {
            subset_path: "/mnt/dataset1/lerobot/multi_b/",
            storage_root_name: "dataset1",
            source_label: "故障子集B",
            status: "fail",
            verdict: "fail",
            offline_reason: null,
            shallow: null,
            l1_checks: [
              {
                layer: "L1",
                code: "l1_scalar_column_list_type",
                status: "fail",
                title: "标量列未包裹为 list",
                detail: "multi_b 标量列异常",
              },
            ],
            l2_checks: [],
            evidence: null,
            l1_fail_count: 1,
            l2_warn_count: 0,
          },
          {
            subset_path: "/mnt/dataset1/lerobot/container_box/sub_003",
            storage_root_name: "dataset1",
            source_label: "整库容器",
            status: "fail",
            verdict: "fail",
            offline_reason: null,
            shallow: null,
            l1_checks: [
              {
                layer: "L1",
                code: "l1_v3_tasks_parquet_index",
                status: "fail",
                title: "v3.0 tasks.parquet 字符串索引",
                detail: "sub_003 tasks.parquet 异常",
              },
            ],
            l2_checks: [],
            evidence: null,
            l1_fail_count: 1,
            l2_warn_count: 0,
          },
        ],
      },
    };
    const page = mountPage(
      "/models?tab=admission",
      createModelsFetch({ checkDetail: multiLinkCheck }),
    );
    try {
      expect(await screen.findByText("libero_10")).toBeTruthy();
      fireEvent.click(firstElement(screen.getAllByRole("button", { name: "审核抽屉" })));

      // 1. 首个面板默认展开：精确命中「故障子集B」导航链接，传 datasetId + linkName，不传 inputPath。
      const directLink = await screen.findByRole("link", {
        name: "前往工具库修复（fix_scalar）",
      });
      const directUrl = new URL(directLink.getAttribute("href") ?? "", "http://localhost");
      expect(directUrl.pathname).toBe("/tools");
      expect(directUrl.searchParams.get("toolId")).toBe("lerobot_lingbot_adapters");
      expect(directUrl.searchParams.get("mode")).toBe("fix_scalar");
      expect(directUrl.searchParams.get("datasetId")).toBe("dataset-14");
      expect(directUrl.searchParams.get("linkName")).toBe("故障子集B");
      expect(directUrl.searchParams.get("inputPath")).toBeNull();

      // 2. 展开第二个面板：位于「整库容器」内部子路径，保留精确 inputPath，不传 datasetId/linkName。
      fireEvent.click(screen.getByText("/mnt/dataset1/lerobot/container_box/sub_003"));
      const containerLink = await screen.findByRole("link", {
        name: "前往工具库修复（rw_rl）",
      });
      const containerUrl = new URL(containerLink.getAttribute("href") ?? "", "http://localhost");
      expect(containerUrl.pathname).toBe("/tools");
      expect(containerUrl.searchParams.get("toolId")).toBe("lerobot_lingbot_adapters");
      expect(containerUrl.searchParams.get("mode")).toBe("rw_rl");
      expect(containerUrl.searchParams.get("inputPath")).toBe(
        "/mnt/dataset1/lerobot/container_box/sub_003",
      );
      expect(containerUrl.searchParams.get("datasetId")).toBeNull();
      expect(containerUrl.searchParams.get("linkName")).toBeNull();
    } finally {
      page.close();
    }
  });

  // 契约：失败或取消的模型作业绝不显示绿色「已完成」，运行中实时展示阶段进度与取消入口，失败后保留红色横幅与诊断卡。
  it("准入矩阵运行中展示实时阶段进度，作业失败时展示错误横幅与诊断卡且绝不误报绿色已完成", async () => {
    let jobPhase: "running" | "failed" = "running";
    const runningCheckJob: Job = {
      ...baseRunningJob,
      job_id: "501",
      type_name: "model_arch_check",
      display_name: "模型架构准入检查",
      state: "running",
      progress: {
        stage_index: 1,
        stage_count: 2,
        stage_name: "探测视频流编码",
        done: 2,
        total: 5,
        unit: "子集",
        total_items: 5,
        failed_items: 0,
        warning_count: 0,
      },
    };
    const failedCheckJob: Job = {
      ...completedJob,
      job_id: "501",
      type_name: "model_arch_check",
      display_name: "模型架构准入检查",
      state: "completed",
      summary: {
        state: "completed",
        outcome: "failed",
        progress: runningCheckJob.progress,
        total_items: 5,
        failed_items: 1,
        warning_count: 0,
        aborted: false,
        artifacts: [],
        tool_exit_code: 1,
        elapsed_s: 6,
      },
      diagnostics: [
        {
          source: "arch_check",
          rule: "VIDEO_PROBE_TIMEOUT",
          total: 1,
          error_count: 1,
          warning_count: 0,
          samples: [
            {
              level: "error",
              category: "external",
              stage: "L1",
              source: "arch_check",
              objects: [{ key: "dataset", value: "libero_10" }],
              rule: "VIDEO_PROBE_TIMEOUT",
              actual: "ffprobe 探测超时",
              expected: "15 秒内返回视频编码信息",
              consequence: "本次准入检测中止",
              next_step: "检查存储盘响应后重新检测",
              error_chain: [],
            },
          ],
        },
      ],
    };
    const baseFetch = createModelsFetch();
    const page = mountPage("/models?tab=admission", (req) => {
      const url = new URL(req.url);
      if (url.pathname === "/api/jobs/501") {
        return Promise.resolve(
          Response.json(jobPhase === "running" ? runningCheckJob : failedCheckJob),
        );
      }
      return baseFetch(req);
    });
    try {
      expect(await screen.findByText("libero_10")).toBeTruthy();
      fireEvent.click(firstElement(screen.getAllByRole("button", { name: "快速检查" })));

      // 运行中可见阶段名、done/total 计数与内联「取消任务」按钮。
      expect(await screen.findByText("探测视频流编码")).toBeTruthy();
      expect(screen.getByText("2 / 5 子集")).toBeTruthy();
      expect(screen.getByRole("button", { name: "取消任务" })).toBeTruthy();

      // 切换为失败终态并触发重取：绝不渲染绿色「已完成」，而是渲染错误摘要与诊断卡。
      jobPhase = "failed";
      await page.cache.invalidateQueries({ queryKey: ["jobs"] });
      expect(await screen.findAllByText(/ffprobe 探测超时/)).toBeTruthy();
      expect(screen.getAllByText(/VIDEO_PROBE_TIMEOUT/).length).toBeGreaterThan(0);
      expect(screen.queryByText(/准入检测作业已完成/)).toBeNull();
    } finally {
      page.close();
    }
  });

  // 契约：DatasetModelsCard 快速检查完成后自动刷新结论；WeightsTab 切换架构同步 URL archId 且切页签不回退旧架构。
  it("DatasetModelsCard 追踪作业自动更新未检结论，且 WeightsTab 同步 URL archId 与刷新大小进度", async () => {
    let settled = false;
    const baseFetch = createModelsFetch({
      checkDetail: { ...sampleCheckDetail, auto_verdict: "unchecked" },
    });
    const datasetPage = mountPage(
      "/datasets?selected=%E6%8C%89%E4%BB%BB%E5%8A%A1/libero_10",
      (req) => {
        const url = new URL(req.url);
        if (url.pathname === "/api/jobs/501") {
          return Promise.resolve(
            Response.json(
              settled
                ? { ...completedJob, job_id: "501" }
                : { ...baseRunningJob, job_id: "501", state: "running" },
            ),
          );
        }
        if (settled && url.pathname.endsWith("/summary")) {
          return Promise.resolve(
            Response.json({
              dataset_id: "dataset-14",
              checks: [{ ...sampleCheckDetail, auto_verdict: "pass" }],
              weights: [sampleWeight],
            }),
          );
        }
        return baseFetch(req);
      },
    );
    try {
      const region = await screen.findByRole("region", { name: "模型架构准入与关联权重" });
      expect(await within(region).findByText("未检")).toBeTruthy();
      fireEvent.click(within(region).getByRole("button", { name: "快速检查" }));
      expect(await within(region).findByText(/快速准入检查 #/)).toBeTruthy();

      settled = true;
      await datasetPage.cache.invalidateQueries({ queryKey: ["jobs"] });
      expect(await within(region).findByText("通过")).toBeTruthy();
    } finally {
      datasetPage.close();
    }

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
      fireEvent.click(screen.getByRole("tab", { name: "数据准入矩阵" }));
      await waitFor(() => {
        expect(weightsPage.router.state.location.search).toMatchObject({
          tab: "admission",
          archId: 2,
        });
      });
      fireEvent.click(screen.getByRole("tab", { name: "权重仓库" }));
      await waitFor(() => {
        expect(weightsPage.router.state.location.search).toMatchObject({
          tab: "weights",
          archId: 2,
        });
      });

      // 弹窗关闭状态下点击「刷新大小与磁盘状态」内联展示扫描进度横幅。
      fireEvent.click(screen.getByRole("button", { name: "刷新大小与磁盘状态" }));
      expect(await screen.findByText(/权重目录扫描 #/)).toBeTruthy();
    } finally {
      weightsPage.close();
    }
  });

  // 契约：WeightsScanModal 最近扫描失败且无快照时不显示「尚未执行过权重扫描」，且超过 50 项候选与子集自动开启分页。
  it("WeightsScanModal 扫描失败无快照时展示错误横幅，且候选与审核子集超 50 项时分页渲染", async () => {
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
    const manySubsets = Array.from({ length: 55 }, (_, idx) => ({
      subset_path: `/mnt/dataset1/sub_${String(idx + 1).padStart(2, "0")}`,
      storage_root_name: "dataset1",
      source_label: `s${String(idx + 1)}`,
      status: "pass",
      verdict: "pass",
      offline_reason: null,
      shallow: null,
      l1_checks: [],
      l2_checks: [],
      evidence: null,
      l1_fail_count: 0,
      l2_warn_count: 0,
    }));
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
    const baseFetch = createModelsFetch({
      checkDetail: {
        ...sampleCheckDetail,
        subset_total: 55,
        auto_report: {
          version: 1,
          deep: false,
          spec_version: 2,
          checked_at: "2026-12-05T09:00:00Z",
          subsets: manySubsets,
        },
      },
    });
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

      // 切到准入矩阵打开审核抽屉：验证 55 个子集同样按每页 50 条分页。
      fireEvent.click(screen.getByRole("tab", { name: "数据准入矩阵" }));
      fireEvent.click(firstElement(await screen.findAllByRole("button", { name: "审核抽屉" })));
      expect(await screen.findByText("/mnt/dataset1/sub_01")).toBeTruthy();
      expect(screen.queryByText("/mnt/dataset1/sub_55")).toBeNull();
      const drawer = screen.getByRole("dialog", { name: /准入审核/ });
      fireEvent.click(within(drawer).getByTitle("2"));
      expect(await within(drawer).findByText("/mnt/dataset1/sub_55")).toBeTruthy();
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

  // 契约：/models 准入页支持仅导出已勾选切片、按需导出 5 列 release-input.tsv（robot_config 留空）及超过 200 条按 200 分批提交重检。
  it("Tab 2 支持勾选子集切片导出、5 列 release-input.tsv 与超过 200 条自动分批重检", async () => {
    const calls: RecordedCall[] = [];
    const blobTexts: string[] = [];
    const createUrlSpy = vi.fn((blob: Blob) => {
      void blob.text().then((text) => {
        blobTexts.push(text);
      });
      return "blob:mock-tsv";
    });
    const revokeUrlSpy = vi.fn();
    vi.stubGlobal(
      "URL",
      Object.assign(URL, { createObjectURL: createUrlSpy, revokeObjectURL: revokeUrlSpy }),
    );
    const anchorClickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);

    const baseStale = sampleMatrixItems[1];
    expect(baseStale).toBeDefined();
    if (!baseStale) throw new Error("缺少 stale 夹具");
    const manyStale = Array.from({ length: 205 }, (_, idx) => ({
      ...baseStale,
      dataset_id: `dataset-s-${String(idx + 1)}`,
      dataset_name: `stale_ds_${String(idx + 1)}`,
      freshness: "stale_data" as const,
    }));

    const page = mountPage(
      "/models?tab=admission",
      createModelsFetch({ calls, matrixItems: manyStale }),
    );
    try {
      expect(await screen.findByText("stale_ds_1")).toBeTruthy();

      // 勾选第一行后，自动启用「仅导出已勾选 (1)」，下载 TSV 与保存 L4 均透传 dataset_ids。
      const tableBody = document.querySelector("tbody") as HTMLElement;
      fireEvent.click(firstElement(within(tableBody).getAllByRole("checkbox")));
      expect(screen.getByRole("checkbox", { name: "仅导出已勾选 (1)" })).toBeTruthy();

      fireEvent.click(screen.getByRole("button", { name: "下载 release-input.tsv" }));
      expect(await screen.findByText(/已导出 5 列 release-input\.tsv/)).toBeTruthy();
      const tsvManifestCall = calls.find(
        (c) => c.method === "GET" && c.pathname === "/api/models/architectures/1/manifest",
      );
      expect(tsvManifestCall?.search).toContain("dataset_ids=dataset-s-1");
      await waitFor(() => {
        expect(blobTexts[0]).toContain(
          "source_group\trobot_config\tstorage_root\tsource_rel\ttarget_rel\n",
        );
        expect(blobTexts[0]).toContain(
          "libero_10\t\tdataset1\tlerobot/libero_10_sub1\tlerobot/libero_10_sub1",
        );
      });

      fireEvent.click(screen.getByRole("button", { name: "保存至服务器 / 送往 L4 工具" }));
      await waitFor(() => {
        const saveCall = calls.find(
          (c) => c.method === "POST" && c.pathname === "/api/models/architectures/1/manifest/save",
        );
        expect(saveCall?.body).toEqual({
          include_warn: true,
          only_ready: false,
          exclude_stale: false,
          dataset_ids: ["dataset-s-1"],
        });
      });

      // 205 条过期数据集一键重检自动按 200 + 5 顺序提交两次 POST /checks。
      fireEvent.click(screen.getByRole("button", { name: /一键重检过期数据集 \(205\)/ }));
      expect(await screen.findByText(/已按每批 200 条分 2 批提交/)).toBeTruthy();
      const checkCalls = calls.filter(
        (c) => c.method === "POST" && c.pathname === "/api/models/architectures/1/checks",
      );
      expect(checkCalls).toHaveLength(2);
      expect((checkCalls[0]?.body as { dataset_ids: string[] }).dataset_ids).toHaveLength(200);
      expect((checkCalls[1]?.body as { dataset_ids: string[] }).dataset_ids).toHaveLength(5);
    } finally {
      anchorClickSpy.mockRestore();
      page.close();
    }
  });

  // 契约：Tab 2 批量检查与清单导出采用双栏步骤卡片，实时胶囊标签联动反馈导出条件，并支持右上角展开三栏使用说明。
  it("Tab 2 批量检查与导出面板展示双栏步骤卡片、联动标签与可展开使用说明", async () => {
    const page = mountPage("/models?tab=admission", createModelsFetch());
    try {
      expect(await screen.findByText("libero_10")).toBeTruthy();
      expect(screen.getByText("批量检查数据")).toBeTruthy();
      expect(screen.getByText("筛选并导出清单")).toBeTruthy();
      expect(screen.getByText("范围：全部已通过")).toBeTruthy();
      expect(screen.getByText("结果：含警告")).toBeTruthy();
      expect(screen.getByText("审核：不限")).toBeTruthy();
      expect(screen.getByText("时效：含已过期")).toBeTruthy();

      // 勾选表格行与过滤项后，胶囊标签同步切换为收紧态。
      const tableBody = document.querySelector("tbody") as HTMLElement;
      fireEvent.click(firstElement(within(tableBody).getAllByRole("checkbox")));
      fireEvent.click(screen.getByRole("checkbox", { name: "仅已审核「可进管线」" }));
      fireEvent.click(screen.getByRole("checkbox", { name: "排除已过期数据/规则" }));
      fireEvent.click(screen.getByRole("checkbox", { name: "仅严格通过（不含告警）" }));
      expect(screen.getByText("范围：已勾选 1 个")).toBeTruthy();
      expect(screen.getByText("结果：仅严格通过")).toBeTruthy();
      expect(screen.getByText("审核：仅可进管线")).toBeTruthy();
      expect(screen.getByText("时效：仅最新")).toBeTruthy();

      // 点击卡片右上角「使用说明」展开三栏使用说明面板，并可再次收起。
      fireEvent.click(screen.getByRole("button", { name: "使用说明" }));
      expect(await screen.findByText("如何检查并导出数据集")).toBeTruthy();
      expect(
        screen.getByText(/超过 32 个子集时.*抽取 12 个.*每个选中的子集都完整校验/),
      ).toBeTruthy();
      expect(screen.getByText(/故意留空，下载后按实际配置补填/)).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "收起使用说明" }));
      expect(screen.queryByText("如何检查并导出数据集")).toBeNull();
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
});
