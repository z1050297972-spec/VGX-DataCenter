// 存储根一键扫描与批量动态同步 HTTP 边界（Platform v2 F1）：仅消费 OpenAPI 生成类型，经账号客户端发出同源请求。
import type { AccountCall } from "./accounts";
import { JOB_POLL_INTERVAL_MS, type Job } from "./jobs";
import { requestData } from "./_request";
import type { components } from "./schema";

/** 发起存储根一键扫描请求体；省略或 null 时扫描全部活跃数据集/混合根。 */
export type StorageSyncScanInput = components["schemas"]["StorageSyncScanRequest"];
/** 查询扫描作业状态与冻结预览报告的组合响应。 */
export type StorageSyncScanResult = components["schemas"]["StorageSyncScanResultResponse"];
/** 阶段一只读扫描生成的完整冻结预览报告（6 组发现项 + 存储根状态 + 汇总统计）。 */
export type StorageSyncPreviewReport = components["schemas"]["StorageSyncPreviewReport"];
/** 扫描预览报告各分组统计摘要。 */
export type StorageSyncReportSummary = components["schemas"]["StorageSyncReportSummary"];
/** 提交阶段二批量同步应用作业请求体。 */
export type StorageSyncApplyInput = components["schemas"]["StorageSyncApplyRequest"];
/** 管理员单条勾选与覆盖配置。 */
export type ApplyItemSelection = components["schemas"]["ApplyItemSelection"];
/** 发现组 1：新发现数据集（含多子集同构容器）候选。 */
export type NewDatasetCandidate = components["schemas"]["NewDatasetCandidate"];
/** 发现组 2：同存储根改名/替换候选（默认锁定原 dataset_id）。 */
export type RenameCandidate = components["schemas"]["RenameCandidate"];
/** 发现组 3：既有数据集增量变更候选。 */
export type ExistingUpdateCandidate = components["schemas"]["ExistingUpdateCandidate"];
/** 发现组 4：在线根确认整库消失的疑似移除候选（默认绝不勾选）。 */
export type SuspectedRemovalCandidate = components["schemas"]["SuspectedRemovalCandidate"];
/** 发现组 5：F3 路径迁移单折叠生成的批量改指向候选。 */
export type PathMigrationCandidate = components["schemas"]["PathMigrationCandidate"];
/** 导航层顶层未登记条目归档清理候选（默认绝不勾选）。 */
export type UnregisteredNavCandidate = components["schemas"]["UnregisteredNavCandidate"];
/** 发现组 6：只读诊断与跳过项。 */
export type ScanDiagnosticItem = components["schemas"]["ScanDiagnosticItem"];
/** 单个存储根在本次扫描中的在线与跳过摘要。 */
export type ScannedRootSummary = components["schemas"]["ScannedRootSummary"];
/** 多子集同构容器中的子数据集摘要。 */
export type ContainerSplitOption = components["schemas"]["ContainerSplitOption"];
/** 只读嗅探得到的格式与多版本 LeRobot 浅层元信息。 */
export type DetectedFormatInfo = components["schemas"]["DetectedFormatInfo"];
/** 多子集同构容器入库模式：合并单库或拆分为独立库。 */
export type ContainerMode = NewDatasetCandidate["default_container_mode"];
/** 同根改名/替换模式：锁定原编号原地替换或拆为独立新建+移入已移除。 */
export type RenameMode = RenameCandidate["default_rename_mode"];
/** 既有数据集增量变更子类型枚举。 */
export type ExistingUpdateKind = ExistingUpdateCandidate["update_kinds"][number];
/** 诊断与跳过项分类枚举。 */
export type DiagnosticCategoryKind = ScanDiagnosticItem["category"];

/** 按扫描作业编号查询的请求上下文（十进制文本编号，防止丢失 64 位精度）。 */
export interface StorageSyncScanCall extends AccountCall {
  /** 存储根扫描作业编号。 */
  jobId: Job["job_id"];
}

/** 平台唯一登记的 6 个中文数据来源枚举，与后端 navwrite.policy.DATA_ORIGINS 保持一致。 */
export const DATA_ORIGINS = [
  "真机采集",
  "UMI 采集",
  "ego 采集",
  "仿真生成",
  "开源下载",
  "未知",
] as const;

/** 合法的数据来源中文枚举值。 */
export type SyncDataOrigin = (typeof DATA_ORIGINS)[number];

/** 新发现数据集的默认来源；平台严禁猜测真实采集来源（ADR 0015）。 */
export const DEFAULT_SYNC_DATA_ORIGIN: SyncDataOrigin = "未知";

/** 存储同步接口 HTTP 请求超时预算（毫秒），沿用平台 10 秒统一上限。 */
export const STORAGE_SYNC_REQUEST_TIMEOUT_MS = 10_000;

/** 扫描与应用作业运行中轮询间隔（毫秒），复用平台统一作业轮询节奏（2.5 秒）。 */
export const STORAGE_SYNC_POLL_INTERVAL_MS = JOB_POLL_INTERVAL_MS;

/** 同步扫描查询缓存保留 5 分钟，登出或 401 时由 queryClient.clear() 统一释放。 */
export const STORAGE_SYNC_GC_TIME_MS = 5 * 60 * 1000;

/**
 * 管理员发起一次存储根一键只读扫描作业，返回排队作业记录。
 * 副作用：提交 POST /api/storage-sync/scan；超时上限 10 秒，不自动重试。
 */
export function startStorageSyncScan(
  input: AccountCall<StorageSyncScanInput | undefined>,
): Promise<Job> {
  return requestData(input.signal, STORAGE_SYNC_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/storage-sync/scan", {
      body: input.payload ?? {},
      signal,
    }),
  );
}

/**
 * 管理员查询最近一次存储根扫描作业的状态、进度与冻结预览报告。
 * 副作用：只读 GET /api/storage-sync/scans/latest；超时上限 10 秒。
 */
export function getLatestStorageSyncScan(input: AccountCall): Promise<StorageSyncScanResult> {
  return requestData(input.signal, STORAGE_SYNC_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/storage-sync/scans/latest", { signal }),
  );
}

/**
 * 管理员按扫描作业编号查询状态、进度与冻结预览报告。
 * 副作用：只读 GET /api/storage-sync/scans/{job_id}；超时上限 10 秒。
 */
export function getStorageSyncScan(input: StorageSyncScanCall): Promise<StorageSyncScanResult> {
  return requestData(input.signal, STORAGE_SYNC_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/storage-sync/scans/{job_id}", {
      params: { path: { job_id: input.jobId } },
      signal,
    }),
  );
}

/**
 * 管理员提交审阅勾选后的存储同步应用作业，返回排队作业记录。
 * 副作用：提交 POST /api/storage-sync/apply；返回仅代表已入队，实际写入由 worker 持锁执行。
 */
export function applyStorageSync(input: AccountCall<StorageSyncApplyInput>): Promise<Job> {
  return requestData(input.signal, STORAGE_SYNC_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/storage-sync/apply", {
      body: input.payload,
      signal,
    }),
  );
}
