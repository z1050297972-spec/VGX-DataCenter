// 存储根同步审阅抽屉的纯状态建模、载荷构造与文案映射（Platform v2 F1）。
import type { Job } from "../api/jobs";
import {
  DATA_ORIGINS,
  DEFAULT_SYNC_DATA_ORIGIN,
  type ApplyItemSelection,
  type ContainerMode,
  type DetectedFormatInfo,
  type DiagnosticCategoryKind,
  type ExistingUpdateKind,
  type RenameMode,
  type ScanDiagnosticItem,
  type StorageSyncApplyInput,
  type StorageSyncPreviewReport,
  type SyncDataOrigin,
} from "../api/storageSync";

/** 已应用同步的扫描作业编号在 sessionStorage 中的有界持久化键。 */
export const APPLIED_SCAN_JOB_IDS_KEY = "rdp.storageSync.appliedScanJobIds";
const MAX_STORED_APPLIED_SCAN_IDS = 100;

/** 扫描预览报告超过 15 分钟提示重新扫描的阈值（毫秒）。 */
export const STALE_REPORT_THRESHOLD_MS = 15 * 60 * 1000;

/** 审阅抽屉内针对单份扫描报告的编辑与勾选草稿状态。 */
export interface SyncReviewDraft {
  /** 已勾选待应用的条目 item_id 集合；疑似移除项初始必为空。 */
  readonly selectedIds: ReadonlySet<string>;
  /** 顶部“批量设置数据来源”，默认“未知”，作用于未单独覆盖的新增项。 */
  readonly batchDataOrigin: SyncDataOrigin;
  /** 新增项的逐条来源覆盖表（item_id -> SyncDataOrigin）。 */
  readonly itemOrigins: Readonly<Record<string, SyncDataOrigin>>;
  /** 新增项的可编辑数据集名称表（item_id -> 文本）。 */
  readonly itemNames: Readonly<Record<string, string>>;
  /** 多子集同构容器模式表（item_id -> merged | split）。 */
  readonly containerModes: Readonly<Record<string, ContainerMode>>;
  /** 同根改名/替换处理模式表（item_id -> rename | split_new_and_remove）。 */
  readonly renameModes: Readonly<Record<string, RenameMode>>;
  /** 本次审阅中已内联加入忽略的新增项 item_id 集合。 */
  readonly ignoredNewIds: ReadonlySet<string>;
  /** 本次审阅中已一键取消忽略的诊断项唯一键集合。 */
  readonly unignoredDiagKeys: ReadonlySet<string>;
}

/** 各差异分组当前勾选与总数统计。 */
export interface SyncSelectionCounts {
  readonly newDatasets: number;
  readonly newDatasetsTotal: number;
  readonly renames: number;
  readonly renamesTotal: number;
  readonly existingUpdates: number;
  readonly existingUpdatesTotal: number;
  readonly pathMigrations: number;
  readonly pathMigrationsTotal: number;
  readonly suspectedRemovals: number;
  readonly suspectedRemovalsTotal: number;
  readonly unregisteredNavEntries: number;
  readonly unregisteredNavEntriesTotal: number;
  readonly totalSelected: number;
}

/** 既有数据集变更子类型中文标签。 */
export const EXISTING_UPDATE_KIND_LABELS: Record<ExistingUpdateKind, string> = {
  new_subsets: "新增子集",
  meta_changed: "元信息变更",
  partial_missing: "部分链接丢失",
};

/** 既有数据集变更子类型 Tag 语义色。 */
export const EXISTING_UPDATE_KIND_COLORS: Record<ExistingUpdateKind, string> = {
  new_subsets: "green",
  meta_changed: "blue",
  partial_missing: "orange",
};

/** 诊断与跳过项 9 类中文标签，使用完整 Record 确保覆盖后端全部枚举。 */
export const DIAGNOSTIC_CATEGORY_LABELS: Record<DiagnosticCategoryKind, string> = {
  in_progress: "在途写入",
  permission_denied: "无权限",
  incomplete: "不完整",
  offline_root: "离线根",
  skipped_root: "已跳过根",
  weight_dir: "模型权重目录",
  reserved_dir: "系统保留目录",
  ignored_hit: "已忽略命中",
  unrecognized: "未识别目录",
};

/** 诊断与跳过项分类 Tag 语义色。 */
export const DIAGNOSTIC_CATEGORY_COLORS: Record<DiagnosticCategoryKind, string> = {
  in_progress: "processing",
  permission_denied: "error",
  incomplete: "warning",
  offline_root: "warning",
  skipped_root: "default",
  weight_dir: "purple",
  reserved_dir: "default",
  ignored_hit: "cyan",
  unrecognized: "default",
};

/** 将字符串收敛为合法 SyncDataOrigin；非登记值一律回退“未知”。 */
export function normalizeSyncDataOrigin(raw: string | null | undefined): SyncDataOrigin {
  return (DATA_ORIGINS as readonly string[]).includes(raw ?? "")
    ? (raw as SyncDataOrigin)
    : DEFAULT_SYNC_DATA_ORIGIN;
}

/**
 * 由冻结预览报告初始化审阅草稿。
 * 安全底线：疑似整库移除项（suspected_removals）无论后端标记如何，前端初始均强制不勾选。
 */
export function createInitialSyncDraft(report: StorageSyncPreviewReport): SyncReviewDraft {
  const selectedIds = new Set<string>();
  const itemNames: Record<string, string> = {};
  const containerModes: Record<string, ContainerMode> = {};
  const renameModes: Record<string, RenameMode> = {};

  for (const item of report.new_datasets) {
    if (item.default_selected) selectedIds.add(item.item_id);
    itemNames[item.item_id] = item.suggested_name;
    containerModes[item.item_id] = item.default_container_mode;
  }
  for (const item of report.renames_or_replacements) {
    if (item.default_selected) selectedIds.add(item.item_id);
    renameModes[item.item_id] = item.default_rename_mode;
  }
  for (const item of report.existing_updates) {
    if (item.default_selected) selectedIds.add(item.item_id);
  }
  for (const item of report.path_migrations) {
    if (item.default_selected) selectedIds.add(item.item_id);
  }
  // suspected_removals 严禁默认勾选，必须由管理员在阅读安全声明后逐项手动勾选。

  return {
    selectedIds,
    batchDataOrigin: DEFAULT_SYNC_DATA_ORIGIN,
    itemOrigins: {},
    itemNames,
    containerModes,
    renameModes,
    ignoredNewIds: new Set<string>(),
    unignoredDiagKeys: new Set<string>(),
  };
}

/** 校验编辑后的单层数据集目录名，防止包含路径分隔符或相对段。 */
export function validateDatasetEntryName(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return "数据集名称不能为空";
  if (trimmed.length > 255) return "数据集名称不能超过 255 个字符";
  if (trimmed === "." || trimmed === "..") return "数据集名称不能为 . 或 ..";
  if (trimmed.includes("/") || trimmed.includes("\\")) {
    return "数据集名称不能包含斜杠或反斜杠";
  }
  return null;
}

/** 计算审阅抽屉各组当前勾选数量，供顶部影响摘要条与底部操作栏共用。 */
export function computeSelectionCounts(
  report: StorageSyncPreviewReport,
  draft: SyncReviewDraft,
): SyncSelectionCounts {
  const newDatasets = report.new_datasets.filter((item) =>
    draft.selectedIds.has(item.item_id),
  ).length;
  const renames = report.renames_or_replacements.filter((item) =>
    draft.selectedIds.has(item.item_id),
  ).length;
  const existingUpdates = report.existing_updates.filter((item) =>
    draft.selectedIds.has(item.item_id),
  ).length;
  const pathMigrations = report.path_migrations.filter((item) =>
    draft.selectedIds.has(item.item_id),
  ).length;
  const suspectedRemovals = report.suspected_removals.filter((item) =>
    draft.selectedIds.has(item.item_id),
  ).length;
  const unregisteredList = report.unregistered_nav_entries ?? [];
  const unregisteredNavEntries = unregisteredList.filter((item) =>
    draft.selectedIds.has(item.item_id),
  ).length;
  return {
    newDatasets,
    newDatasetsTotal: report.new_datasets.length,
    renames,
    renamesTotal: report.renames_or_replacements.length,
    existingUpdates,
    existingUpdatesTotal: report.existing_updates.length,
    pathMigrations,
    pathMigrationsTotal: report.path_migrations.length,
    suspectedRemovals,
    suspectedRemovalsTotal: report.suspected_removals.length,
    unregisteredNavEntries,
    unregisteredNavEntriesTotal: unregisteredList.length,
    totalSelected:
      newDatasets +
      renames +
      existingUpdates +
      pathMigrations +
      suspectedRemovals +
      unregisteredNavEntries,
  };
}

/** 查找已勾选新增项中是否存在非法自定义名称。 */
export function findSelectedNameError(
  report: StorageSyncPreviewReport,
  draft: SyncReviewDraft,
): string | null {
  for (const item of report.new_datasets) {
    if (!draft.selectedIds.has(item.item_id)) continue;
    const mode = draft.containerModes[item.item_id] ?? item.default_container_mode;
    if (item.is_container && mode === "split") continue;
    const name = draft.itemNames[item.item_id] ?? item.suggested_name;
    const error = validateDatasetEntryName(name);
    if (error) return `新增项「${item.rel_path}」：${error}`;
  }
  return null;
}

function buildNewDatasetSelections(
  report: StorageSyncPreviewReport,
  draft: SyncReviewDraft,
): ApplyItemSelection[] {
  const items: ApplyItemSelection[] = [];
  for (const candidate of report.new_datasets) {
    if (!draft.selectedIds.has(candidate.item_id)) continue;
    const containerMode =
      draft.containerModes[candidate.item_id] ?? candidate.default_container_mode;
    const editedName = (draft.itemNames[candidate.item_id] ?? candidate.suggested_name).trim();
    const overrideOrigin = draft.itemOrigins[candidate.item_id];
    const entry: ApplyItemSelection = {
      item_id: candidate.item_id,
      kind: "new_dataset",
    };
    if (candidate.is_container || candidate.sub_entries.length > 0) {
      entry.container_mode = containerMode;
    }
    if (
      !(candidate.is_container && containerMode === "split") &&
      editedName !== candidate.suggested_name
    ) {
      entry.dataset_name = editedName;
    }
    if (overrideOrigin !== undefined) {
      entry.data_origin = overrideOrigin;
    }
    items.push(entry);
  }
  return items;
}

/**
 * 将审阅草稿确定性地转换为 POST /api/storage-sync/apply 请求体。
 * 按固定顺序输出，仅包含已勾选项，单条来源覆盖优先于顶部批量来源。
 */
export function buildStorageSyncApplyPayload(
  scanJobId: string,
  report: StorageSyncPreviewReport,
  draft: SyncReviewDraft,
): StorageSyncApplyInput {
  const items: ApplyItemSelection[] = buildNewDatasetSelections(report, draft);

  for (const candidate of report.renames_or_replacements) {
    if (!draft.selectedIds.has(candidate.item_id)) continue;
    const renameMode = draft.renameModes[candidate.item_id] ?? candidate.default_rename_mode;
    items.push({
      item_id: candidate.item_id,
      kind: "rename_or_replacement",
      rename_mode: renameMode,
    });
  }

  for (const candidate of report.existing_updates) {
    if (!draft.selectedIds.has(candidate.item_id)) continue;
    items.push({
      item_id: candidate.item_id,
      kind: "existing_update",
    });
  }

  for (const candidate of report.path_migrations) {
    if (!draft.selectedIds.has(candidate.item_id)) continue;
    items.push({
      item_id: candidate.item_id,
      kind: "path_migration",
    });
  }

  for (const candidate of report.suspected_removals) {
    if (!draft.selectedIds.has(candidate.item_id)) continue;
    items.push({
      item_id: candidate.item_id,
      kind: "suspected_removal",
    });
  }

  for (const candidate of report.unregistered_nav_entries ?? []) {
    if (!draft.selectedIds.has(candidate.item_id)) continue;
    items.push({
      item_id: candidate.item_id,
      kind: "unregistered_nav_entry",
    });
  }

  return {
    scan_job_id: scanJobId,
    batch_data_origin: draft.batchDataOrigin,
    items,
  };
}

/** 格式化浅层格式与 LeRobot 版本标签，例如 "lerobot v2.1"。 */
export function formatDetectedFormat(info: DetectedFormatInfo): string {
  const version = info.codebase_version ?? info.normalized_version ?? info.nav_format_version;
  return version ? `${info.format_kind} ${version}` : info.format_kind;
}

/** 生成诊断项稳定键，用于表格 rowKey 与已取消忽略状态跟踪。 */
export function diagnosticItemKey(item: ScanDiagnosticItem, index: number): string {
  return `${item.category}:${item.storage_root_name}:${item.rel_path ?? item.abs_path ?? String(index)}:${String(index)}`;
}

/** 判断存储同步应用作业是否已完成实际写入（含带警告成功或部分成功）。 */
export function isSyncApplyOutcomeApplied(job: Job | null | undefined): boolean {
  if (job?.state !== "completed") return false;
  const outcome = job.summary?.outcome;
  return (
    outcome === "succeeded" ||
    outcome === "succeeded_with_warnings" ||
    outcome === "partially_succeeded"
  );
}

/** 从 sessionStorage 读取已应用同步的扫描作业编号集合。 */
export function readAppliedScanJobIds(): Set<string> {
  try {
    const raw = window.sessionStorage.getItem(APPLIED_SCAN_JOB_IDS_KEY);
    if (!raw) return new Set<string>();
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set<string>();
    return new Set(
      parsed.filter((item): item is string => typeof item === "string" && item.length > 0),
    );
  } catch {
    return new Set<string>();
  }
}

function writeAppliedScanJobIds(ids: ReadonlySet<string>): void {
  try {
    const bounded = Array.from(ids).slice(-MAX_STORED_APPLIED_SCAN_IDS);
    window.sessionStorage.setItem(APPLIED_SCAN_JOB_IDS_KEY, JSON.stringify(bounded));
  } catch {
    // 隐私模式或存储受限时忽略异常，内存状态仍生效。
  }
}

/** 将已成功应用的 scan_job_id 记入 sessionStorage 并返回最新集合。 */
export function recordAppliedScanJobId(scanJobId: string): Set<string> {
  const next = readAppliedScanJobIds();
  if (scanJobId.trim()) {
    next.add(scanJobId.trim());
    writeAppliedScanJobIds(next);
  }
  return next;
}

/** 新发起扫描返回新作业编号时清除同号历史标记（兼容固定编号测试替身）。 */
export function clearAppliedScanJobId(scanJobId: string): Set<string> {
  const next = readAppliedScanJobIds();
  if (next.delete(scanJobId.trim())) {
    writeAppliedScanJobIds(next);
  }
  return next;
}

/** 计算扫描报告距今是否超过 15 分钟；超过时返回向下取整的分钟数，否则返回 null。 */
export function computeStaleReportMinutes(createdAt: string, nowMs: number): number | null {
  const createdMs = Date.parse(createdAt);
  if (!Number.isFinite(createdMs)) return null;
  const elapsedMs = nowMs - createdMs;
  if (elapsedMs <= STALE_REPORT_THRESHOLD_MS) return null;
  return Math.max(15, Math.floor(elapsedMs / 60_000));
}

/** 新增忽略路径后，立即将当前草稿中同存储根且精确或前缀命中的待新增项取消勾选并标为已忽略。 */
export function applyIgnoreRuleToDraft(
  report: StorageSyncPreviewReport,
  draft: SyncReviewDraft,
  rootName: string,
  relPath: string,
): { readonly nextDraft: SyncReviewDraft; readonly matchedCount: number } {
  const normalizedRule = relPath.trim().replace(/^\/+|\/+$/g, "");
  if (!normalizedRule) return { nextDraft: draft, matchedCount: 0 };
  const matchedIds = report.new_datasets
    .filter((item) => {
      if (item.storage_root_name !== rootName) return false;
      const itemRel = item.rel_path.replace(/^\/+|\/+$/g, "");
      return itemRel === normalizedRule || itemRel.startsWith(`${normalizedRule}/`);
    })
    .map((item) => item.item_id);
  if (matchedIds.length === 0) return { nextDraft: draft, matchedCount: 0 };

  const nextSelected = new Set(draft.selectedIds);
  const nextIgnored = new Set(draft.ignoredNewIds);
  for (const id of matchedIds) {
    nextSelected.delete(id);
    nextIgnored.add(id);
  }
  return {
    nextDraft: { ...draft, selectedIds: nextSelected, ignoredNewIds: nextIgnored },
    matchedCount: matchedIds.length,
  };
}
