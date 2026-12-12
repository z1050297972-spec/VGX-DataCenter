// 分类通过真实 Router、Query 与 HTTP 边界验证，期望编码独立取自工单词表。
import { beforeEach, it, expect } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { mountPage } from "../scheduling/pageTestSupport";
import { datasetFetch, detail } from "./testSupport";
import { originFetch } from "./originTestSupport";

beforeEach(() => {
  window.localStorage.clear();
});

// 契约：场景单选、任务多选显示计数；URL 恢复任务数组，列表都按重复参数传任务交集。
it("分类条件往返 URL 并同时传给列表与树", async () => {
  const requests: Request[] = [];
  const page = mountPage(
    "/datasets?scene=tabletop&tasks=%5B%22pick_place%22%5D",
    datasetFetch(requests),
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: /收纳整理 1/ }));
    await waitFor(() => {
      expect(page.router.state.location.search).toMatchObject({
        scene: "tabletop",
        tasks: ["pick_place", "tidy"],
      });
      for (const path of ["/api/datasets"]) {
        expect(
          requests.some((request) => {
            const url = new URL(request.url);
            return (
              url.pathname === path &&
              url.searchParams.get("scene") === "tabletop" &&
              url.searchParams.getAll("tasks").join(",") === "pick_place,tidy"
            );
          }),
        ).toBe(true);
      }
    });
    fireEvent.click(await screen.findByRole("button", { name: /全部场景/ }));
    fireEvent.click(await screen.findByRole("button", { name: /未标任务 1/ }));
    await waitFor(() => {
      expect(page.router.state.location.search.tasks).toEqual(["unlabeled"]);
    });
    fireEvent.click(screen.getByRole("button", { name: "打开 libero_10" }));
    expect(await screen.findByRole("heading", { name: "libero_10", level: 3 })).toBeTruthy();
  } finally {
    page.close();
  }
});

// 契约：列表与现场详情从同一个服务端词表取得中文名，导航型号与原始型号标签分别显示。
it("列表和详情显示分类中文名称", async () => {
  const page = mountPage(
    "/datasets",
    originFetch([], {
      "/api/datasets/detail": () =>
        Response.json({
          ...detail,
          canonical_information: {
            ...detail.information,
            content: JSON.stringify({
              title: "人工标题",
              robot_model: "Franka",
              scene: ["tabletop", "kitchen", "自定义场景"],
              tasks: ["pick_place", "tidy"],
              fields: [],
            }),
          },
        }),
    }),
  );
  try {
    const list = await screen.findByRole("region", { name: "数据集列表" });
    expect(await within(list).findByText("家居-厨房")).toBeTruthy();
    expect(within(list).getByText("抓取放置")).toBeTruthy();
    fireEvent.click(within(list).getByRole("button", { name: "打开 libero_10" }));
    const summary = await screen.findByRole("region", { name: "基本信息" });
    expect(await within(summary).findByText("桌面、家居-厨房、自定义场景")).toBeTruthy();
    expect(within(summary).getByText("抓取放置、收纳整理")).toBeTruthy();
    expect(within(summary).getByText("Franka")).toBeTruthy();
  } finally {
    page.close();
  }
});
