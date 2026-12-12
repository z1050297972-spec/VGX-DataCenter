// 两个视角共用 URL，切换只使用已缓存的分布数据。
import { it, expect } from "vitest";
import { screen, fireEvent, waitFor } from "@testing-library/react";
import { mountPage } from "../scheduling/pageTestSupport";
import { datasetFetch } from "./testSupport";

it("从场景卡切换到分布表，零值格禁用，点击有数据的格子筛选并保留格式", async () => {
  const requests: Request[] = [];
  const page = mountPage("/datasets?format=lerobot%3A2.1&offset=20", datasetFetch(requests));
  try {
    fireEvent.click(await screen.findByRole("button", { name: /桌面 1 套/ }));
    await waitFor(() => {
      expect(page.router.state.location.search.scene).toBe("tabletop");
    });
    expect(page.router.state.location.search.offset).toBeUndefined();
    expect(screen.getByRole("button", { name: /未标任务 0/ }).hasAttribute("disabled")).toBe(true);
    fireEvent.click(screen.getByText("场景 × 任务分布表"));
    const cell = await screen.findByRole("button", { name: "桌面 抓取放置 共1套" });
    expect(
      screen.getByRole("button", { name: "桌面 未标任务 共0套" }).hasAttribute("disabled"),
    ).toBe(true);
    fireEvent.click(cell);
    await waitFor(() => {
      expect(page.router.state.location.search).toMatchObject({
        view_mode: "matrix",
        scene: "tabletop",
        tasks: ["pick_place"],
        format: "lerobot:2.1",
      });
    });
    expect(cell.getAttribute("aria-pressed")).toBe("true");
    expect(
      requests.filter((r) => new URL(r.url).pathname === "/api/datasets/filters"),
    ).toHaveLength(1);
    expect(requests.some((r) => new URL(r.url).pathname.endsWith("/trees"))).toBe(false);
  } finally {
    page.close();
  }
});
it("分享的详情链接关闭后保留分类、技术条件、视角和页码", async () => {
  const page = mountPage(
    "/datasets?selected=libero_10&view_mode=matrix&scene=tabletop&offset=20&fps=20",
    datasetFetch(),
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "返回列表" }));
    await waitFor(() => {
      expect(page.router.state.location.search.selected).toBeUndefined();
    });
    expect(page.router.state.location.search).toMatchObject({
      view_mode: "matrix",
      scene: "tabletop",
      offset: 20,
      fps: 20,
    });
  } finally {
    page.close();
  }
});
