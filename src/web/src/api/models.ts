// 模型架构准入与权重仓库 HTTP 边界（M2-B）：全部使用 OpenAPI 生成类型与统一账号客户端。
import type { AccountCall } from "./accounts";
import type { Job } from "./jobs";
import type { components, operations } from "./schema";
import { requestData } from "./_request";

/** 内置模型架构预设模板。 */
export type ModelTemplate = components["schemas"]["ModelTemplate"];
/** 内置模型架构预设模板列表响应。 */
export type ModelTemplatesResponse = components["schemas"]["ModelTemplatesResponse"];
/** 全局默认模型权重存储配置视图。 */
export type ModelSettings = components["schemas"]["ModelSettingsView"];
/** 管理员更新全局默认权重存储配置请求体。 */
export type UpdateModelSettingsInput = components["schemas"]["UpdateModelSettingsRequest"];

/** L1/L2/L3 模型架构准入检测规范。 */
export type CheckSpec = components["schemas"]["CheckSpec"];
/** L3 人工复核清单条目定义。 */
export type ManualChecklistItemDef = components["schemas"]["ManualChecklistItemDef"];
/** L3 人工复核清单作答条目。 */
export type ManualChecklistAnswer = components["schemas"]["ManualChecklistAnswer"];
/** LeRobot 兼容档位枚举。 */
export type LeRobotProfile = CheckSpec["lerobot_profile"];
/** 模型架构目录状态枚举。 */
export type ArchDirStatus = components["schemas"]["ModelArchitectureView"]["dir_status"];
/** 模型架构启用状态枚举。 */
export type ArchStatus = components["schemas"]["ModelArchitectureView"]["status"];
/** 模型架构完整视图。 */
export type ModelArchitecture = components["schemas"]["ModelArchitectureView"];
/** 模型架构列表响应。 */
export type ModelArchitecturesResponse = components["schemas"]["ModelArchitecturesResponse"];
/** 管理员创建模型架构请求体。 */
export type CreateArchitectureInput = components["schemas"]["CreateArchitectureRequest"];
/** 管理员更新模型架构请求体。 */
export type UpdateArchitectureInput = components["schemas"]["UpdateArchitectureRequest"];
/** 管理员删除无关联权重的模型架构响应。 */
export type DeleteModelArchitectureResult = components["schemas"]["DeleteModelArchitectureResult"];

/** 数据集准入自动检测结论枚举。 */
export type AutoVerdict = components["schemas"]["DatasetArchCheckView"]["auto_verdict"];
/** 人工准入放行结论枚举。 */
export type PipelineDecision = components["schemas"]["DatasetArchCheckView"]["pipeline_decision"];
/** 核验结果新鲜度枚举。 */
export type FreshnessStatus = components["schemas"]["DatasetArchCheckView"]["freshness"];
/** 单条人工复核项状态枚举。 */
export type ManualCheckStatus = ManualChecklistAnswer["status"];
/** 准入矩阵单行摘要。 */
export type AdmissionMatrixItem = components["schemas"]["AdmissionMatrixItem"];
/** 准入矩阵查询结果与汇总计数。 */
export type AdmissionMatrixResult = components["schemas"]["AdmissionMatrixResult"];
/** 准入矩阵查询参数。 */
export type AdmissionMatrixQuery = NonNullable<
  operations["get_model_admission_matrix"]["parameters"]["query"]
>;
/** 提交准入检测作业请求体。 */
export type RunArchChecksInput = components["schemas"]["RunArchChecksRequest"];
/** 单数据集单架构完整核验与人工审核视图。 */
export type DatasetArchCheck = components["schemas"]["DatasetArchCheckView"];
/** 保存人工审核请求体。 */
export type SaveManualReviewInput = components["schemas"]["SaveManualReviewRequest"];
/** 批量智能初审请求体。 */
export type AutoReviewInput = components["schemas"]["AutoReviewChecksRequest"];
/** 批量智能初审响应结果。 */
export type AutoReviewResult = components["schemas"]["AutoReviewResult"];
/** 导出通过子集清单查询参数（支持 include_warn、only_ready、exclude_stale）。 */
export type ExportManifestQuery = NonNullable<
  operations["export_model_passed_manifest"]["parameters"]["query"]
>;
/** ACL 过滤后的通过子集清单 JSON。 */
export type PassedManifestExport = components["schemas"]["PassedManifestExport"];
/** 将通过子集清单原子保存到服务端受控目录的请求体。 */
export type SaveManifestInput = components["schemas"]["SaveManifestRequest"];
/** 服务端保存通过子集清单后的路径与清单内容响应。 */
export type SavedManifestResult = components["schemas"]["SavedManifestResponse"];
/** 数据集详情页跨架构准入与关联权重摘要。 */
export type DatasetModelSummary = components["schemas"]["DatasetModelSummary"];

/** 权重分类枚举。 */
export type WeightKind = components["schemas"]["ModelWeightView"]["weight_kind"];
/** 权重磁盘状态枚举。 */
export type WeightDiskStatus = components["schemas"]["ModelWeightView"]["disk_status"];
/** 权重台账生命周期状态枚举。 */
export type WeightStatus = components["schemas"]["ModelWeightView"]["status"];
/** 单条模型权重台账视图（严格遵循精简 5 核心字段 + weight_kind + dataset_ids 契约）。 */
export type ModelWeight = components["schemas"]["ModelWeightView"];
/** 权重台账列表与汇总统计响应。 */
export type ModelWeightList = components["schemas"]["ModelWeightListResult"];
/** 权重台账列表查询参数。 */
export type ModelWeightQuery = NonNullable<operations["list_model_weights"]["parameters"]["query"]>;
/** 手动登记或占位权重请求体。 */
export type CreateWeightInput = components["schemas"]["CreateWeightRequest"];
/** 编辑权重元数据请求体。 */
export type UpdateWeightInput = components["schemas"]["UpdateWeightRequest"];
/** 切换权重台账状态请求体（不删盘）。 */
export type SetWeightStatusInput = components["schemas"]["SetWeightStatusRequest"];
/** 发起权重一级目录扫描作业请求体。 */
export type ScanModelWeightsInput = components["schemas"]["ScanModelWeightsRequest"];
/** 发起独立模型权重目录扫描作业请求体。 */
export type ScanStandaloneWeightsInput = components["schemas"]["ScanStandaloneWeightsRequest"];
/** 查询最近一次独立模型权重目录扫描结果的查询参数。 */
export type StandaloneWeightsScanQuery = NonNullable<
  operations["get_latest_standalone_weights_scan"]["parameters"]["query"]
>;
/** 未登记一级目录权重候选。 */
export type WeightsScanCandidate = components["schemas"]["WeightsScanCandidate"];
/** 最近一次权重扫描结构化快照。 */
export type WeightsScanSnapshot = components["schemas"]["WeightsScanSnapshot"];
/** 最近一次权重扫描作业与候选快照响应。 */
export type LatestWeightsScan = components["schemas"]["LatestWeightsScanResponse"];

/** 按架构编号定位的请求上下文。 */
export interface ArchCall<T = undefined> extends AccountCall<T> {
  /** 模型架构主键编号。 */
  archId: number;
}

/** 按架构与数据集定位的核验请求上下文。 */
export interface ArchDatasetCall<T = undefined> extends ArchCall<T> {
  /** 数据集永久编号。 */
  datasetId: string;
}

/** 按权重编号定位的请求上下文。 */
export interface WeightCall<T = undefined> extends AccountCall<T> {
  /** 权重记录主键编号。 */
  weightId: number;
}

/** 模型管理接口 HTTP 超时上限（毫秒）；涵盖矩阵汇总与清单导出。 */
export const MODEL_REQUEST_TIMEOUT_MS = 15_000;
/** 常规查询新鲜期 10 秒，避免 Tab 切换瞬间重复拉取。 */
export const MODEL_STALE_TIME_MS = 10_000;
/** 内存缓存保留 5 分钟，登出或 401 时由 queryClient.clear() 统一清空。 */
export const MODEL_GC_TIME_MS = 5 * 60 * 1000;
/** 后台扫描/检测/建目录作业活跃期间的轮询间隔（毫秒）。 */
export const MODEL_POLL_INTERVAL_MS = 2_500;

/** LeRobot 兼容档位中文标签。 */
export const LEROBOT_PROFILE_LABELS: Record<LeRobotProfile, string> = {
  lerobot_0_3: "LeRobot 0.3.x (v2.0)",
  lerobot_0_4: "LeRobot 0.4.x (v2.1)",
  lerobot_0_5: "LeRobot 0.5.x (v3.0)",
  lerobot_0_6_plus: "LeRobot 0.6.x+ (v3.0+)",
  custom: "自定义",
};

/** 架构物理目录状态中文标签。 */
export const ARCH_DIR_STATUS_LABELS: Record<ArchDirStatus, string> = {
  pending_create: "待建目录",
  ready: "已就绪",
  missing: "目录缺失",
  offline: "存储离线",
};

/** 架构启用状态中文标签。 */
export const ARCH_STATUS_LABELS: Record<ArchStatus, string> = {
  active: "启用中",
  retired: "已停用",
};

/** 数据集自动准入检测结论中文标签。 */
export const AUTO_VERDICT_LABELS: Record<AutoVerdict, string> = {
  unchecked: "未检",
  pass: "通过",
  partial_pass: "部分通过",
  warning: "告警",
  fail: "不通过",
  error: "异常",
};

/** 准入核验结果新鲜度中文标签。 */
export const FRESHNESS_LABELS: Record<FreshnessStatus, string> = {
  unchecked: "未核验",
  fresh: "最新",
  stale_data: "数据已变更",
  stale_spec: "规则已升级",
  stale_both: "数据与规则均变更",
  dataset_removed: "数据集已移除",
};

/** 人工准入结论中文标签。 */
export const PIPELINE_DECISION_LABELS: Record<PipelineDecision, string> = {
  pending_review: "待审核",
  ready: "可进管线",
  needs_adaptation: "需适配",
  rejected: "不适用",
};

/** 单条 L3 人工清单状态中文标签。 */
export const MANUAL_CHECK_STATUS_LABELS: Record<ManualCheckStatus, string> = {
  pending: "待核对",
  pass: "通过",
  warn: "需注意",
  fail: "不通过",
  na: "不适用",
};

/** 权重类型中文标签。 */
export const WEIGHT_KIND_LABELS: Record<WeightKind, string> = {
  base: "基座",
  pretrain: "预训练",
  posttrain: "微调",
  teacher: "教师",
  other: "其他",
};

/** 权重磁盘状态中文标签。 */
export const WEIGHT_DISK_STATUS_LABELS: Record<WeightDiskStatus, string> = {
  unchecked: "未检",
  present: "已就绪",
  missing: "缺失",
  offline: "离线",
  transferring: "传输中",
};

/** 权重台账生命周期状态中文标签。 */
export const WEIGHT_STATUS_LABELS: Record<WeightStatus, string> = {
  active: "使用中",
  archived: "已归档",
  retired: "已停用",
};

/** 读取内置模型架构预设模板列表。 */
export function listModelTemplates(input: AccountCall): Promise<ModelTemplatesResponse> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/templates", { signal }),
  );
}

/** 读取全局默认权重存储根与基础目录配置。 */
export function getModelSettings(input: AccountCall): Promise<ModelSettings> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/settings", { signal }),
  );
}

/** 管理员更新全局默认权重存储根与基础目录配置。 */
export function updateModelSettings(
  input: AccountCall<UpdateModelSettingsInput>,
): Promise<ModelSettings> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.PUT("/api/models/settings", { body: input.payload, signal }),
  );
}

/** 列出当前账号可见的模型架构及其权重统计。 */
export function listModelArchitectures(
  input: AccountCall<{ readonly includeRetired?: boolean }>,
): Promise<ModelArchitecturesResponse> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/architectures", {
      params: { query: { include_retired: input.payload.includeRetired ?? false } },
      signal,
    }),
  );
}

/** 读取单个模型架构详情。 */
export function getModelArchitecture(input: ArchCall): Promise<ModelArchitecture> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/architectures/{arch_id}", {
      params: { path: { arch_id: input.archId } },
      signal,
    }),
  );
}

/** 管理员新建模型架构（支持模板、克隆或空白创建）。 */
export function createModelArchitecture(
  input: AccountCall<CreateArchitectureInput>,
): Promise<ModelArchitecture> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/models/architectures", { body: input.payload, signal }),
  );
}

/** 管理员更新模型架构元数据与检测规范。 */
export function updateModelArchitecture(
  input: ArchCall<UpdateArchitectureInput>,
): Promise<ModelArchitecture> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.PATCH("/api/models/architectures/{arch_id}", {
      params: { path: { arch_id: input.archId } },
      body: input.payload,
      signal,
    }),
  );
}

/** 管理员停用模型架构（绝不删除磁盘物理目录）。 */
export function retireModelArchitecture(input: ArchCall): Promise<ModelArchitecture> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/models/architectures/{arch_id}/retire", {
      params: { path: { arch_id: input.archId } },
      signal,
    }),
  );
}

/** 管理员恢复已停用的模型架构。 */
export function reactivateModelArchitecture(input: ArchCall): Promise<ModelArchitecture> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/models/architectures/{arch_id}/reactivate", {
      params: { path: { arch_id: input.archId } },
      signal,
    }),
  );
}

/** 管理员删除无关联权重的模型架构台账记录（绝不删除磁盘物理目录与权重文件）。 */
export function deleteModelArchitecture(input: ArchCall): Promise<DeleteModelArchitectureResult> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.DELETE("/api/models/architectures/{arch_id}", {
      params: { path: { arch_id: input.archId } },
      signal,
    }),
  );
}

/** 提交模型架构物理目录补建作业（需目标权重根读写权限或管理员角色）。 */
export function ensureModelArchitectureDir(input: ArchCall): Promise<Job> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/models/architectures/{arch_id}/ensure-dir", {
      params: { path: { arch_id: input.archId } },
      signal,
    }),
  );
}

/** 获取指定模型架构下的 ACL 过滤准入矩阵与计数摘要。 */
export function getModelAdmissionMatrix(
  input: ArchCall<AdmissionMatrixQuery>,
): Promise<AdmissionMatrixResult> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/architectures/{arch_id}/admission-matrix", {
      params: {
        path: { arch_id: input.archId },
        query: cleanMatrixQuery(input.payload),
      },
      signal,
    }),
  );
}

/** 提交一个或多个数据集的多版本 LeRobot 准入检测作业。 */
export function submitDatasetArchChecks(input: ArchCall<RunArchChecksInput>): Promise<Job> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/models/architectures/{arch_id}/checks", {
      params: { path: { arch_id: input.archId } },
      body: input.payload,
      signal,
    }),
  );
}

/** 获取单数据集在指定模型架构下的完整自动检测报告（L1/L2/L3）与人工审核状态。 */
export function getDatasetArchCheck(input: ArchDatasetCall): Promise<DatasetArchCheck> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/architectures/{arch_id}/checks/{dataset_id}", {
      params: { path: { arch_id: input.archId, dataset_id: input.datasetId } },
      signal,
    }),
  );
}

/** 保存单数据集在指定架构下的 L3 人工复核清单与放行结论。 */
export function saveDatasetArchReview(
  input: ArchDatasetCall<SaveManualReviewInput>,
): Promise<DatasetArchCheck> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.PUT("/api/models/architectures/{arch_id}/checks/{dataset_id}/review", {
      params: { path: { arch_id: input.archId, dataset_id: input.datasetId } },
      body: input.payload,
      signal,
    }),
  );
}

/** 对当前账号可见且处于「待人工审核」的已检数据集批量执行智能初审。 */
export function autoReviewDatasetArchChecks(
  input: ArchCall<AutoReviewInput>,
): Promise<AutoReviewResult> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/models/architectures/{arch_id}/checks/auto-review", {
      params: { path: { arch_id: input.archId } },
      body: input.payload,
      signal,
    }),
  );
}

/** 导出当前账号可见范围内的通过子集清单 JSON（含 data_signature 与导出时间戳）。 */
export function exportModelPassedManifest(
  input: ArchCall<ExportManifestQuery>,
): Promise<PassedManifestExport> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/architectures/{arch_id}/manifest", {
      params: {
        path: { arch_id: input.archId },
        query: cleanExportManifestQuery(input.payload),
      },
      signal,
    }),
  );
}

/** 将当前筛选条件下的通过子集清单原子保存到服务端受控目录，供 L4 工具与训练脚本直接消费。 */
export function saveModelPassedManifest(
  input: ArchCall<SaveManifestInput>,
): Promise<SavedManifestResult> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/models/architectures/{arch_id}/manifest/save", {
      params: { path: { arch_id: input.archId } },
      body: cleanSaveManifestInput(input.payload),
      signal,
    }),
  );
}

/** 读取单数据集在各架构下的准入结论与关联权重反查摘要（供数据集详情页嵌入卡片使用）。 */
export function getDatasetModelSummary(input: AccountCall<string>): Promise<DatasetModelSummary> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/datasets/{dataset_id}/summary", {
      params: { path: { dataset_id: input.payload } },
      signal,
    }),
  );
}

/** 列出当前账号有权访问的权重台账及总计数/总占用空间。 */
export function listModelWeights(input: AccountCall<ModelWeightQuery>): Promise<ModelWeightList> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/weights", {
      params: { query: cleanWeightQuery(input.payload) },
      signal,
    }),
  );
}

/** 读取单条模型权重详情。 */
export function getModelWeight(input: WeightCall): Promise<ModelWeight> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/weights/{weight_id}", {
      params: { path: { weight_id: input.weightId } },
      signal,
    }),
  );
}

/** 手动登记或占位模型权重并返回完整落盘路径 full_disk_path。 */
export function createModelWeight(input: AccountCall<CreateWeightInput>): Promise<ModelWeight> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/models/weights", { body: input.payload, signal }),
  );
}

/** 编辑权重元数据（仅修改数据库台账，绝不触碰磁盘文件）。 */
export function updateModelWeight(input: WeightCall<UpdateWeightInput>): Promise<ModelWeight> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.PATCH("/api/models/weights/{weight_id}", {
      params: { path: { weight_id: input.weightId } },
      body: input.payload,
      signal,
    }),
  );
}

/** 归档、停用或恢复权重台账状态（绝不提供物理删盘）。 */
export function setModelWeightStatus(
  input: WeightCall<SetWeightStatusInput>,
): Promise<ModelWeight> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/models/weights/{weight_id}/status", {
      params: { path: { weight_id: input.weightId } },
      body: input.payload,
      signal,
    }),
  );
}

/** 发起模型架构权重一级目录只读扫描作业。 */
export function scanModelArchitectureWeights(input: ArchCall<ScanModelWeightsInput>): Promise<Job> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/models/architectures/{arch_id}/weights/scan", {
      params: { path: { arch_id: input.archId } },
      body: input.payload,
      signal,
    }),
  );
}

/** 读取指定模型架构最近一次权重扫描作业状态与未登记一级候选快照。 */
export function getLatestModelWeightsScan(input: ArchCall): Promise<LatestWeightsScan> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/architectures/{arch_id}/weights/scan/latest", {
      params: { path: { arch_id: input.archId } },
      signal,
    }),
  );
}

/** 发起独立通用模型（不绑定准入架构）一级权重目录只读扫描作业。 */
export function scanStandaloneModelWeights(
  input: AccountCall<ScanStandaloneWeightsInput>,
): Promise<Job> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/models/weights/scan", {
      body: input.payload,
      signal,
    }),
  );
}

/** 读取指定存储根与分类子目录下最近一次独立模型权重扫描结果快照。 */
export function getLatestStandaloneWeightsScan(
  input: AccountCall<StandaloneWeightsScanQuery>,
): Promise<LatestWeightsScan> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/weights/scan/latest", {
      params: { query: cleanStandaloneScanQuery(input.payload) },
      signal,
    }),
  );
}

// 仅传递显式指定的清单过滤参数与非空勾选切片，避免把空数组或 undefined 序列化到查询串中。
function cleanExportManifestQuery(query: ExportManifestQuery): ExportManifestQuery {
  const result: ExportManifestQuery = {};
  if (typeof query.include_warn === "boolean") result.include_warn = query.include_warn;
  if (typeof query.only_ready === "boolean") result.only_ready = query.only_ready;
  if (typeof query.exclude_stale === "boolean") result.exclude_stale = query.exclude_stale;
  if (typeof query.only_ready_decision === "boolean") {
    result.only_ready_decision = query.only_ready_decision;
  }
  if (typeof query.only_fresh === "boolean") result.only_fresh = query.only_fresh;
  if (Array.isArray(query.dataset_ids) && query.dataset_ids.length > 0) {
    result.dataset_ids = query.dataset_ids;
  }
  if (Array.isArray(query.subset_paths) && query.subset_paths.length > 0) {
    result.subset_paths = query.subset_paths;
  }
  return result;
}

// 仅在存在勾选切片时附带 dataset_ids / subset_paths，保持全量保存请求体简洁兼容。
function cleanSaveManifestInput(payload: SaveManifestInput): SaveManifestInput {
  const result: SaveManifestInput = {
    include_warn: payload.include_warn,
    only_ready: payload.only_ready,
    exclude_stale: payload.exclude_stale,
  };
  if (Array.isArray(payload.dataset_ids) && payload.dataset_ids.length > 0) {
    result.dataset_ids = payload.dataset_ids;
  }
  if (Array.isArray(payload.subset_paths) && payload.subset_paths.length > 0) {
    result.subset_paths = payload.subset_paths;
  }
  return result;
}

// 过滤空字符串与空筛选字段，避免把空白查询参数传给后端校验。
function cleanMatrixQuery(query: AdmissionMatrixQuery): AdmissionMatrixQuery {
  const result: AdmissionMatrixQuery = {};
  if (query.only_stale) result.only_stale = true;
  if (query.auto_verdict) result.auto_verdict = query.auto_verdict;
  if (query.pipeline_decision) result.pipeline_decision = query.pipeline_decision;
  const trimmed = query.search?.trim();
  if (trimmed) result.search = trimmed;
  if (query.include_removed) result.include_removed = true;
  return result;
}

// 清理权重筛选查询参数中的空值。
function cleanWeightQuery(query: ModelWeightQuery): ModelWeightQuery {
  const result: ModelWeightQuery = {};
  if (typeof query.arch_id === "number") result.arch_id = query.arch_id;
  if (query.standalone_only) result.standalone_only = true;
  if (query.weight_kind) result.weight_kind = query.weight_kind;
  if (query.disk_status) result.disk_status = query.disk_status;
  if (query.status) result.status = query.status;
  if (query.storage_root_name) result.storage_root_name = query.storage_root_name;
  const trimmed = query.search?.trim();
  if (trimmed) result.search = trimmed;
  return result;
}

function cleanStandaloneScanQuery(query: StandaloneWeightsScanQuery): StandaloneWeightsScanQuery {
  const result: StandaloneWeightsScanQuery = {};
  const root = query.storage_root_name?.trim();
  if (root) result.storage_root_name = root;
  if (typeof query.base_rel_dir === "string") result.base_rel_dir = query.base_rel_dir.trim();
  return result;
}
