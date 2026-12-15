// 模型架构与权重仓库 HTTP 边界（M2-B）：全部使用 OpenAPI 生成类型与统一账号客户端。
import type { AccountCall } from "./accounts";
import type { Job } from "./jobs";
import type { components, operations } from "./schema";
import { requestData } from "./_request";

/** 内置模型架构预设模板。 */
export type ModelTemplate = components["schemas"]["ModelTemplate"];
/** 内置模型架构预设模板列表响应。 */
export type ModelTemplatesResponse = components["schemas"]["ModelTemplatesResponse"];
/** 默认权重存放位置视图。 */
export type ModelSettings = components["schemas"]["ModelSettingsView"];
/** 管理员更新全局默认权重存储配置请求体。 */
export type UpdateModelSettingsInput = components["schemas"]["UpdateModelSettingsRequest"];

/** L1/L2/L3 模型架构检测规范。 */
export type CheckSpec = components["schemas"]["CheckSpec"];
/** 人工核对清单（L3）条目定义。 */
export type ManualChecklistItemDef = components["schemas"]["ManualChecklistItemDef"];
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

/** 数据集详情页关联权重摘要。 */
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

/** 读取全局默认权重存储盘与基础目录配置。 */
export function getModelSettings(input: AccountCall): Promise<ModelSettings> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/settings", { signal }),
  );
}

/** 管理员更新全局默认权重存储盘与基础目录配置。 */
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

/** 读取单数据集在关联权重摘要（供数据集详情页嵌入卡片使用）。 */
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

/** 读取指定存储盘与分类子目录下最近一次独立模型权重扫描结果快照。 */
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

/** 数据集检查作业提交参数；偏差容限须由前端显式传给后端。 */
export interface SubmitValidationInput {
  readonly dataset_id: string;
  readonly rate_tol: number;
}

/** 提交数据集检查作业（显式传入数据集编号与时间步长/视频帧率偏差比例）。 */
export function submitValidation(input: AccountCall<SubmitValidationInput>): Promise<Job> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/jobs", {
      body: {
        type_name: "dataset_validation",
        parameters: {
          dataset_id: input.payload.dataset_id,
          rate_tol: input.payload.rate_tol,
        },
      },
      signal,
    }),
  );
}

/** 仅获取本次已发布的报告位置，文件内容由查看器按原文读取。 */
export function listValidationReports(
  input: AccountCall<operations["list_validation_reports"]["parameters"]["path"]>,
): Promise<string[]> {
  return requestData(input.signal, MODEL_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/models/datasets/{dataset_id}/validations/{job_id}/reports", {
      params: { path: input.payload },
      signal,
    }),
  );
}
