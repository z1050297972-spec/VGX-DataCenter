// M1.5-01：真实Router、Query与HTTP边界验证目录导航和原生视频，不替换内部组件。
import { it, expect, vi } from "vitest";
import { fireEvent, screen, within, waitFor } from "@testing-library/react";
import { mountPage } from "../scheduling/pageTestSupport";
import { datasetFetch, detail, taskEntry } from "./testSupport";
import type { DatasetDetail } from "../api/datasets";

const viewerDetail: DatasetDetail = {
  ...detail,
  links: [
    {
      ordinal: 0,
      name: "原始数据",
      source_path: "/temporary/roots/data",
      source_type: "directory",
      derived_entry_path: "数据集/libero_10/原始数据",
      observed_target: "/temporary/roots/data",
      storage_root_name: "dataset1",
      status: "available",
      checked_at: "2026-10-30T08:00:00Z",
      size_bytes: null,
      size_checked_at: null,
    },
  ],
};

// 契约：打开查看器时默认选中第一条链接立即加载根目录，支持多链接切换、面包屑跳回祖先层且复用 15s 目录缓存，视频由浏览器 Range 请求。
it("自动选中首条链接加载根目录，支持多链接切换、面包屑跳转与目录缓存复用", async () => {
  const requests: Request[] = [];
  const fallback = datasetFetch(requests);
  const firstLink = viewerDetail.links[0];
  if (!firstLink) throw new Error("缺少测试链接夹具");
  const multiLinkDetail: DatasetDetail = {
    ...viewerDetail,
    links: [
      firstLink,
      {
        ...firstLink,
        ordinal: 1,
        name: "备用链接",
        derived_entry_path: "数据集/libero_10/备用链接",
      },
    ],
  };
  const page = mountPage(
    `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
    async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/datasets/detail") return Response.json(multiLinkDetail);
      if (url.pathname.endsWith("/files")) {
        requests.push(request);
        const dirPath = url.searchParams.get("path") ?? "";
        const link = url.searchParams.get("link_name") ?? "";
        const entry =
          link === "备用链接"
            ? { name: "backup.txt", kind: "file" as const }
            : dirPath === ""
              ? { name: "videos", kind: "directory" as const }
              : dirPath === "videos"
                ? { name: "chunk_0", kind: "directory" as const }
                : { name: "clip.mp4", kind: "file" as const };
        return Response.json({
          items: [{ ...entry, size_bytes: 10, modified_at: "2026-10-30T08:00:00Z" }],
          offset: 0,
          limit: 100,
          has_more: false,
        });
      }
      return fallback(request);
    },
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "查看原文件" }));
    const area = await screen.findByRole("region", { name: "原文件查看器" });
    // 无需手动下拉选链，自动选中首条“原始数据”并加载根目录。
    fireEvent.click(await within(area).findByRole("button", { name: "打开目录 videos" }));
    fireEvent.click(await within(area).findByRole("button", { name: "打开目录 chunk_0" }));
    fireEvent.click(await within(area).findByRole("button", { name: "预览文件 clip.mp4" }));
    await waitFor(() => {
      expect(within(area).getByLabelText("原文件视频")).toBeTruthy();
    });
    const video = within(area).getByLabelText("原文件视频");
    expect(video.tagName).toBe("VIDEO");
    expect(video.hasAttribute("controls")).toBe(true);
    const src = new URL(video.getAttribute("src") ?? "", "http://localhost");
    expect(src.pathname).toBe("/api/datasets/dataset-14/file");
    expect(src.searchParams.get("path")).toBe("videos/chunk_0/clip.mp4");
    expect(src.searchParams.get("link_name")).toBe("原始数据");

    const fileRequestsBeforeBack = requests.filter((r) =>
      new URL(r.url).pathname.endsWith("/files"),
    ).length;
    expect(fileRequestsBeforeBack).toBe(3);

    // 点击面包屑祖先目录直接跳回 videos 层，且命中 15 秒目录缓存不重复发请求。
    const breadcrumb = within(area).getByRole("navigation", { name: "原文件路径导航" });
    fireEvent.click(within(breadcrumb).getByRole("button", { name: "videos" }));
    expect(await within(area).findByRole("button", { name: "打开目录 chunk_0" })).toBeTruthy();
    expect(within(area).queryByLabelText("原文件视频")).toBeNull();
    expect(requests.filter((r) => new URL(r.url).pathname.endsWith("/files"))).toHaveLength(3);

    // 点击上一级回到根目录，同样命中缓存不重发请求。
    fireEvent.click(within(area).getByRole("button", { name: "原文件上一级" }));
    expect(await within(area).findByRole("button", { name: "打开目录 videos" })).toBeTruthy();
    expect(requests.filter((r) => new URL(r.url).pathname.endsWith("/files"))).toHaveLength(3);

    // 多条链接时仍可通过顶部下拉框切换链接。
    fireEvent.mouseDown(within(area).getByRole("combobox", { name: "选择原文件链接" }));
    fireEvent.click(await screen.findByRole("option", { name: "备用链接" }));
    expect(await within(area).findByRole("button", { name: "预览文件 backup.txt" })).toBeTruthy();
  } finally {
    page.close();
  }
});

// 契约：文本保留换行，JSON按原文交Worker格式化，图片使用同源原字节URL；不发写请求。
it("文本、JSON和图片分别使用只读预览", async () => {
  const requests: Request[] = [];
  const messages: unknown[] = [];
  vi.stubGlobal(
    "Worker",
    class {
      onmessage: ((event: MessageEvent) => void) | null = null;
      terminate() {
        /* 测试边界无后台资源。 */
      }
      postMessage(message: unknown) {
        messages.push(message);
        queueMicrotask(() =>
          this.onmessage?.(
            new MessageEvent("message", {
              data: { text: '{\n  "x": 1\n}', page: 0, totalPages: 1, valid: true },
            }),
          ),
        );
      }
    },
  );
  const fallback = datasetFetch(requests);
  const page = mountPage(
    `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
    async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/datasets/detail") return Response.json(viewerDetail);
      if (url.pathname.endsWith("/files")) {
        requests.push(request);
        return Response.json({
          items: ["note.txt", "info.json", "photo.png"].map((name) => ({
            name,
            kind: "file",
            size_bytes: 10,
            modified_at: "2026-10-30T08:00:00Z",
          })),
          offset: 0,
          limit: 100,
          has_more: false,
        });
      }
      if (url.pathname.endsWith("/file")) {
        requests.push(request);
        return new Response(
          url.searchParams.get("path") === "info.json" ? '{"x":1}' : "首行\n末行",
        );
      }
      return fallback(request);
    },
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "查看原文件" }));
    const area = await screen.findByRole("region", { name: "原文件查看器" });
    fireEvent.click(await within(area).findByRole("button", { name: "预览文件 note.txt" }));
    expect((await within(area).findByText("首行 末行")).textContent).toBe("首行\n末行");
    fireEvent.click(within(area).getByRole("button", { name: "预览文件 info.json" }));
    await within(area).findByRole("region", { name: "原文件 JSON" });
    await waitFor(() => {
      expect(messages).toEqual([{ type: "load", text: '{"x":1}', format: true }]);
    });
    fireEvent.click(within(area).getByRole("button", { name: "预览文件 photo.png" }));
    const image = within(area).getByRole("img", { name: "原文件图片" });
    expect(image.getAttribute("src")).toContain("path=photo.png");
    expect(requests.every((request) => request.method === "GET")).toBe(true);
  } finally {
    page.close();
    vi.unstubAllGlobals();
  }
});

// 契约：原生媒体控件失败后用有界Range探针取得接口诊断，离线不能只显示浏览器的无详情失败。
it("视频读取失败展示服务端五段诊断", async () => {
  const requests: Request[] = [];
  const fallback = datasetFetch(requests);
  const page = mountPage(
    `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
    async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/datasets/detail") return Response.json(viewerDetail);
      if (url.pathname.endsWith("/files"))
        return Response.json({
          items: [
            { name: "clip.mp4", kind: "file", size_bytes: 10, modified_at: "2026-10-30T08:00:00Z" },
          ],
          offset: 0,
          limit: 100,
          has_more: false,
        });
      if (url.pathname.endsWith("/video")) {
        requests.push(request);
        return Response.json(
          {
            type: "about:blank",
            title: "Bad Gateway",
            status: 502,
            category: "external",
            detail: "外部服务或工具失败，请查看诊断。",
            error_id: "00000000000040008000000000000000",
            diagnostics: [
              {
                level: "error",
                category: "external",
                stage: "原文件只读查看",
                source: "平台",
                objects: [],
                rule: "FILE_VIEWER_STORAGE",
                actual: "fixture-storage-timeout",
                expected: "存储在线",
                consequence: "读取停止",
                next_step: "恢复挂载后重试",
                error_chain: [],
              },
            ],
          },
          { status: 502, headers: { "Content-Type": "application/problem+json" } },
        );
      }
      return fallback(request);
    },
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "查看原文件" }));
    const area = await screen.findByRole("region", { name: "原文件查看器" });
    fireEvent.click(await within(area).findByRole("button", { name: "预览文件 clip.mp4" }));
    fireEvent.error(within(area).getByLabelText("原文件视频"));
    fireEvent.error(within(area).getByLabelText("原文件视频"));
    expect(await within(area).findByText(/fixture-storage-timeout/)).toBeTruthy();
    expect(within(area).getByText(/恢复挂载后重试/)).toBeTruthy();
    expect(requests.some((request) => new URL(request.url).pathname.endsWith("/video"))).toBe(true);
  } finally {
    page.close();
  }
});

// 契约：AV1能力探测不支持或原生播放失败时自动切转码，并按60秒分段跳转。
it.each(["unsupported", "error"])("视频%s自动转码并按段跳转", async (reason) => {
  const capability = vi
    .spyOn(HTMLMediaElement.prototype, "canPlayType")
    .mockReturnValue(reason === "unsupported" ? "" : "probably");
  const requests: Request[] = [];
  const fallback = datasetFetch(requests);
  const page = mountPage(
    `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
    async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/datasets/detail") return Response.json(viewerDetail);
      if (url.pathname.endsWith("/files"))
        return Response.json({
          items: [
            { name: "clip.mp4", kind: "file", size_bytes: 10, modified_at: "2026-10-30T08:00:00Z" },
          ],
          offset: 0,
          limit: 100,
          has_more: false,
        });
      if (url.pathname.endsWith("/video-info"))
        return Response.json({ codec: "av1", duration_s: 150 });
      return fallback(request);
    },
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "查看原文件" }));
    const area = await screen.findByRole("region", { name: "原文件查看器" });
    fireEvent.click(await within(area).findByRole("button", { name: "预览文件 clip.mp4" }));
    if (reason === "error") fireEvent.error(within(area).getByLabelText("原文件视频"));
    await waitFor(() => {
      expect(within(area).getByLabelText("原文件视频").getAttribute("src")).toContain("/video?");
    });
    expect(await within(area).findByText(/av1.*150/)).toBeTruthy();
    expect(within(area).getByText(/转码播放/)).toBeTruthy();
    fireEvent.click(within(area).getByRole("button", { name: "视频下一段" }));
    expect(within(area).getByLabelText("原文件视频").getAttribute("src")).toContain("start_s=60");
    fireEvent.click(within(area).getByRole("button", { name: "视频上一段" }));
    expect(within(area).getByLabelText("原文件视频").getAttribute("src")).toContain("start_s=0");
    expect(within(area).getByRole("slider", { name: "视频起点" })).toBeTruthy();
  } finally {
    page.close();
    capability.mockRestore();
  }
});

// 契约：parquet先展示结构与计数，按200行翻页，截断单元格明确标注，宽表自带滚动容器。
it("parquet显示表结构、截断标记并分页", async () => {
  const requests: Request[] = [];
  const fallback = datasetFetch(requests);
  const page = mountPage(
    `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
    async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/datasets/detail") return Response.json(viewerDetail);
      if (url.pathname.endsWith("/files"))
        return Response.json({
          items: [
            {
              name: "data.parquet",
              kind: "file",
              size_bytes: 10,
              modified_at: "2026-10-30T08:00:00Z",
            },
          ],
          offset: 0,
          limit: 100,
          has_more: false,
        });
      if (url.pathname.endsWith("/parquet")) {
        requests.push(request);
        const offset = Number(url.searchParams.get("offset"));
        return Response.json({
          columns: [
            { name: "value", type: "int64" },
            { name: "note", type: "string" },
          ],
          total_rows: 201,
          row_groups: 3,
          offset,
          limit: 200,
          rows: [
            [
              { text: offset ? "201" : "17", truncated: false },
              { text: "nested-value", truncated: true },
            ],
          ],
          has_more: offset === 0,
          schema_only: false,
        });
      }
      return fallback(request);
    },
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "查看原文件" }));
    const area = await screen.findByRole("region", { name: "原文件查看器" });
    fireEvent.click(await within(area).findByRole("button", { name: "预览文件 data.parquet" }));
    const preview = await within(area).findByRole("region", { name: "parquet预览" });
    expect(await within(preview).findByText("int64")).toBeTruthy();
    expect(within(preview).getByText(/总行数：201.*行组：3/)).toBeTruthy();
    expect(within(preview).getByText(/nested-value.*已截断/)).toBeTruthy();
    expect(within(preview).getByRole("region", { name: "parquet数据表格" })).toBeTruthy();
    fireEvent.click(within(preview).getByRole("button", { name: "parquet下一页" }));
    await waitFor(() => {
      expect(
        requests.some((request) => new URL(request.url).searchParams.get("offset") === "200"),
      ).toBe(true);
    });
    expect(
      requests
        .filter((request) => new URL(request.url).pathname.endsWith("/parquet"))
        .every((request) => new URL(request.url).searchParams.get("limit") === "200"),
    ).toBe(true);
  } finally {
    page.close();
  }
});

// 契约：.jsonl 文件按非空行逐行校验并带行号格式化，坏行显示“JSONL 无法解析，以下为原文”并保留原文。
it("JSONL 逐行解析与格式化，损坏行精确提示 JSONL 无法解析并保留原文", async () => {
  const messages: unknown[] = [];
  let postToMain: ((data: unknown) => void) | null = null;
  const workerScope = {
    onmessage: null as ((event: MessageEvent) => void) | null,
    postMessage(data: unknown) {
      postToMain?.(data);
    },
  };
  const originalSelf = globalThis.self;
  vi.stubGlobal("self", workerScope);
  await import("./json.worker");
  vi.stubGlobal("self", originalSelf);
  vi.stubGlobal(
    "Worker",
    class {
      onmessage: ((event: MessageEvent) => void) | null = null;
      terminate() {
        postToMain = null;
      }
      postMessage(message: unknown) {
        messages.push(message);
        postToMain = (data: unknown) => {
          queueMicrotask(() => {
            this.onmessage?.(new MessageEvent("message", { data }));
          });
        };
        workerScope.onmessage?.(new MessageEvent("message", { data: message }));
      }
    },
  );
  const requests: Request[] = [];
  const fallback = datasetFetch(requests);
  const validJsonl = '{"episode_index":0,"id":9007199254740993}\n{"episode_index":1,"id":2}\n';
  const brokenJsonl = '{"episode_index":0}\n{"broken":\n';
  const page = mountPage(
    `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
    async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/datasets/detail") return Response.json(viewerDetail);
      if (url.pathname.endsWith("/files"))
        return Response.json({
          items: ["episodes.jsonl", "broken.jsonl"].map((name) => ({
            name,
            kind: "file",
            size_bytes: 32,
            modified_at: "2026-10-30T08:00:00Z",
          })),
          offset: 0,
          limit: 100,
          has_more: false,
        });
      if (url.pathname.endsWith("/file")) {
        return new Response(
          url.searchParams.get("path") === "episodes.jsonl" ? validJsonl : brokenJsonl,
        );
      }
      return fallback(request);
    },
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "查看原文件" }));
    const area = await screen.findByRole("region", { name: "原文件查看器" });
    fireEvent.click(await within(area).findByRole("button", { name: "预览文件 episodes.jsonl" }));
    const jsonRegion = await within(area).findByRole("region", { name: "原文件 JSON" });
    expect(await within(jsonRegion).findByText(/\/\/ #1/)).toBeTruthy();
    expect(within(jsonRegion).getByText(/9007199254740993/)).toBeTruthy();
    expect(within(jsonRegion).getByText(/\/\/ #2/)).toBeTruthy();
    expect(within(jsonRegion).queryByText(/无法解析/)).toBeNull();
    expect(messages[0]).toEqual({
      type: "load",
      text: validJsonl,
      format: true,
      jsonl: true,
    });

    fireEvent.click(within(area).getByRole("button", { name: "预览文件 broken.jsonl" }));
    const brokenRegion = await within(area).findByRole("region", { name: "原文件 JSON" });
    expect(await within(brokenRegion).findByText("JSONL 无法解析，以下为原文")).toBeTruthy();
    expect(within(brokenRegion).getByText(/\{"broken":/)).toBeTruthy();
  } finally {
    page.close();
    vi.unstubAllGlobals();
  }
});

// 契约：原生 H.264 视频播放健康时跳转直接更新 video.currentTime 走 HTTP 206 Range，不降级服务端转码。
it("原生 H.264 视频跳转直接定位 currentTime，不降级转码流", async () => {
  const requests: Request[] = [];
  const fallback = datasetFetch(requests);
  const page = mountPage(
    `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
    async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/datasets/detail") return Response.json(viewerDetail);
      if (url.pathname.endsWith("/files"))
        return Response.json({
          items: [
            { name: "clip.mp4", kind: "file", size_bytes: 10, modified_at: "2026-10-30T08:00:00Z" },
          ],
          offset: 0,
          limit: 100,
          has_more: false,
        });
      if (url.pathname.endsWith("/video-info"))
        return Response.json({ codec: "h264", duration_s: 150 });
      if (url.pathname.endsWith("/video")) {
        requests.push(request);
      }
      return fallback(request);
    },
  );
  try {
    fireEvent.click(await screen.findByRole("button", { name: "查看原文件" }));
    const area = await screen.findByRole("region", { name: "原文件查看器" });
    fireEvent.click(await within(area).findByRole("button", { name: "预览文件 clip.mp4" }));
    expect(await within(area).findByText(/编码：h264 · 总时长：150 秒/)).toBeTruthy();
    expect(within(area).getByText("原文件播放")).toBeTruthy();
    const video = within(area).getByLabelText<HTMLVideoElement>("原文件视频");
    expect(video.getAttribute("src")).toContain("/api/datasets/dataset-14/file?");

    fireEvent.click(within(area).getByRole("button", { name: "视频下一段" }));
    expect(within(area).getByText("起点：60 秒")).toBeTruthy();
    expect(video.currentTime).toBe(60);
    expect(within(area).getByText("原文件播放")).toBeTruthy();
    expect(video.getAttribute("src")).toContain("/api/datasets/dataset-14/file?");
    expect(requests.some((r) => new URL(r.url).pathname.endsWith("/video"))).toBe(false);
  } finally {
    page.close();
  }
});

// 契约：最小化 LeRobot v3 Episode 同步回放器同屏展示双相机视频、共享时间游标与 1 条可选 state/action 曲线，支持切集与切特征。
it("LeRobot v3 Episode 同步回放器支持双相机同步、曲线特征切换与上一集/下一集", async () => {
  const episodeQueries: URLSearchParams[] = [];
  const fallback = datasetFetch([]);
  const page = mountPage(
    `/datasets?selected=${encodeURIComponent(taskEntry.entry_path)}`,
    async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/datasets/detail") return Response.json(viewerDetail);
      if (url.pathname.endsWith("/files")) {
        return Response.json({ items: [], offset: 0, limit: 100, has_more: false });
      }
      if (url.pathname.endsWith("/video-info")) {
        return Response.json({ codec: "h264", duration_s: 60 });
      }
      if (url.pathname.endsWith("/episode")) {
        episodeQueries.push(url.searchParams);
        const epIdx = Number(url.searchParams.get("episode_index") ?? "0");
        const feature = url.searchParams.get("feature_key") ?? "action";
        return Response.json({
          codebase_version: "v3.0",
          fps: 20,
          total_episodes: 5,
          episode_index: epIdx,
          length: 100,
          duration_s: 5,
          task_text: epIdx === 0 ? "pick cup" : "place cup",
          data_path: "data/chunk-000/file-000.parquet",
          cameras: [
            {
              key: "observation.images.top",
              video_path: "videos/observation.images.top/chunk-000/file-000.mp4",
              from_timestamp: epIdx * 5,
              to_timestamp: (epIdx + 1) * 5,
            },
            {
              key: "observation.images.wrist",
              video_path: "videos/observation.images.wrist/chunk-000/file-000.mp4",
              from_timestamp: epIdx * 5,
              to_timestamp: (epIdx + 1) * 5,
            },
          ],
          features: [
            { key: "action", dim_count: 2, names: ["act_x", "act_waist"] },
            { key: "observation.state", dim_count: 2, names: ["st_x", "st_waist"] },
          ],
          selected_feature: feature,
          selected_dim: Number(url.searchParams.get("dim_index") ?? "0"),
          points: [
            { t_s: 0, frame_index: 0, value: 0.33 },
            { t_s: 2.5, frame_index: 50, value: -1.25 },
            { t_s: 5, frame_index: 99, value: 0.45 },
          ],
          min_value: -1.25,
          max_value: 0.45,
          non_finite_count: 0,
        });
      }
      return fallback(request);
    },
  );
  // jsdom 没有媒体播放实现，切集时仍需向两个播放器发出暂停指令。
  const pause = vi.spyOn(HTMLMediaElement.prototype, "pause").mockImplementation(() => undefined);
  try {
    fireEvent.click(await screen.findByRole("button", { name: "Episode 同步回放" }));
    const inspector = await screen.findByRole("region", { name: "LeRobot v3 Episode 同步回放器" });
    expect(await within(inspector).findByText("LeRobot v3.0")).toBeTruthy();
    expect(within(inspector).getByText("任务指令：pick cup")).toBeTruthy();
    expect(within(inspector).getByLabelText("相机 A视频 observation.images.top")).toBeTruthy();
    expect(within(inspector).getByLabelText("相机 B视频 observation.images.wrist")).toBeTruthy();
    expect(
      within(inspector).getByRole("img", {
        name: "Episode 状态动作同步曲线（点击曲线可跳转时间游标）",
      }),
    ).toBeTruthy();
    expect(within(inspector).getByRole("slider", { name: "Episode 同步时间游标" })).toBeTruthy();

    fireEvent.click(within(inspector).getByRole("button", { name: "下一集" }));
    expect(await within(inspector).findByText("任务指令：place cup")).toBeTruthy();
    expect(episodeQueries.some((params) => params.get("episode_index") === "1")).toBe(true);
    expect(pause).toHaveBeenCalled();
  } finally {
    page.close();
    pause.mockRestore();
  }
});
