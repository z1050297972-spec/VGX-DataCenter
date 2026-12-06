// 功能 1（存储根一键扫描与批量动态同步）前端页面契约测试：通过真实 Router、Query 与 HTTP 边界验证。
import { beforeEach, describe, expect, it } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { account } from "../accounts/testSupport";
import type { Job } from "../api/jobs";
import type { ScanIgnoreEntry, StorageRoots } from "../api/storage";
import {
  DATA_ORIGINS,
  type StorageSyncPreviewReport,
  type StorageSyncScanResult,
} from "../api/storageSync";
import { completedJob, job } from "../jobs/testSupport";
import { mountPage } from "../scheduling/pageTestSupport";
import { SUSPECTED_REMOVAL_SAFETY_STATEMENT } from "./_storageSyncPanels";
import { datasetFetch } from "./testSupport";

const STORAGE_ROOTS_FIXTURE: StorageRoots = {
  items: [
    {
      name: "dataset1",
      path: "/mnt/dataset1",
      writable: false,
      online: true,
      reason: null,
      checked_at: "2026-12-05T10:00:00Z",
      usage_kind: "dataset",
      mount_kind: "ext4",
      mount_point: "/mnt/dataset1",
      default_member_permission: "read",
      effective_permission: "read",
      scan_ignore_count: 1,
      has_pending_path_migration: false,
      pending_migration_old_path: null,
      pending_migration_new_path: null,
    },
    {
      name: "nas_mixed",
      path: "/mnt/nas_mixed",
      writable: true,
      online: true,
      reason: null,
      checked_at: "2026-12-05T10:00:00Z",
      usage_kind: "mixed",
      mount_kind: "nfs",
      mount_point: "/mnt/nas_mixed",
      default_member_permission: "read",
      effective_permission: "read_write",
      scan_ignore_count: 0,
      has_pending_path_migration: true,
      pending_migration_old_path: "/mnt/nas_old",
      pending_migration_new_path: "/mnt/nas_mixed",
    },
    {
      name: "dataset2_offline",
      path: "/mnt/dataset2",
      writable: false,
      online: false,
      reason: "not_mounted",
      checked_at: "2026-12-05T10:00:00Z",
      usage_kind: "dataset",
      mount_kind: "ext4",
      mount_point: "/mnt/dataset2",
      default_member_permission: "read",
      effective_permission: "read",
      scan_ignore_count: 0,
      has_pending_path_migration: false,
      pending_migration_old_path: null,
      pending_migration_new_path: null,
    },
  ],
};

const SCAN_JOB_ID = "8801";
const APPLY_JOB_ID = "8802";

const RUNNING_SCAN_JOB: Job = {
  ...job,
  job_id: SCAN_JOB_ID,
  type_name: "storage_sync_scan",
  display_name: "扫描存储根同步",
  state: "running",
  progress: {
    stage_index: 1,
    stage_count: 2,
    stage_name: "只读遍历存储根",
    done: 1,
    total: 2,
    unit: "个存储根",
    total_items: 1,
    failed_items: 0,
    warning_count: 0,
  },
  summary: null,
};

const COMPLETED_SCAN_JOB: Job = {
  ...completedJob,
  job_id: SCAN_JOB_ID,
  type_name: "storage_sync_scan",
  display_name: "扫描存储根同步",
};

const RUNNING_APPLY_JOB: Job = {
  ...job,
  job_id: APPLY_JOB_ID,
  type_name: "storage_sync_apply",
  display_name: "应用存储根同步",
  state: "running",
  progress: {
    stage_index: 1,
    stage_count: 1,
    stage_name: "持锁写入导航层",
    done: 2,
    total: 5,
    unit: "项",
    total_items: 2,
    failed_items: 0,
    warning_count: 0,
  },
  summary: null,
};

const COMPLETED_APPLY_JOB: Job = {
  ...completedJob,
  job_id: APPLY_JOB_ID,
  type_name: "storage_sync_apply",
  display_name: "应用存储根同步",
};

function makeFullReport(): StorageSyncPreviewReport {
  return {
    format_version: 1,
    scan_job_id: Number(SCAN_JOB_ID),
    nav_root: "/mnt/datasets",
    created_at: "2026-12-05T10:05:00Z",
    scanned_roots: [
      {
        name: "dataset1",
        path: "/mnt/dataset1",
        usage_kind: "dataset",
        online: true,
        skipped: false,
        skip_reason: null,
        offline_reason: null,
      },
      {
        name: "nas_mixed",
        path: "/mnt/nas_mixed",
        usage_kind: "mixed",
        online: true,
        skipped: false,
        skip_reason: null,
        offline_reason: null,
      },
      {
        name: "dataset2_offline",
        path: "/mnt/dataset2",
        usage_kind: "dataset",
        online: false,
        skipped: false,
        skip_reason: null,
        offline_reason: "not_mounted",
      },
    ],
    offline_roots: ["dataset2_offline"],
    new_datasets: [
      {
        item_id: "new-single",
        storage_root_name: "dataset1",
        storage_root_path: "/mnt/dataset1",
        rel_path: "lerobot_pick_cup",
        abs_path: "/mnt/dataset1/lerobot_pick_cup",
        suggested_name: "lerobot_pick_cup",
        default_data_origin: "未知",
        detected_format: {
          format_kind: "lerobot",
          codebase_version: "v2.1",
          normalized_version: "2.1",
          robot_type: "franka",
          fps: 30,
          total_episodes: 120,
          total_frames: 48000,
          is_complete: true,
          missing_items: [],
          has_lerobot_06_features: false,
          nav_format_key: "lerobot",
          nav_format_version: "2.1",
        },
        is_container: false,
        default_container_mode: "merged",
        sub_entries: [],
        default_selected: true,
        reason: "发现完整 LeRobot v2.1 数据集",
      },
      {
        item_id: "new-container",
        storage_root_name: "nas_mixed",
        storage_root_path: "/mnt/nas_mixed",
        rel_path: "multi_subset_pack",
        abs_path: "/mnt/nas_mixed/multi_subset_pack",
        suggested_name: "multi_subset_pack",
        default_data_origin: "未知",
        detected_format: {
          format_kind: "lerobot",
          codebase_version: "v3.0",
          normalized_version: "3.0",
          robot_type: "agibot",
          fps: 30,
          total_episodes: 60,
          total_frames: 18000,
          is_complete: true,
          missing_items: [],
          has_lerobot_06_features: true,
          nav_format_key: "lerobot",
          nav_format_version: "3.0",
        },
        is_container: true,
        default_container_mode: "merged",
        sub_entries: [
          {
            sub_id: "sub-a",
            name: "sub_task_a",
            rel_path: "multi_subset_pack/sub_task_a",
            abs_path: "/mnt/nas_mixed/multi_subset_pack/sub_task_a",
            detected_format: {
              format_kind: "lerobot",
              codebase_version: "v3.0",
              normalized_version: "3.0",
              robot_type: "agibot",
              fps: 30,
              total_episodes: 30,
              total_frames: 9000,
              is_complete: true,
              missing_items: [],
              has_lerobot_06_features: true,
              nav_format_key: "lerobot",
              nav_format_version: "3.0",
            },
          },
          {
            sub_id: "sub-b",
            name: "sub_task_b",
            rel_path: "multi_subset_pack/sub_task_b",
            abs_path: "/mnt/nas_mixed/multi_subset_pack/sub_task_b",
            detected_format: {
              format_kind: "lerobot",
              codebase_version: "v3.0",
              normalized_version: "3.0",
              robot_type: "agibot",
              fps: 30,
              total_episodes: 30,
              total_frames: 9000,
              is_complete: true,
              missing_items: [],
              has_lerobot_06_features: true,
              nav_format_key: "lerobot",
              nav_format_version: "3.0",
            },
          },
        ],
        default_selected: true,
        reason: "包含 2 个同构子集",
      },
    ],
    renames_or_replacements: [
      {
        item_id: "rename-1",
        dataset_id: "dataset-14",
        existing_dataset_name: "libero_10",
        canonical_entry_path: "按任务/libero_10",
        storage_root_name: "dataset1",
        old_paths: ["/mnt/dataset1/libero_10_old"],
        new_rel_path: "libero_10_v2",
        new_abs_path: "/mnt/dataset1/libero_10_v2",
        new_dir_name: "libero_10_v2",
        detected_format: {
          format_kind: "lerobot",
          codebase_version: "v2.1",
          normalized_version: "2.1",
          robot_type: "franka",
          fps: 20,
          total_episodes: 10,
          total_frames: 2000,
          is_complete: true,
          missing_items: [],
          has_lerobot_06_features: false,
          nav_format_key: "lerobot",
          nav_format_version: "2.1",
        },
        sub_entries: [],
        similarity_score: 0.92,
        match_reason: "同根同格式且名称前缀高度匹配",
        default_rename_mode: "rename",
        default_selected: true,
        expected_link_targets: ["/mnt/dataset1/libero_10_old"],
      },
    ],
    existing_updates: [
      {
        item_id: "update-1",
        dataset_id: "dataset-20",
        dataset_name: "other",
        canonical_entry_path: "按任务/other",
        storage_root_name: "dataset1",
        update_kinds: ["new_subsets", "meta_changed", "partial_missing"],
        added_subsets: [
          {
            sub_id: "added-1",
            name: "batch_03",
            rel_path: "other/batch_03",
            abs_path: "/mnt/dataset1/other/batch_03",
            detected_format: {
              format_kind: "lerobot",
              codebase_version: "v2.1",
              normalized_version: "2.1",
              robot_type: "g2a",
              fps: 30,
              total_episodes: 15,
              total_frames: 4500,
              is_complete: true,
              missing_items: [],
              has_lerobot_06_features: false,
              nav_format_key: "lerobot",
              nav_format_version: "2.1",
            },
          },
        ],
        missing_links: ["/mnt/dataset1/other/batch_00_missing"],
        surviving_links: ["/mnt/dataset1/other/batch_01"],
        meta_changes: ["total_episodes: 20 -> 35"],
        detected_format: null,
        default_selected: true,
        summary: "发现 1 个新增子集、1 条元信息更新与 1 条失效链接",
        expected_link_targets: ["/mnt/dataset1/other/batch_01"],
      },
    ],
    path_migrations: [
      {
        item_id: "mig-1",
        migration_id: 9,
        dataset_id: "dataset-31",
        dataset_name: "migrated_ds",
        canonical_entry_path: "按任务/migrated_ds",
        storage_root_name: "nas_mixed",
        old_root_path: "/mnt/nas_old",
        new_root_path: "/mnt/nas_mixed",
        old_paths: ["/mnt/nas_old/migrated_ds"],
        new_paths: ["/mnt/nas_mixed/migrated_ds"],
        default_selected: true,
        summary: "存储根 nas_mixed 路径迁移单 #9 自动折叠",
        expected_link_targets: ["/mnt/nas_old/migrated_ds"],
      },
    ],
    suspected_removals: [
      {
        item_id: "remove-1",
        dataset_id: "dataset-99",
        dataset_name: "legacy_removed_ds",
        canonical_entry_path: "按任务/legacy_removed_ds",
        format_entry_paths: ["按格式/lerobot/2.1/legacy_removed_ds"],
        storage_root_names: ["dataset1"],
        missing_paths: ["/mnt/dataset1/legacy_removed_ds"],
        removed_target_dir: "已移除/dataset-99_legacy_removed_ds/",
        default_selected: false,
        reason: "在线存储根 dataset1 上关联路径已不存在",
        expected_link_targets: ["/mnt/dataset1/legacy_removed_ds"],
      },
    ],
    diagnostics: [
      {
        category: "in_progress",
        storage_root_name: "nas_mixed",
        rel_path: "recording_now",
        abs_path: "/mnt/nas_mixed/recording_now",
        layer: "format_inspect",
        reason: "目录近 5 分钟内持续写入（在途保护跳过）",
        detail: null,
        missing_items: [],
      },
      {
        category: "permission_denied",
        storage_root_name: "dataset1",
        rel_path: "restricted_dir",
        abs_path: "/mnt/dataset1/restricted_dir",
        layer: "storage_probe",
        reason: "读取目录权限不足（EACCES）",
        detail: null,
        missing_items: [],
      },
      {
        category: "incomplete",
        storage_root_name: "dataset1",
        rel_path: "broken_lerobot",
        abs_path: "/mnt/dataset1/broken_lerobot",
        layer: "format_inspect",
        reason: "LeRobot 目录结构不完整",
        detail: null,
        missing_items: ["meta/info.json"],
      },
      {
        category: "offline_root",
        storage_root_name: "dataset2_offline",
        rel_path: null,
        abs_path: "/mnt/dataset2",
        layer: "storage_probe",
        reason: "存储根当前离线（not_mounted），已安全跳过",
        detail: null,
        missing_items: [],
      },
      {
        category: "weight_dir",
        storage_root_name: "nas_mixed",
        rel_path: "checkpoints/pi0",
        abs_path: "/mnt/nas_mixed/checkpoints/pi0",
        layer: "root_usage_policy",
        reason: "命中混合存储根模型权重目录保护规则（checkpoints）",
        detail: null,
        missing_items: [],
      },
      {
        category: "reserved_dir",
        storage_root_name: "dataset1",
        rel_path: "lost+found",
        abs_path: "/mnt/dataset1/lost+found",
        layer: "system_builtin",
        reason: "命中系统内置保留目录规则",
        detail: null,
        missing_items: [],
      },
      {
        category: "ignored_hit",
        storage_root_name: "dataset1",
        rel_path: "tmp_backup/old_run",
        abs_path: "/mnt/dataset1/tmp_backup/old_run",
        layer: "admin_ignore_rule",
        reason: "命中管理员动态忽略规则（tmp_backup）",
        detail: null,
        missing_items: [],
      },
    ],
    summary: {
      scanned_root_count: 3,
      online_root_count: 2,
      offline_root_count: 1,
      skipped_root_count: 0,
      new_dataset_count: 2,
      rename_count: 1,
      existing_update_count: 1,
      suspected_removal_count: 1,
      path_migration_count: 1,
      diagnostic_count: 7,
      in_progress_count: 1,
      incomplete_count: 1,
      permission_denied_count: 1,
      ignored_hit_count: 1,
    },
  };
}

function handleScanIgnoresRequest(
  pathname: string,
  method: string,
  body: unknown,
  ignoresByRoot: Record<string, ScanIgnoreEntry[]>,
  allocateIgnoreId: () => number,
): Response | null {
  const ignoreListMatch = /^\/api\/storage-roots\/([^/]+)\/scan-ignores$/.exec(pathname);
  if (ignoreListMatch) {
    const rootName = decodeURIComponent(ignoreListMatch[1] ?? "");
    const list = ignoresByRoot[rootName] ?? [];
    if (method === "GET") return Response.json({ storage_root_name: rootName, items: list });
    if (method === "POST") {
      const relPath =
        typeof body === "object" &&
        body !== null &&
        "rel_path" in body &&
        typeof body.rel_path === "string"
          ? body.rel_path
          : "";
      const entry: ScanIgnoreEntry = {
        ignore_id: allocateIgnoreId(),
        storage_root_name: rootName,
        rel_path: relPath,
        created_at: "2026-12-05T10:10:00Z",
        created_by_account_id: account.account_id,
      };
      ignoresByRoot[rootName] = [...list, entry];
      return Response.json(entry, { status: 201 });
    }
  }
  const ignoreDeleteMatch = /^\/api\/storage-roots\/([^/]+)\/scan-ignores\/(\d+)$/.exec(pathname);
  if (ignoreDeleteMatch && method === "DELETE") {
    const rootName = decodeURIComponent(ignoreDeleteMatch[1] ?? "");
    const ignoreId = Number(ignoreDeleteMatch[2]);
    ignoresByRoot[rootName] = (ignoresByRoot[rootName] ?? []).filter(
      (item) => item.ignore_id !== ignoreId,
    );
    return new Response(null, { status: 204 });
  }
  return null;
}

/** 构造管理员环境下的存储同步测试 HTTP 替身，记录每次请求方法、路径与 JSON 载荷。 */
function createAdminSyncHarness(options?: {
  initialLatest?: StorageSyncScanResult;
  scanPollsBeforeComplete?: number;
  applyPollsBeforeComplete?: number;
  ignoresByRoot?: Record<string, ScanIgnoreEntry[]>;
}) {
  const requests: { method: string; pathname: string; body: unknown }[] = [];
  const baseFetch = datasetFetch();
  const report = makeFullReport();
  let scanPollCount = 0;
  let applyPollCount = 0;
  let nextIgnoreId = 200;
  const ignoresByRoot: Record<string, ScanIgnoreEntry[]> = {
    dataset1: [
      {
        ignore_id: 101,
        storage_root_name: "dataset1",
        rel_path: "tmp_backup",
        created_at: "2026-12-01T08:00:00Z",
        created_by_account_id: account.account_id,
      },
    ],
    nas_mixed: [],
    ...options?.ignoresByRoot,
  };
  const scanPollsNeeded = options?.scanPollsBeforeComplete ?? 0;
  const applyPollsNeeded = options?.applyPollsBeforeComplete ?? 0;
  const initialLatest: StorageSyncScanResult = options?.initialLatest ?? {
    job: COMPLETED_SCAN_JOB,
    report,
    report_available: true,
    report_error: null,
  };

  function handleSyncEndpoints(pathname: string, method: string): Response | null {
    if (pathname === "/api/storage-sync/scans/latest" && method === "GET") {
      return Response.json(initialLatest);
    }
    if (pathname === "/api/storage-sync/scan" && method === "POST") {
      scanPollCount = 0;
      return Response.json(scanPollsNeeded > 0 ? RUNNING_SCAN_JOB : COMPLETED_SCAN_JOB, {
        status: 201,
      });
    }
    if (pathname === `/api/storage-sync/scans/${SCAN_JOB_ID}` && method === "GET") {
      scanPollCount += 1;
      const done = scanPollCount > scanPollsNeeded;
      return Response.json({
        job: done ? COMPLETED_SCAN_JOB : RUNNING_SCAN_JOB,
        report: done ? report : null,
        report_available: done,
        report_error: null,
      } satisfies StorageSyncScanResult);
    }
    if (pathname === "/api/storage-sync/apply" && method === "POST") {
      applyPollCount = 0;
      return Response.json(applyPollsNeeded > 0 ? RUNNING_APPLY_JOB : COMPLETED_APPLY_JOB, {
        status: 201,
      });
    }
    if (pathname === `/api/jobs/${APPLY_JOB_ID}` && method === "GET") {
      applyPollCount += 1;
      return Response.json(
        applyPollCount <= applyPollsNeeded ? RUNNING_APPLY_JOB : COMPLETED_APPLY_JOB,
      );
    }
    return null;
  }

  const fetchImpl = async (request: Request): Promise<Response> => {
    const url = new URL(request.url);
    const body: unknown =
      request.method === "GET" || request.method === "DELETE"
        ? null
        : await request
            .clone()
            .json()
            .catch(() => null);
    requests.push({ method: request.method, pathname: url.pathname, body });

    if (url.pathname === "/api/auth/me") return Response.json(account);
    if (url.pathname === "/api/storage-roots") return Response.json(STORAGE_ROOTS_FIXTURE);

    const syncResponse = handleSyncEndpoints(url.pathname, request.method);
    if (syncResponse) return syncResponse;

    const ignoreResponse = handleScanIgnoresRequest(
      url.pathname,
      request.method,
      body,
      ignoresByRoot,
      () => ++nextIgnoreId,
    );
    if (ignoreResponse) return ignoreResponse;

    return baseFetch(request);
  };

  return { fetchImpl, requests };
}

describe("存储根一键扫描与批量动态同步前端（功能 1）", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  // 契约：权限隔离——普通成员在 /datasets 顶栏与一致性面板中均完全看不到同步入口，且不请求同步接口。
  it("普通成员在数据集浏览顶栏与一致性面板均隐藏「一键扫描存储根」入口", async () => {
    const requests: Request[] = [];
    const page = mountPage("/datasets?panel=true", datasetFetch(requests));
    try {
      expect(await screen.findByRole("region", { name: "一致性面板" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "一键扫描存储根" })).toBeNull();
      expect(
        requests.some((request) => new URL(request.url).pathname.startsWith("/api/storage-sync")),
      ).toBe(false);
    } finally {
      page.close();
    }
  });

  // 契约：管理员在 /datasets 顶栏和一致性面板均可打开抽屉，支持筛选存储根发起扫描、自动轮询并在终态渲染报告。
  it("管理员可在顶栏与一致性面板打开抽屉，按根发起扫描、自动轮询并展示作业链接", async () => {
    const harness = createAdminSyncHarness({
      initialLatest: { job: null, report: null, report_available: false, report_error: null },
      scanPollsBeforeComplete: 1,
    });
    const page = mountPage("/datasets?panel=true", harness.fetchImpl);
    try {
      const consistency = await screen.findByRole("region", { name: "一致性面板" });
      const consistencyEntry = within(consistency).getByRole("button", { name: "一键扫描存储根" });
      expect(screen.getAllByRole("button", { name: "一键扫描存储根" })).toHaveLength(2);

      fireEvent.click(consistencyEntry);
      const drawer = await screen.findByRole("dialog", { name: "存储根一键扫描与动态同步" });
      expect(await within(drawer).findByText("尚未执行过存储根同步扫描")).toBeTruthy();

      // 筛选指定存储根并启动扫描
      const rootFilter = within(drawer).getByRole("combobox", { name: "筛选扫描存储根" });
      fireEvent.mouseDown(rootFilter);
      fireEvent.click(await screen.findByRole("option", { name: /dataset1/ }));

      fireEvent.click(within(drawer).getByRole("button", { name: "开始扫描存储根" }));

      await waitFor(() => {
        expect(
          harness.requests.some(
            (req) => req.method === "POST" && req.pathname === "/api/storage-sync/scan",
          ),
        ).toBe(true);
      });
      const scanPost = harness.requests.find(
        (req) => req.method === "POST" && req.pathname === "/api/storage-sync/scan",
      );
      expect(scanPost?.body).toEqual({ root_names: ["dataset1"] });

      // 扫描进行中展示实时状态、内联进度横幅与取消按钮及作业详情链接
      const scanJobLink = await within(drawer).findByRole("link", {
        name: `查看扫描作业 #${SCAN_JOB_ID}`,
      });
      expect(scanJobLink.getAttribute("href")).toBe(`/jobs/${SCAN_JOB_ID}`);
      expect(within(drawer).getByText(`存储根扫描作业 #${SCAN_JOB_ID}`)).toBeTruthy();
      expect(within(drawer).getByRole("button", { name: "取消任务" })).toBeTruthy();

      // 等待自动轮询进入终态并渲染冻结报告
      expect(
        await within(drawer).findByText("本次勾选影响摘要", {}, { timeout: 5000 }),
      ).toBeTruthy();
      expect(within(drawer).getByText("lerobot_pick_cup")).toBeTruthy();
    } finally {
      page.close();
    }
  });

  // 契约：6 组差异面板完整渲染、离线根醒目跳过警告、疑似整库移除安全声明且默认绝不勾选、0 勾选项禁用提交。
  it("完整渲染 6 组差异与离线提示，疑似移除默认不勾选且清空勾选后禁用提交", async () => {
    const harness = createAdminSyncHarness();
    const page = mountPage("/datasets", harness.fetchImpl);
    try {
      fireEvent.click(await screen.findByRole("button", { name: "一键扫描存储根" }));
      const drawer = await screen.findByRole("dialog", { name: "存储根一键扫描与动态同步" });

      // 离线根跳过与防误删警告
      expect(await within(drawer).findByText(/dataset2_offline/)).toBeTruthy();
      expect(within(drawer).getByText(/绝不会产生误删或误移入「已移除」/)).toBeTruthy();

      // 组 1-5 默认展开渲染核心内容
      expect(within(drawer).getByText("lerobot v2.1")).toBeTruthy();
      expect(within(drawer).getByText(/120 集 · 48000 帧/)).toBeTruthy();
      expect(within(drawer).getByText(/多子集容器 · 2 个子集/)).toBeTruthy();
      expect(within(drawer).getByText("dataset-14")).toBeTruthy();
      expect(within(drawer).getByText(/人工标注原样保留/)).toBeTruthy();
      expect(within(drawer).getByText("新增子集")).toBeTruthy();
      expect(within(drawer).getByText("元信息变更")).toBeTruthy();
      expect(within(drawer).getByText("部分链接丢失")).toBeTruthy();
      expect(within(drawer).getByText("迁移单 #9")).toBeTruthy();
      expect(within(drawer).getByText("/mnt/nas_old/migrated_ds")).toBeTruthy();
      expect(within(drawer).getByText("/mnt/nas_mixed/migrated_ds")).toBeTruthy();

      // 组 5 疑似整库移除：安全声明原文 + 默认绝对不勾选
      expect(within(drawer).getByText(SUSPECTED_REMOVAL_SAFETY_STATEMENT)).toBeTruthy();
      const removalCheckbox = within(drawer).getByRole<HTMLInputElement>("checkbox", {
        name: "确认移入已移除 dataset-99",
      });
      expect(removalCheckbox.checked).toBe(false);

      // 组 6 诊断与跳过项：展开后按 7 类标签展示
      fireEvent.click(within(drawer).getByText(/6\. 诊断与跳过项/));
      expect(await within(drawer).findByText("在途写入")).toBeTruthy();
      expect(within(drawer).getByText("无权限")).toBeTruthy();
      expect(within(drawer).getByText("不完整")).toBeTruthy();
      expect(within(drawer).getByText("离线根")).toBeTruthy();
      expect(within(drawer).getByText("模型权重目录")).toBeTruthy();
      expect(within(drawer).getByText("系统保留目录")).toBeTruthy();
      expect(within(drawer).getByText("已忽略命中")).toBeTruthy();

      // 取消全部 5 个默认勾选项后，底部提交按钮必须禁用
      for (const name of [
        "选择新增 lerobot_pick_cup",
        "选择新增 multi_subset_pack",
        "选择改名替换 dataset-14",
        "选择既有变更 dataset-20",
        "选择路径迁移 dataset-31",
      ]) {
        fireEvent.click(within(drawer).getByRole("checkbox", { name }));
      }
      const applyButton = within(drawer).getByRole<HTMLButtonElement>("button", {
        name: "应用所选变更",
      });
      expect(applyButton.disabled).toBe(true);
    } finally {
      page.close();
    }
  });

  // 契约：未手动勾选疑似整库移除时直接提交，请求体 batch_data_origin 为默认“未知”且绝不含 suspected_removal 项。
  it("默认提交保留 batch_data_origin 为未知且绝不包含未勾选的疑似移除项", async () => {
    const harness = createAdminSyncHarness();
    const page = mountPage("/datasets", harness.fetchImpl);
    try {
      fireEvent.click(await screen.findByRole("button", { name: "一键扫描存储根" }));
      const drawer = await screen.findByRole("dialog", { name: "存储根一键扫描与动态同步" });
      await within(drawer).findByText("本次勾选影响摘要");

      fireEvent.click(within(drawer).getByRole("button", { name: "应用所选变更" }));
      await waitFor(() => {
        expect(
          harness.requests.some(
            (req) => req.method === "POST" && req.pathname === "/api/storage-sync/apply",
          ),
        ).toBe(true);
      });
      const applyPost = harness.requests.find(
        (req) => req.method === "POST" && req.pathname === "/api/storage-sync/apply",
      );
      expect(applyPost?.body).toEqual({
        scan_job_id: SCAN_JOB_ID,
        batch_data_origin: "未知",
        items: [
          { item_id: "new-single", kind: "new_dataset" },
          { item_id: "new-container", kind: "new_dataset", container_mode: "merged" },
          { item_id: "rename-1", kind: "rename_or_replacement", rename_mode: "rename" },
          { item_id: "update-1", kind: "existing_update" },
          { item_id: "mig-1", kind: "path_migration" },
        ],
      });
    } finally {
      page.close();
    }
  });

  // 契约：批量/单条 data_origin 默认“未知”及覆盖、容器拆合、改名模式切换、手动勾选疑似移除后精准提交并自动刷新缓存。
  it("批量与单条来源覆盖、容器拆合、改名模式与手动勾选移除精准提交，终态自动刷新数据集缓存", async () => {
    const harness = createAdminSyncHarness({ applyPollsBeforeComplete: 1 });
    const page = mountPage("/datasets", harness.fetchImpl);
    try {
      expect(await screen.findByText("共 2 个数据集")).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "一键扫描存储根" }));
      const drawer = await screen.findByRole("dialog", { name: "存储根一键扫描与动态同步" });

      // 验证批量来源默认“未知”且下拉严格仅含 6 个 DATA_ORIGINS
      const batchOriginSelect = await within(drawer).findByRole("combobox", {
        name: "批量数据来源",
      });
      fireEvent.mouseDown(batchOriginSelect);
      const renderedOrigins = await Promise.all(
        DATA_ORIGINS.map((origin) => screen.findByRole("option", { name: origin })),
      );
      expect(renderedOrigins).toHaveLength(6);
      fireEvent.click(screen.getByRole("option", { name: "真机采集" }));

      // 逐条覆盖单条新增项的数据来源为“开源下载”，并修改名称
      const singleOriginSelect = within(drawer).getByRole("combobox", {
        name: "数据来源 lerobot_pick_cup",
      });
      fireEvent.mouseDown(singleOriginSelect);
      const openSourceOptions = await screen.findAllByRole("option", { name: "开源下载" });
      fireEvent.click(openSourceOptions.at(-1) as HTMLElement);

      const singleNameInput = within(drawer).getByRole("textbox", {
        name: "数据集名称 lerobot_pick_cup",
      });
      fireEvent.change(singleNameInput, { target: { value: "pick_cup_clean" } });

      // 切换多子集容器模式为“拆分为独立库”
      const containerSelect = within(drawer).getByRole("combobox", {
        name: "容器模式 multi_subset_pack",
      });
      fireEvent.mouseDown(containerSelect);
      fireEvent.click(await screen.findByRole("option", { name: "拆分为独立库" }));

      // 切换同根改名模式为“拆为独立新建+移除”
      const renameSelect = within(drawer).getByRole("combobox", {
        name: "改名模式 dataset-14",
      });
      fireEvent.mouseDown(renameSelect);
      fireEvent.click(await screen.findByRole("option", { name: "拆为独立新建+移除" }));

      // 手动勾选疑似整库移除项
      const removalCheckbox = within(drawer).getByRole("checkbox", {
        name: "确认移入已移除 dataset-99",
      });
      fireEvent.click(removalCheckbox);

      // 记录提交前的浏览查询次数，验证终态刷新
      const listBefore = harness.requests.filter((r) => r.pathname === "/api/datasets").length;
      const treesBefore = harness.requests.filter(
        (r) => r.pathname === "/api/datasets/trees",
      ).length;
      const filtersBefore = harness.requests.filter(
        (r) => r.pathname === "/api/datasets/filters",
      ).length;
      const panelBefore = harness.requests.filter(
        (r) => r.pathname === "/api/datasets/panel",
      ).length;

      fireEvent.click(within(drawer).getByRole("button", { name: "应用所选变更" }));

      // 精准断言 POST /api/storage-sync/apply 请求载荷
      await waitFor(() => {
        expect(
          harness.requests.some(
            (req) => req.method === "POST" && req.pathname === "/api/storage-sync/apply",
          ),
        ).toBe(true);
      });
      const applyPost = harness.requests.find(
        (req) => req.method === "POST" && req.pathname === "/api/storage-sync/apply",
      );
      expect(applyPost?.body).toEqual({
        scan_job_id: SCAN_JOB_ID,
        batch_data_origin: "真机采集",
        items: [
          {
            item_id: "new-single",
            kind: "new_dataset",
            dataset_name: "pick_cup_clean",
            data_origin: "开源下载",
          },
          {
            item_id: "new-container",
            kind: "new_dataset",
            container_mode: "split",
          },
          {
            item_id: "rename-1",
            kind: "rename_or_replacement",
            rename_mode: "split_new_and_remove",
          },
          {
            item_id: "update-1",
            kind: "existing_update",
          },
          {
            item_id: "mig-1",
            kind: "path_migration",
          },
          {
            item_id: "remove-1",
            kind: "suspected_removal",
          },
        ],
      });

      // 提交后展示内联进度横幅、取消按钮与 /jobs/$jobId 链接
      const applyJobLink = await within(drawer).findByRole("link", {
        name: "查看作业详情",
      });
      expect(applyJobLink.getAttribute("href")).toBe(`/jobs/${APPLY_JOB_ID}`);
      expect(within(drawer).getByText(`存储同步应用作业 #${APPLY_JOB_ID}`)).toBeTruthy();
      expect(within(drawer).getByRole("button", { name: "取消任务" })).toBeTruthy();

      // 等待应用作业终态并验证成功提示 + 4 类数据集缓存均自动刷新
      expect(
        await within(drawer).findByText(
          `存储同步应用完成（#${APPLY_JOB_ID}），数据集浏览与一致性面板已自动刷新`,
          {},
          { timeout: 5000 },
        ),
      ).toBeTruthy();
      await waitFor(() => {
        expect(
          harness.requests.filter((r) => r.pathname === "/api/datasets").length,
        ).toBeGreaterThan(listBefore);
        expect(
          harness.requests.filter((r) => r.pathname === "/api/datasets/trees").length,
        ).toBeGreaterThan(treesBefore);
        expect(
          harness.requests.filter((r) => r.pathname === "/api/datasets/filters").length,
        ).toBeGreaterThan(filtersBefore);
        expect(
          harness.requests.filter((r) => r.pathname === "/api/datasets/panel").length,
        ).toBeGreaterThan(panelBefore);
      });
    } finally {
      page.close();
    }
  });

  // 契约：支持新增项行内「加入忽略」、顶栏「管理忽略路径」增删与诊断组 ignored_hit 一键取消忽略。
  it("支持行内加入忽略、管理忽略路径增删以及诊断组 ignored_hit 一键取消忽略", async () => {
    const harness = createAdminSyncHarness();
    const page = mountPage("/datasets", harness.fetchImpl);
    try {
      fireEvent.click(await screen.findByRole("button", { name: "一键扫描存储根" }));
      const drawer = await screen.findByRole("dialog", { name: "存储根一键扫描与动态同步" });

      // 1. 新增项行内「加入忽略」自动取消勾选并写入 scan-ignores
      const singleCheckbox = await within(drawer).findByRole<HTMLInputElement>("checkbox", {
        name: "选择新增 lerobot_pick_cup",
      });
      expect(singleCheckbox.checked).toBe(true);

      fireEvent.click(within(drawer).getByRole("button", { name: "加入忽略 lerobot_pick_cup" }));
      expect(await within(drawer).findByText("已加入忽略")).toBeTruthy();
      expect(singleCheckbox.checked).toBe(false);
      expect(
        harness.requests.some(
          (req) =>
            req.method === "POST" &&
            req.pathname === "/api/storage-roots/dataset1/scan-ignores" &&
            JSON.stringify(req.body) === JSON.stringify({ rel_path: "lerobot_pick_cup" }),
        ),
      ).toBe(true);

      // 2. 展开第 6 组诊断，对 ignored_hit 一键「取消忽略」命中 tmp_backup (ignore_id=101)
      fireEvent.click(within(drawer).getByText(/6\. 诊断与跳过项/));
      const unignoreBtn = await within(drawer).findByRole("button", {
        name: "取消忽略 tmp_backup/old_run",
      });
      fireEvent.click(unignoreBtn);
      expect(await within(drawer).findByText("已取消忽略")).toBeTruthy();
      expect(
        harness.requests.some(
          (req) =>
            req.method === "DELETE" &&
            req.pathname === "/api/storage-roots/dataset1/scan-ignores/101",
        ),
      ).toBe(true);

      // 3. 打开顶栏「管理忽略路径」面板，查看已存在的 lerobot_pick_cup 并移除
      fireEvent.click(within(drawer).getByRole("button", { name: "管理忽略路径" }));
      const ignorePanel = await within(drawer).findByRole("region", { name: "管理忽略路径" });
      const removeBtn = await within(ignorePanel).findByRole("button", {
        name: "移除忽略 lerobot_pick_cup",
      });
      fireEvent.click(removeBtn);
      await waitFor(() => {
        expect(
          harness.requests.some(
            (req) =>
              req.method === "DELETE" &&
              req.pathname.startsWith("/api/storage-roots/dataset1/scan-ignores/20"),
          ),
        ).toBe(true);
      });
    } finally {
      page.close();
    }
  });

  // 契约：已应用报告记录于 sessionStorage，防重复提交并在重开抽屉后保留提示；>15 分钟旧报告展示警告；派生 dataset_sizing 完成后自动刷新大小。
  it("已应用扫描报告禁止重复提交且跨重开持久化，旧报告展示过期提醒，派生统计完成后刷新大小", async () => {
    const staleReport: StorageSyncPreviewReport = {
      ...makeFullReport(),
      created_at: new Date(Date.now() - 25 * 60 * 1000).toISOString(),
    };
    let sizingDone = false;
    const baseHarness = createAdminSyncHarness({
      initialLatest: {
        job: COMPLETED_SCAN_JOB,
        report: staleReport,
        report_available: true,
        report_error: null,
      },
    });
    const page = mountPage("/datasets", async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/jobs" && url.searchParams.get("type_name") === "dataset_sizing") {
        sizingDone = true;
        return Response.json({
          items: [{ ...completedJob, job_id: "8901", type_name: "dataset_sizing" }],
          next_cursor: null,
        });
      }
      return baseHarness.fetchImpl(request);
    });
    try {
      fireEvent.click(await screen.findByRole("button", { name: "一键扫描存储根" }));
      const drawer = await screen.findByRole("dialog", { name: "存储根一键扫描与动态同步" });
      expect(
        await within(drawer).findByText(/报告生成于 2\d 分钟前，建议重新扫描核对最新目录状态/),
      ).toBeTruthy();

      const datasetsCallsBefore = baseHarness.requests.filter(
        (r) => r.pathname === "/api/datasets",
      ).length;
      fireEvent.click(within(drawer).getByRole("button", { name: "应用所选变更" }));

      expect(
        await within(drawer).findByText(
          `本次扫描报告（#${SCAN_JOB_ID}）已应用同步；如需继续同步最新变更请重新扫描存储根。`,
        ),
      ).toBeTruthy();
      expect(
        within(drawer).getByRole<HTMLButtonElement>("button", { name: "应用所选变更" }).disabled,
      ).toBe(true);
      expect(
        within(drawer).getByRole<HTMLInputElement>("checkbox", {
          name: "选择新增 lerobot_pick_cup",
        }).checked,
      ).toBe(false);

      // 关闭并重新打开抽屉后，sessionStorage 持久化仍阻止重复应用同一份报告
      fireEvent.click(within(drawer).getByRole("button", { name: /关\s*闭/ }));
      await waitFor(() => {
        expect(screen.queryByRole("region", { name: "影响摘要" })).toBeNull();
      });
      fireEvent.click(screen.getByRole("button", { name: "一键扫描存储根" }));
      expect(
        await screen.findByText(
          `本次扫描报告（#${SCAN_JOB_ID}）已应用同步；如需继续同步最新变更请重新扫描存储根。`,
        ),
      ).toBeTruthy();
      expect(screen.getByRole<HTMLButtonElement>("button", { name: "应用所选变更" }).disabled).toBe(
        true,
      );

      // 等待派生 dataset_sizing 延迟追踪触发二次刷新
      await waitFor(
        () => {
          expect(sizingDone).toBe(true);
          expect(
            baseHarness.requests.filter((r) => r.pathname === "/api/datasets").length,
          ).toBeGreaterThan(datasetsCallsBefore + 1);
        },
        { timeout: 4500 },
      );
    } finally {
      page.close();
    }
  });

  // 契约：无报告且无诊断的取消/中断/失败终态扫描绝不渲染空白，必须给出明确提示。
  it.each([
    ["cancelled", `存储根扫描作业 #${SCAN_JOB_ID} 已取消`],
    ["interrupted", `存储根扫描作业 #${SCAN_JOB_ID} 已中断`],
    ["failed", `存储根扫描作业 #${SCAN_JOB_ID} 执行失败`],
  ] as const)("扫描终态 %s 且无预览报告时渲染明确提示而非空白", async (kind, expectedTitle) => {
    const baseSummary = COMPLETED_SCAN_JOB.summary;
    if (!baseSummary) throw new Error("扫描样本缺摘要");
    const terminalScan: Job =
      kind === "cancelled"
        ? {
            ...COMPLETED_SCAN_JOB,
            state: "cancelled",
            summary: { ...baseSummary, state: "cancelled", outcome: null },
            diagnostics: [],
          }
        : kind === "interrupted"
          ? {
              ...COMPLETED_SCAN_JOB,
              state: "interrupted",
              summary: { ...baseSummary, state: "interrupted", outcome: null },
              diagnostics: [],
            }
          : {
              ...COMPLETED_SCAN_JOB,
              state: "completed",
              summary: { ...baseSummary, outcome: "failed" },
              diagnostics: [],
            };
    const harness = createAdminSyncHarness({
      initialLatest: {
        job: terminalScan,
        report: null,
        report_available: false,
        report_error: null,
      },
    });
    const view = mountPage("/datasets", harness.fetchImpl);
    try {
      fireEvent.click(await screen.findByRole("button", { name: "一键扫描存储根" }));
      const drawer = await screen.findByRole("dialog", { name: "存储根一键扫描与动态同步" });
      expect(await within(drawer).findByText(expectedTitle)).toBeTruthy();
    } finally {
      view.close();
    }
  });

  // 契约：排队中的扫描作业如实展示排队原因（绝不谎报正在执行），并支持抽屉内联点击「取消任务」。
  it("扫描排队态明确区分等待原因且支持抽屉内联取消任务", async () => {
    const queuedScan: Job = {
      ...RUNNING_SCAN_JOB,
      state: "queued",
      wait_reason: "navigation_lock",
      progress: null,
    };
    let cancelCalled = false;
    const queuedHarness = createAdminSyncHarness({
      initialLatest: {
        job: queuedScan,
        report: null,
        report_available: false,
        report_error: null,
      },
    });
    const queuedPage = mountPage("/datasets", async (request) => {
      const url = new URL(request.url);
      if (url.pathname === `/api/jobs/${SCAN_JOB_ID}/cancel` && request.method === "POST") {
        cancelCalled = true;
        return Response.json({ ...queuedScan, state: "cancelling" });
      }
      return queuedHarness.fetchImpl(request);
    });
    try {
      fireEvent.click(await screen.findByRole("button", { name: "一键扫描存储根" }));
      const drawer = await screen.findByRole("dialog", { name: "存储根一键扫描与动态同步" });
      expect(await within(drawer).findByText("等待导航层写锁")).toBeTruthy();
      expect(within(drawer).queryByText(/正在执行/)).toBeNull();
      fireEvent.click(within(drawer).getByRole("button", { name: "取消任务" }));
      await waitFor(() => {
        expect(cancelCalled).toBe(true);
      });
    } finally {
      queuedPage.close();
    }
  });

  // 契约：管理忽略路径新增规则后立即联动取消勾选当前报告中的匹配项，且超过 50 行的面板启用分页。
  it("新增忽略规则实时联动取消勾选前缀匹配的新增候选项，超过 50 行自动启用表格分页", async () => {
    const baseReport = makeFullReport();
    const templateCandidate = baseReport.new_datasets[0];
    if (!templateCandidate) throw new Error("报告样本缺候选");
    const bulkNewDatasets = [
      ...baseReport.new_datasets,
      ...Array.from({ length: 55 }, (_, idx) => ({
        ...templateCandidate,
        item_id: `bulk-new-${String(idx)}`,
        storage_root_name: "dataset1",
        rel_path: idx < 2 ? `raw_batch/sub_${String(idx)}` : `extra_dir/ds_${String(idx)}`,
        suggested_name: idx < 2 ? `raw_sub_${String(idx)}` : `extra_ds_${String(idx)}`,
      })),
    ];
    const harness = createAdminSyncHarness({
      initialLatest: {
        job: COMPLETED_SCAN_JOB,
        report: { ...baseReport, new_datasets: bulkNewDatasets },
        report_available: true,
        report_error: null,
      },
    });
    const page = mountPage("/datasets", harness.fetchImpl);
    try {
      fireEvent.click(await screen.findByRole("button", { name: "一键扫描存储根" }));
      const drawer = await screen.findByRole("dialog", { name: "存储根一键扫描与动态同步" });
      expect(
        await within(drawer).findByRole("checkbox", { name: "选择新增 raw_sub_0" }),
      ).toHaveProperty("checked", true);
      // 57 条数据按默认每页 50 条分页，第 2 页页码可见且第 55 条不在第 1 页渲染
      expect(within(drawer).getByTitle("2")).toBeTruthy();
      expect(within(drawer).queryByRole("checkbox", { name: "选择新增 extra_ds_54" })).toBeNull();

      fireEvent.click(within(drawer).getByRole("button", { name: "管理忽略路径" }));
      const ignorePanel = await within(drawer).findByRole("region", { name: "管理忽略路径" });
      fireEvent.change(within(ignorePanel).getByRole("textbox", { name: "新增忽略相对路径" }), {
        target: { value: "raw_batch" },
      });
      fireEvent.click(within(ignorePanel).getByRole("button", { name: "新增忽略" }));

      await waitFor(() => {
        expect(
          within(drawer).getByRole<HTMLInputElement>("checkbox", { name: "选择新增 raw_sub_0" })
            .checked,
        ).toBe(false);
        expect(
          within(drawer).getByRole<HTMLInputElement>("checkbox", { name: "选择新增 raw_sub_1" })
            .checked,
        ).toBe(false);
      });
    } finally {
      page.close();
    }
  });
});
