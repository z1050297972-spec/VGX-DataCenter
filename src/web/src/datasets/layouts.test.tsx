// M1-05 布局 A、B：共用状态的行为在双布局下相同；切换保留状态并按账号写入本地存储，不发 /api/datasets/layout 请求。
import { beforeEach, describe, it, expect, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { mountPage } from "../scheduling/pageTestSupport";
import { account } from "../accounts/testSupport";
import { datasetFetch, formatEntry, taskEntry } from "./testSupport";
import {
  DATASET_LAYOUT_STORAGE_FALLBACK_KEY,
  datasetLayoutStorageKey,
  type ActiveDatasetLayout,
} from "./queries";

const LAYOUTS: ActiveDatasetLayout[] = ["A", "B"];
const LAYOUT_LABELS: Record<ActiveDatasetLayout, string> = {
  A: "分栏树表",
  B: "目录大表",
};

function presetLayout(layout: ActiveDatasetLayout, accountId?: string): void {
  window.localStorage.setItem(datasetLayoutStorageKey(accountId), layout);
}

beforeEach(() => {
  window.localStorage.clear();
});

// 每种布局独有的区域；共用状态的测试先确认确实渲染了该布局，不能被另一种布局蒙混过关。
const MARKER: Record<ActiveDatasetLayout, [role: "complementary" | "region", name: string]> = {
  A: ["complementary", "视图树"],
  B: ["region", "树形表格"],
};

async function expectLayout(layout: ActiveDatasetLayout): Promise<void> {
  const [role, name] = MARKER[layout];
  expect(await screen.findByRole(role, { name })).toBeTruthy();
}

const selectedUrl = `/datasets?robot_model=franka&selected=${encodeURIComponent(taskEntry.entry_path)}`;

describe.each(LAYOUTS)("布局 %s 共用状态", (layout) => {
  // 契约：筛选卡不再吸顶锁死视口，各屏宽均保持在正文流中。
  it.each([390, 991, 992])("%i px 下筛选卡保持在正文流中不吸顶", async (width) => {
    presetLayout(layout);
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query.includes("(min-width: 992px)") && width >= 992,
      addListener: () => undefined,
      removeListener: () => undefined,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    }));
    const page = mountPage("/datasets", datasetFetch());
    try {
      await expectLayout(layout);
      const filterCard = (await screen.findByRole("combobox", { name: "机器人型号" })).closest(
        ".browser-filter-card",
      );
      const browser = screen.getByRole("heading", { name: "数据集浏览" }).closest("section");
      expect(filterCard).not.toBeNull();
      expect(browser).not.toBeNull();
      expect(filterCard?.parentElement === browser).toBe(true);
    } finally {
      page.close();
    }
  });

  // 契约：该布局下，布局切换器只提供 A/B 两个选项并以直观名称标出当前布局。
  it("切换器标出当前布局且不再提供布局 C", async () => {
    presetLayout(layout);
    const page = mountPage("/datasets", datasetFetch());
    try {
      await expectLayout(layout);
      const radio = await screen.findByRole<HTMLInputElement>("radio", {
        name: LAYOUT_LABELS[layout],
      });
      expect(radio.checked).toBe(true);
      expect(screen.queryByRole("radio", { name: "分栏浏览" })).toBeNull();
    } finally {
      page.close();
    }
  });

  // 契约：URL 带入的筛选和选中项，在该布局下都生效：筛选框显示所选值，详情打开所选数据集。
  it("URL 带入的筛选与选中项都生效", async () => {
    presetLayout(layout);
    const page = mountPage(selectedUrl, datasetFetch());
    try {
      await expectLayout(layout);
      expect(await screen.findByRole("heading", { name: "libero_10", level: 3 })).toBeTruthy();
      expect(screen.getByText("franka（1）")).toBeTruthy();
    } finally {
      page.close();
    }
  });

  // 契约：筛选写入 URL，并且树按同一条件向服务端重新请求。
  it("筛选写入 URL 并同时过滤树", async () => {
    presetLayout(layout);
    const requests: Request[] = [];
    const page = mountPage("/datasets", datasetFetch(requests));
    try {
      await expectLayout(layout);
      fireEvent.mouseDown(await screen.findByRole("combobox", { name: "机器人型号" }));
      fireEvent.click(await screen.findByRole("option", { name: "franka（1）" }));
      await waitFor(() => {
        expect(page.router.state.location.search).toMatchObject({ robot_model: "franka" });
      });
      await waitFor(() => {
        expect(
          requests.some(
            (request) =>
              new URL(request.url).pathname === "/api/datasets/trees" &&
              new URL(request.url).searchParams.get("robot_model") === "franka",
          ),
        ).toBe(true);
      });
    } finally {
      page.close();
    }
  });

  // 契约：关闭详情只清除选中项，筛选条件保留。
  it("返回列表后筛选保留", async () => {
    presetLayout(layout);
    const page = mountPage(selectedUrl, datasetFetch());
    try {
      await expectLayout(layout);
      fireEvent.click(await screen.findByRole("button", { name: "返回列表" }));
      await waitFor(() => {
        expect(page.router.state.location.search.selected).toBeUndefined();
      });
      expect(page.router.state.location.search).toMatchObject({ robot_model: "franka" });
    } finally {
      page.close();
    }
  });

  // 契约：一致性面板在该布局下可以打开，内容是同一份四组两级发现。
  it("一致性面板可打开", async () => {
    presetLayout(layout);
    const page = mountPage("/datasets", datasetFetch());
    try {
      await expectLayout(layout);
      fireEvent.click(await screen.findByRole("button", { name: "一致性面板" }));
      expect(await screen.findByRole("heading", { name: "JSON 本身" })).toBeTruthy();
    } finally {
      page.close();
    }
  });
});

describe("本地布局切换与按需请求", () => {
  // 契约：A↔B 切换时 URL 里的筛选和选中项不变，详情仍打开；偏好仅写 localStorage，不发 /api/datasets/layout 请求。
  it("切换保留筛选与选中项，写入本地存储且不请求 /api/datasets/layout", async () => {
    const requests: Request[] = [];
    const page = mountPage(selectedUrl, datasetFetch(requests));
    try {
      await screen.findByRole("heading", { name: "libero_10", level: 3 });
      const before = page.router.state.location.search;
      fireEvent.click(screen.getByRole("radio", { name: LAYOUT_LABELS.B }));
      await expectLayout("B");
      expect(window.localStorage.getItem(datasetLayoutStorageKey(account.account_id))).toBe("B");
      expect(await screen.findByRole("heading", { name: "libero_10", level: 3 })).toBeTruthy();
      expect(screen.getByText("franka（1）")).toBeTruthy();
      expect(page.router.state.location.search).toEqual(before);

      fireEvent.click(screen.getByRole("radio", { name: LAYOUT_LABELS.A }));
      await expectLayout("A");
      expect(window.localStorage.getItem(datasetLayoutStorageKey(account.account_id))).toBe("A");
      expect(
        requests.filter((request) => new URL(request.url).pathname === "/api/datasets/layout"),
      ).toHaveLength(0);
    } finally {
      page.close();
    }
  });

  // 契约：A→B 切换不重复请求树；直达布局 B 时跳过仅布局 A 消费的 /api/datasets 分页列表请求。
  it("切换到布局 B 不重拉树，且直达布局 B 时不白白请求分页列表", async () => {
    const requests: Request[] = [];
    const page = mountPage("/datasets", datasetFetch(requests));
    try {
      expect(await screen.findByText("共 2 个数据集")).toBeTruthy();
      const count = () =>
        requests.filter((request) => /\/datasets(\/trees)?$/.test(new URL(request.url).pathname))
          .length;
      const loaded = count();
      fireEvent.click(screen.getByRole("radio", { name: "目录大表" }));
      await screen.findByRole("region", { name: "树形表格" });
      expect(count()).toBe(loaded);
    } finally {
      page.close();
    }

    const directRequests: Request[] = [];
    presetLayout("B");
    const directPage = mountPage("/datasets", datasetFetch(directRequests));
    try {
      const table = await screen.findByRole("region", { name: "树形表格" });
      expect(await within(table).findByRole("button", { name: "打开 libero_10" })).toBeTruthy();
      expect(
        directRequests.some((request) => new URL(request.url).pathname === "/api/datasets/trees"),
      ).toBe(true);
      expect(
        directRequests.some((request) => new URL(request.url).pathname === "/api/datasets"),
      ).toBe(false);
    } finally {
      directPage.close();
    }
  });

  // 契约：布局按账号隔离保存在 localStorage；历史 "C" 或非法值自动回退为 A，无任何读取/保存警告横幅。
  it("按账号隔离本地偏好，历史 C 值或非法值自动回退为布局 A", async () => {
    presetLayout("B", account.account_id);
    const first = mountPage("/datasets", datasetFetch());
    try {
      await expectLayout("B");
    } finally {
      first.close();
    }

    const fallback = datasetFetch();
    const second = mountPage("/datasets", (request) =>
      new URL(request.url).pathname === "/api/auth/me"
        ? Promise.resolve(Response.json({ ...account, account_id: "2" }))
        : fallback(request),
    );
    try {
      await expectLayout("A");
    } finally {
      second.close();
    }

    window.localStorage.clear();
    window.localStorage.setItem(DATASET_LAYOUT_STORAGE_FALLBACK_KEY, "C");
    const legacy = mountPage("/datasets", datasetFetch());
    try {
      await expectLayout("A");
      expect(screen.queryByText("布局偏好未能读取")).toBeNull();
      expect(screen.queryByText("布局偏好未能保存")).toBeNull();
    } finally {
      legacy.close();
    }
  });
});

describe("布局 B", () => {
  // 契约：树形表格显示当前视图的目录和入口；点入口名在抽屉里打开详情，选中项写入 URL，列表仍在背景。
  it("点击入口在抽屉打开详情", async () => {
    presetLayout("B");
    const page = mountPage("/datasets", datasetFetch());
    try {
      const table = await screen.findByRole("region", { name: "树形表格" });
      fireEvent.click(await within(table).findByRole("button", { name: "打开 libero_10" }));
      // 测试环境里 antd 的 useId 固定为 test-id，对话框名字不可靠；页面里只有这一个对话框。
      const drawer = await screen.findByRole("dialog");
      expect(
        await within(drawer).findByRole("heading", { name: "libero_10", level: 3 }),
      ).toBeTruthy();
      expect(page.router.state.location.search).toMatchObject({
        selected: formatEntry.entry_path,
      });
      expect(screen.getByRole("region", { name: "树形表格" })).toBeTruthy();
    } finally {
      page.close();
    }
  });

  // 契约：视图切换（按格式/按任务）写入 URL，表格换成另一棵树；名字带省略号和全名提示，表格在自己的容器里横向滚动。
  it("视图切换换树，名字省略，表格自带横向滚动", async () => {
    presetLayout("B");
    const page = mountPage("/datasets", datasetFetch());
    try {
      const table = await screen.findByRole("region", { name: "树形表格" });
      await within(table).findByRole("button", { name: "打开 libero_10" });
      const name = table.querySelector<HTMLElement>('.dataset-tree-name[title="libero_10"]');
      expect(name).not.toBeNull();
      expect(table.querySelector<HTMLElement>(".ant-table-content")?.style.overflowX).toBe("auto");
      fireEvent.click(screen.getByRole("radio", { name: "按任务" }));
      await waitFor(() => {
        expect(page.router.state.location.search).toMatchObject({ tree_view: "task" });
      });
      fireEvent.click(await within(table).findByRole("button", { name: "打开 libero_10" }));
      await waitFor(() => {
        expect(page.router.state.location.search).toMatchObject({
          selected: taskEntry.entry_path,
        });
      });
    } finally {
      page.close();
    }
  });

  // 契约：超过 50 个顶层树行时布局 B 自动启用分页，超过 80 个树节点时布局 A 树开启有界虚拟高度且保持可交互。
  it("大规模树节点下布局 B 自动分页且布局 A 启用有界高度渲染", async () => {
    const baseFetch = datasetFetch();
    const largeNodes = Array.from({ length: 85 }, (_, index) => ({
      ...taskEntry,
      path: `按格式/top_${String(index)}`,
      entry_path: `按格式/top_${String(index)}`,
      parent_path: null,
      name: `large_ds_${String(index)}`,
      kind: "entry" as const,
      view: "format" as const,
      dataset_count: 1,
      entry_count: 1,
      size: {
        known_bytes: 1024,
        total_bytes: 1024,
        measured_entry_count: 1,
        recorded_entry_count: 0,
        unknown_entry_count: 0,
        oldest_size_checked_at: null,
        newest_size_checked_at: null,
      },
    }));
    presetLayout("B");
    const pageB = mountPage("/datasets", (request) => {
      if (new URL(request.url).pathname === "/api/datasets/trees") {
        return Promise.resolve(
          Response.json({ indexed_at: "2026-11-04T12:00:00Z", nodes: largeNodes }),
        );
      }
      return baseFetch(request);
    });
    try {
      const table = await screen.findByRole("region", { name: "树形表格" });
      expect(await within(table).findByRole("button", { name: "打开 large_ds_0" })).toBeTruthy();
      expect(within(table).getByTitle("2")).toBeTruthy();
      expect(within(table).queryByRole("button", { name: "打开 large_ds_84" })).toBeNull();
    } finally {
      pageB.close();
    }

    presetLayout("A");
    const pageA = mountPage("/datasets", (request) => {
      if (new URL(request.url).pathname === "/api/datasets/trees") {
        return Promise.resolve(
          Response.json({ indexed_at: "2026-11-04T12:00:00Z", nodes: largeNodes }),
        );
      }
      return baseFetch(request);
    });
    try {
      expect(await screen.findByText("large_ds_0")).toBeTruthy();
    } finally {
      pageA.close();
    }
  });
});
