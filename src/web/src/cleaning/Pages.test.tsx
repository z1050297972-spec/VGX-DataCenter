// M4.5-04 关键验收：真实页面、路由和 HTTP 边界验证选择、权限与转换。
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { expect, it } from "vitest";
import { mountPage, pageFetch } from "../scheduling/pageTestSupport";
import { account } from "../accounts/testSupport";
import { job } from "../jobs/testSupport";
import type { CleaningPreview } from "../api/cleaning";
import {
  preview,
  destinations,
  cleaningTools,
  agibotPreview,
  agibotTools,
  g2Preview,
  g2Tools,
  pikaPreview,
  pikaTools,
} from "./testSupport";

function mountReport(
  member = false,
  snapshot: CleaningPreview = preview,
  destinationResponse = () => Response.json(destinations),
) {
  const requests: Request[] = [];
  const fallback = pageFetch(undefined, undefined, () => ({
    ...account,
    role: member ? "member" : "administrator",
  }));
  const page = mountPage("/cleaning/42", (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/cleaning-previews/42") return Promise.resolve(Response.json(snapshot));
    if (path === "/api/cleaning-previews/42/destinations")
      return Promise.resolve(destinationResponse());
    if (path === "/api/tools")
      return Promise.resolve(
        Response.json(
          snapshot.report.source_format === "agibot_native"
            ? agibotTools
            : snapshot.report.source_format === "agibot_lerobot21"
              ? g2Tools
              : snapshot.report.source_format === "pika_native"
                ? pikaTools
                : cleaningTools,
        ),
      );
    if (path === "/api/cleaning-previews/42/convert") {
      requests.push(request.clone());
      return Promise.resolve(Response.json(job, { status: 201 }));
    }
    return fallback(request);
  });
  return { ...page, requests };
}

it("清洗流程默认折叠，展开后展示六步并使用报告的文件数和规则数值", async () => {
  // 默认收起让操作表直达首屏；展开后非默认阈值与手算总大小验证流程说明来自报告。
  const page = mountReport();
  try {
    const toggle = await screen.findByText("查看清洗流程与说明");
    expect(screen.queryByRole("region", { name: "清洗流程" })).toBeNull();
    fireEvent.click(toggle);
    const process = await screen.findByRole("region", { name: "清洗流程" });
    for (const title of [
      "读取文件",
      "时间对齐",
      "判坏帧、切段",
      "文件级检查",
      "段内质量检查",
      "选择与转换",
    ]) {
      expect(within(process).getByText(title)).toBeTruthy();
    }
    expect(within(process).getByText(/本次 3 个 MCAP 文件[，、]共 130.81 GB/)).toBeTruthy();
    expect(within(process).getByText(/基准：以话题 \/camera.*10 帧\/秒/)).toBeTruthy();
    expect(within(process).getByText(/坏帧：.*默认 17.000 毫秒/)).toBeTruthy();
    expect(within(process).getByText(/切段：.*相邻基准帧间隔超过 270.000 毫秒/)).toBeTruthy();
    expect(within(process).getByText(/丢弃：短于 73 帧的段丢弃/)).toBeTruthy();
    expect(within(process).getByText("默认剔除（严重）")).toBeTruthy();
    expect(within(process).getByText("非有限值、整段静止")).toBeTruthy();
    expect(within(process).getByText("只提示（默认保留）")).toBeTruthy();
    expect(within(process).getByText(/连续静止至少 4.50 秒/)).toBeTruthy();
    expect(within(process).getByText(/相机冻结至少 2.25 秒/)).toBeTruthy();
    expect(within(process).getByText(/每 0.75 秒 抽一帧/)).toBeTruthy();
    const conversion = within(process).getByRole("list", { name: "进行转换后的六个步骤" });
    expect(within(conversion).getAllByRole("listitem")).toHaveLength(6);
  } finally {
    page.close();
  }
});

it("致命文件固定剔除并显示原因，剔除前面的文件后保留段编号前移", async () => {
  // 致命文件不能恢复；编号按最终产物从零连续计算，文件身份始终不变。
  const page = mountReport();
  try {
    const fatalSwitch = await screen.findByRole("switch", { name: "文件 broken.mcap 保留" });
    expect(fatalSwitch.hasAttribute("disabled")).toBe(true);
    expect(fatalSwitch.getAttribute("aria-checked")).toBe("false");
    expect(screen.getByText(/实际：缺少基准话题/)).toBeTruthy();
    const last = screen.getByRole("switch", { name: "文件 2 段 0 保留" }).closest("tr");
    expect(last).not.toBeNull();
    if (!last) throw new Error("缺少 episode 行");
    const numberCell = within(last).getByRole("cell", { name: "1" });
    expect(numberCell.textContent).toBe("1");
    fireEvent.click(screen.getByRole("switch", { name: "文件 first.mcap 保留" }));
    expect(numberCell.textContent).toBe("0");
    expect(screen.getByRole("switch", { name: "文件 1 段 0 保留" }).hasAttribute("disabled")).toBe(
      true,
    );
  } finally {
    page.close();
  }
});

it("切换段后更新汇总，管理员确认才发送当前选择和空间参数并跳转", async () => {
  // 默认严重段可恢复，另一个段可剔除；请求使用稳定的文件/段身份而非显示编号。
  const page = mountReport();
  try {
    fireEvent.click(await screen.findByRole("switch", { name: "文件 1 段 1 保留" }));
    fireEvent.click(screen.getByRole("switch", { name: "文件 2 段 0 保留" }));
    expect(screen.getByText("当前保留：2 个文件，2 个 episode，200 帧")).toBeTruthy();
    expect(screen.getByText("产物按两倍估算")).toBeTruthy();
    expect(screen.queryByLabelText("百分比（%）")).toBeNull();
    fireEvent.click(screen.getByText("高级空间估算参数"));
    fireEvent.change(await screen.findByLabelText("百分比（%）"), { target: { value: "200" } });
    fireEvent.change(screen.getByLabelText("偏置（GiB）"), { target: { value: "2.5" } });
    fireEvent.click(screen.getByRole("button", { name: "进行转换" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(
        "将把 2 个文件交给工具，转换后剔除 1 个 episode，产出清洗后的 LeRobot 数据集。",
      ),
    ).toBeTruthy();
    expect(page.requests).toHaveLength(0);
    fireEvent.click(within(dialog).getByRole("button", { name: "确认转换" }));
    await waitFor(() => {
      expect(page.router.state.location.pathname).toBe(`/jobs/${job.job_id}`);
    });
    expect(page.requests).toHaveLength(1);
    expect(await page.requests[0]?.json()).toEqual({
      output_root: "a",
      output_format: "v3.0",
      space_ratio_percent: 200,
      space_reserve_gib: 2.5,
      excluded_files: [0],
      excluded_episodes: [{ file_index: 2, segment_index: 0 }],
    });
  } finally {
    page.close();
  }
});

it("成员可以阅读报告但看不到进行转换按钮", async () => {
  // 权限在真实身份响应上生效，成员仍能检查报告事实。
  const page = mountReport(true);
  try {
    expect(await screen.findByRole("heading", { name: "清洗报告 #42" })).toBeTruthy();
    expect(await screen.findByText("当前保留：2 个文件，2 个 episode，200 帧")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "进行转换" })).toBeNull();
  } finally {
    page.close();
  }
});

it.each(["文件", "episode"])("全部剔除%s时禁用转换并说明原因", async (scope) => {
  // 两种空产物必须分别拦截，不能提交空文件列表或删除全部段。
  const page = mountReport();
  try {
    await screen.findByRole("switch", { name: "文件 first.mcap 保留" });
    const names =
      scope === "文件"
        ? ["文件 first.mcap 保留", "文件 last.mcap 保留"]
        : ["文件 1 段 0 保留", "文件 2 段 0 保留"];
    for (const name of names) fireEvent.click(screen.getByRole("switch", { name }));
    expect(screen.getByRole("button", { name: "进行转换" }).hasAttribute("disabled")).toBe(true);
    expect(
      screen.getByText(
        scope === "文件" ? "没有保留的文件，无法转换。" : "没有保留的 episode，无法转换。",
      ),
    ).toBeTruthy();
  } finally {
    page.close();
  }
});

// 规则说明必须使用报告快照；可变的严重检查列表以及 null 阈值不能被前端默认值覆盖。
it.each([{ severe_checks: ["non_finite", "frozen_image"] }, { severe_checks: [] }])(
  "规则说明展示快照阈值，严重检查按 $severe_checks 显示",
  async ({ severe_checks }) => {
    const snapshot: CleaningPreview = {
      ...preview,
      report: {
        ...preview.report,
        rules: {
          ...preview.report.rules,
          checks: { ...preview.report.rules.checks, severe_checks },
        },
      },
    };
    const page = mountReport(false, snapshot);
    try {
      fireEvent.click(await screen.findByText("规则说明"));
      expect(await screen.findByText("17.000 毫秒")).toBeTruthy();
      expect(screen.getByText("2.7 倍 / 270.000 毫秒")).toBeTruthy();
      expect(screen.getByText("73 帧")).toBeTruthy();
      for (const text of [
        "observation.state",
        "action",
        "4.50 秒",
        "2.25 秒",
        "0.75 秒",
        "平均亮度 < 12",
        "平均亮度 > 238",
      ]) {
        expect(screen.getByText(text)).toBeTruthy();
      }
      const source = screen.getByRole("row", { name: /state 0[.]002 0[.]7/ });
      expect(within(source).getByText("第 1 维：[-1.2, 1.3]")).toBeTruthy();
      const gripper = screen.getByRole("row", { name: /gripper 0[.]2/ });
      expect(within(gripper).getByText("不检查")).toBeTruthy();
      expect(within(gripper).getByText("未配置")).toBeTruthy();
      const unchecked = screen.getByRole("row", { name: /unchecked/ });
      expect(within(unchecked).getAllByText("不检查")).toHaveLength(2);
      const severeRow = screen.getByText("严重检查（默认剔除）").closest("tr");
      if (!severeRow) throw new Error("缺少严重检查说明");
      expect(within(severeRow).queryByText("frozen_image") !== null).toBe(
        severe_checks.includes("frozen_image"),
      );
      if (!severe_checks.length) expect(within(severeRow).getByText("无")).toBeTruthy();
      expect(screen.queryByText(/报告未提供/)).toBeNull();
    } finally {
      page.close();
    }
  },
);

it("AgiBot 报告按整集处理，体检失败固定剔除且转换只提交文件排除", async () => {
  // 用真实报告页面验证体检、严重数值问题和人工选择最终落入同一个 excluded_files。
  const page = mountReport(false, agibotPreview);
  try {
    const fatalSwitch = await screen.findByRole("switch", { name: "Episode 101 保留" });
    expect(fatalSwitch.hasAttribute("disabled")).toBe(true);
    expect(fatalSwitch.getAttribute("aria-checked")).toBe("false");
    expect(screen.getByText("缺少深度图")).toBeTruthy();
    expect(screen.getByText("可转帧数")).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: "episode ID" })).toBeTruthy();
    const severeSwitch = screen.getByRole("switch", { name: "Episode 102 保留" });
    expect(severeSwitch.hasAttribute("disabled")).toBe(false);
    expect(severeSwitch.getAttribute("aria-checked")).toBe("false");
    expect(screen.getByText("严重 · non_finite")).toBeTruthy();
    fireEvent.click(severeSwitch);
    fireEvent.click(screen.getByRole("switch", { name: "Episode 103 保留" }));
    expect(screen.getByText("当前保留：1 个 Episode，100 帧")).toBeTruthy();
    fireEvent.click(screen.getByText("查看清洗流程与说明"));
    const process = await screen.findByRole("region", { name: "清洗流程" });
    for (const title of ["体检", "数值检查", "人工确认", "转换", "帧数核对", "入库检查"]) {
      expect(within(process).getByText(title)).toBeTruthy();
    }
    expect(within(process).getByText(/连续静止至少 4.50 秒/)).toBeTruthy();
    expect(within(process).getByText(/视频不重新编码/)).toBeTruthy();
    fireEvent.click(screen.getByText("规则说明"));
    expect(await screen.findByText("数值检查规则")).toBeTruthy();
    expect(screen.getByText("4.50 秒")).toBeTruthy();
    expect(screen.queryByText("话题对齐统计")).toBeNull();
    expect(screen.queryByText("基准话题")).toBeNull();
    expect(screen.queryByText("对齐规则")).toBeNull();
    expect(screen.queryByText("相机冻结最短时长")).toBeNull();
    // 非常见默认值证明来自工具清单，而非前端写死 25 或 130。
    fireEvent.click(screen.getByText("高级空间估算参数"));
    expect(await screen.findByLabelText("百分比（%）")).toHaveProperty("value", "137");
    expect(screen.queryByText("产物按两倍估算")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "进行转换" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "确认转换" }));
    await waitFor(() => {
      expect(page.router.state.location.pathname).toBe(`/jobs/${job.job_id}`);
    });
    expect(await page.requests[0]?.json()).toEqual({
      output_root: "a",
      output_format: "v3.0",
      space_ratio_percent: 137,
      space_reserve_gib: 1,
      excluded_files: [0, 2],
      excluded_episodes: [],
    });
  } finally {
    page.close();
  }
});

it("G2 致命集不能恢复，按归档和源集身份提交原生剔除", async () => {
  // 源集号7不能被显示编号替代；整归档剔除不再提交它的集，且不出现删段倍增提示。
  const page = mountReport(false, g2Preview);
  try {
    const fatalEpisode = await screen.findByRole("switch", { name: "文件 1 段 0 保留" });
    expect(fatalEpisode.hasAttribute("disabled")).toBe(true);
    expect(fatalEpisode.getAttribute("aria-checked")).toBe("false");
    expect(screen.getByRole("columnheader", { name: "源 episode_index" })).toBeTruthy();
    expect(screen.getByText(/实际：缺视频或视频为空/)).toBeTruthy();
    expect(screen.queryByText("产物按两倍估算")).toBeNull();
    expect(screen.queryByText("话题对齐统计")).toBeNull();
    fireEvent.click(screen.getByText("查看清洗流程与说明"));
    expect(await screen.findByText(/视频只检查成员存在且非空/)).toBeTruthy();
    fireEvent.click(screen.getByRole("switch", { name: "文件 /tmp/task_42/2.tar.gz 保留" }));
    fireEvent.click(await screen.findByRole("button", { name: "进行转换" }));
    fireEvent.click(await screen.findByRole("button", { name: "确认转换" }));
    await waitFor(() => {
      expect(page.requests).toHaveLength(1);
    });
    expect(await page.requests[0]?.json()).toMatchObject({
      excluded_files: [0, 2],
      excluded_episodes: [{ file_index: 1, segment_index: 0 }],
      space_ratio_percent: 130,
    });
  } finally {
    page.close();
  }
});

it("选择 B 展示服务端预计位置并随转换提交", async () => {
  // 不在浏览器重算命名；确认请求必须携带选中根名称。
  const page = mountReport();
  try {
    fireEvent.mouseDown(await screen.findByRole("combobox", { name: "输出存储根" }));
    fireEvent.click(await screen.findByText("b · /tmp/b"));
    expect(screen.getByText(/预计入库位置.*\/tmp\/b\/转换\/sample_lerobot/)).toBeTruthy();
    fireEvent.click(screen.getByText("高级空间估算参数"));
    expect(await screen.findByText(/暂存目录规则（作业编号提交后产生）：\/tmp\/b/)).toBeTruthy();
    expect(screen.getByText(/容量与实际访问在执行前核对/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "进行转换" }));
    fireEvent.click(await screen.findByRole("button", { name: "确认转换" }));
    await waitFor(() => {
      expect(page.requests).toHaveLength(1);
    });
    expect(await page.requests[0]?.json()).toMatchObject({ output_root: "b" });
  } finally {
    page.close();
  }
});

it.each(["失效", "无可用根", "失败"])("挂载刷新%s时阻止提交且不自动换根", async (mode) => {
  // 首次选择 a；刷新后即使 b 在线也不允许自动迁移当前选择。
  let refreshed = false;
  const page = mountReport(false, preview, () => {
    if (!refreshed) return Response.json(destinations);
    if (mode === "失败") return Response.json({}, { status: 502 });
    return Response.json({
      items: destinations.items.map((item) => ({
        ...item,
        online: mode === "失效" && item.name === "b",
        reason: mode === "失效" && item.name === "b" ? null : "not_mounted",
      })),
    });
  });
  try {
    await screen.findByRole("combobox", { name: "输出存储根" });
    refreshed = true;
    fireEvent.click(screen.getByRole("button", { name: "重新检查挂载" }));
    await screen.findByText(
      mode === "失效"
        ? "已选存储根不可用，请重新选择输出存储根。"
        : mode === "无可用根"
          ? "没有在线且可写的输出存储根，无法转换。"
          : "输出存储根获取失败，请重新检查。",
    );
    expect(screen.getByRole("button", { name: "进行转换" }).hasAttribute("disabled")).toBe(true);
    expect(screen.getByText(/预计入库位置.*\/tmp\/a\//)).toBeTruthy();
    expect(page.requests).toHaveLength(0);
  } finally {
    page.close();
  }
});

it("Pika 按原生集勾选，只提交文件下标，不展示虚构的同步质量指标", async () => {
  const page = mountReport(false, pikaPreview);
  try {
    fireEvent.click(await screen.findByText("查看 Pika 预检与转换流程"));
    const process = await screen.findByRole("region", { name: "Pika 预检与转换" });
    expect(within(process).getByText("逐集预检")).toBeTruthy();
    expect(screen.queryByText("时间对齐")).toBeNull();
    expect(screen.queryByRole("columnheader", { name: "数值问题" })).toBeNull();
    expect(screen.getByText("无法读取 data.hdf5")).toBeTruthy();
    const broken = screen.getByRole("switch", { name: "Episode episode2 保留" });
    expect(broken.hasAttribute("disabled")).toBe(true);
    fireEvent.click(screen.getByRole("switch", { name: "Episode episode7 保留" }));
    fireEvent.click(screen.getByRole("button", { name: "进行转换" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/将只转换保留的 1 个原生集/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "确认转换" }));
    await waitFor(() => {
      expect(page.requests).toHaveLength(1);
    });
    expect(await page.requests[0]?.json()).toMatchObject({
      output_format: "v3.0",
      excluded_files: [0, 1],
      excluded_episodes: [],
    });
  } finally {
    page.close();
  }
});

it("支持一键剔除全部带警告项与恢复默认选择，大文件报告超过50行开启客户端分页", async () => {
  const warningIssue = {
    check: "long_static",
    severity: "hint" as const,
    message: "局部静止偏长",
    details: {
      count: 1,
      first_time_s: 2,
      ranges: [{ start_s: 2, end_s: 7 }],
      feature: null,
      topic: null,
    },
    diagnostic: preview.report.files[0]?.fatal_issues[0] ?? {
      level: "warning" as const,
      category: "input" as const,
      stage: "清洗预览",
      source: "平台",
      objects: [],
      rule: "cleaning.static",
      actual: "静止",
      expected: "运动",
      consequence: "保留但提示",
      next_step: "按需剔除",
      error_chain: [],
    },
  };
  const withWarning: CleaningPreview = {
    ...preview,
    report: {
      ...preview.report,
      episodes: preview.report.episodes.map((ep, idx) =>
        idx === 0 ? { ...ep, issues: [warningIssue] } : ep,
      ),
    },
  };
  const page = mountReport(false, withWarning);
  try {
    expect(await screen.findByText("当前保留：2 个文件，2 个 episode，200 帧")).toBeTruthy();
    // 小样本（<=50 行）隐藏分页器。
    expect(document.querySelector(".ant-pagination")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "剔除全部带警告项" }));
    expect(screen.getByText("当前保留：2 个文件，1 个 episode，100 帧")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "恢复默认选择" }));
    expect(screen.getByText("当前保留：2 个文件，2 个 episode，200 帧")).toBeTruthy();
  } finally {
    page.close();
  }

  const baseFile = preview.report.files[1];
  if (!baseFile) throw new Error("缺少基础文件夹具");
  const manyFilesSnapshot: CleaningPreview = {
    ...preview,
    report: {
      ...preview.report,
      files: Array.from({ length: 55 }, (_, idx) => ({
        ...baseFile,
        file_index: idx,
        path: `batch_${String(idx)}.mcap`,
        fatal_issues: [],
        default_excluded: false,
      })),
      episodes: [],
    },
  };
  const largePage = mountReport(false, manyFilesSnapshot);
  try {
    expect(await screen.findByText("batch_0.mcap")).toBeTruthy();
    expect(screen.getByText("batch_49.mcap")).toBeTruthy();
    expect(screen.queryByText("batch_50.mcap")).toBeNull();
    expect(document.querySelector(".ant-pagination")).not.toBeNull();
  } finally {
    largePage.close();
  }
});
