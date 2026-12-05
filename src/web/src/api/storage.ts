// 存储根 HTTP 边界（10）：只用生成类型和账号客户端，不从浏览器探测数据目录。
import type { AccountCall } from "./accounts";
import type { components } from "./schema";
import { boundedRequest, requestData } from "./_request";
import { toFailureView } from "./problems";

/** 全部可见登记根的状态摘要；数组顺序由后端配置决定。 */
export type StorageRoots = components["schemas"]["StorageRootsResponse"];
/** 单根摘要，原因保持后端枚举，禁止从错误文本猜测。 */
export type StorageRoot = components["schemas"]["StorageRootResponse"];
/** 成员对单个存储根的访问权限枚举。 */
export type StoragePermission = components["schemas"]["StoragePermission"];
/** 存储根业务用途分类。 */
export type StorageUsageKind = components["schemas"]["StorageUsageKind"];
/** 宿主机单个外部挂载点摘要。 */
export type HostMount = components["schemas"]["HostMountResponse"];
/** 宿主机外部挂载点列表。 */
export type HostMounts = components["schemas"]["HostMountsResponse"];
/** 5 项挂载路径探针请求体。 */
export type StorageProbeInput = components["schemas"]["StorageProbeRequest"];
/** 5 项挂载路径探针结果。 */
export type StorageProbeResult = components["schemas"]["StorageProbeResponse"];
/** 探针单条检查项。 */
export type ProbeCheckItem = components["schemas"]["ProbeCheckItemResponse"];
/** 探针单条检查状态。 */
export type ProbeItemStatus = components["schemas"]["ProbeItemStatus"];
/** 编辑/解绑存储根前的影响评估。 */
export type StorageRootImpact = components["schemas"]["StorageRootImpactResponse"];
/** 管理员新增存储根请求体。 */
export type CreateStorageRootInput = components["schemas"]["CreateStorageRootRequest"];
/** 管理员更新存储根请求体。 */
export type UpdateStorageRootInput = components["schemas"]["UpdateStorageRootRequest"];
/** 新增或更新存储根提交结果（含触发的重扫作业编号）。 */
export type StorageRootMutationResult = components["schemas"]["StorageRootMutationResponse"];
/** 解绑存储根响应结果。 */
export type DeleteStorageRootResult = components["schemas"]["DeleteStorageRootResponse"];
/** 按存储根视角的单账号权限条目。 */
export type RootPermissionEntry = components["schemas"]["RootPermissionEntryResponse"];
/** 按存储根视角的全量账号权限响应。 */
export type RootPermissions = components["schemas"]["RootPermissionsResponse"];
/** 按存储根批量更新成员权限请求体。 */
export type UpdateRootPermissionsInput = components["schemas"]["UpdateRootPermissionsRequest"];
/** 单条动态扫描忽略路径条目。 */
export type ScanIgnoreEntry = components["schemas"]["ScanIgnoreEntryResponse"];
/** 存储根动态扫描忽略列表。 */
export type ScanIgnores = components["schemas"]["ScanIgnoresResponse"];
/** 新增扫描忽略请求体。 */
export type CreateScanIgnoreInput = components["schemas"]["CreateScanIgnoreRequest"];
/** 路径迁移提醒状态响应。 */
export type PendingPathMigration = components["schemas"]["PendingPathMigrationResponse"];

/** 按存储根名称定位的管理员请求上下文。 */
export interface NamedStorageRootCall<T = undefined> extends AccountCall<T> {
  /** 存储根稳定名称。 */
  name: StorageRoot["name"];
}

/** 解绑存储根请求上下文，包含防误删的根名确认参数。 */
export interface DeleteStorageRootCall extends NamedStorageRootCall {
  /** 管理员手动输入的存储根名称，供后端二次核验。 */
  confirmName: string;
}

/** 删除单条扫描忽略项的请求上下文。 */
export interface ScanIgnoreDeleteCall extends NamedStorageRootCall {
  /** 扫描忽略条目主键编号。 */
  ignoreId: ScanIgnoreEntry["ignore_id"];
}

/** 存储根离线原因中文文案；类型受 OfflineReason 约束，测试期与 openapi.json 的 x-display-labels 对账。 */
export const OFFLINE_REASON_LABELS: Record<NonNullable<StorageRoot["reason"]>, string> = {
  not_mounted: "没挂载",
  source_mismatch: "挂错了盘",
  timeout: "超时",
};
/** 存储根业务用途中文标签。 */
export const STORAGE_USAGE_KIND_LABELS: Record<StorageUsageKind, string> = {
  dataset: "数据集",
  model_weights: "模型权重",
  mixed: "混合",
};
/** 存储根成员权限中文标签。 */
export const STORAGE_PERMISSION_LABELS: Record<StoragePermission, string> = {
  none: "禁止访问",
  read: "只读",
  read_write: "读写",
};
/** 挂载方式中文标签。 */
export const STORAGE_MOUNT_KIND_LABELS: Record<StorageRoot["mount_kind"], string> = {
  ext4: "ext4",
  nfs: "NFS",
  local: "本地目录",
};
/** 本地挂载表与管理接口的 HTTP 预算为十秒；与 worker 的可配置访问预算相互独立。 */
export const STORAGE_REQUEST_TIMEOUT_MS = 10_000;
/** 存储根状态缓存 15 秒，单位毫秒，避免切页反复扫描挂载表。 */
export const STORAGE_STALE_TIME_MS = 15_000;
/** 内存缓存保留 5 分钟，登出/401 时由 queryClient.clear() 统一释放。 */
export const STORAGE_GC_TIME_MS = 5 * 60 * 1000;

/**
 * 判断当前登录账号是否被允许向指定存储根写入。
 * 兼容早期仅提供 writable 的轻量响应样本：未提供 effective_permission 时回退按 writable 判断，
 * 已提供时必须同时满足存储根可写且当前账号具备 read_write 权限。
 */
export function canWriteToStorageRoot(root: {
  readonly writable: boolean;
  readonly effective_permission?: StoragePermission;
}): boolean {
  return (
    root.writable &&
    (root.effective_permission === undefined || root.effective_permission === "read_write")
  );
}

/** 请求一次现场存储根挂载检查；成员仅得到有权访问的存储根及有效权限。 */
export function getStorageRoots(_input: AccountCall): Promise<StorageRoots> {
  return requestData(_input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    _input.client.GET("/api/storage-roots", { signal }),
  );
}

/** 管理员列出宿主机全部外部 ext4/nfs/nfs4 挂载点及已登记状态。 */
export function listHostMounts(input: AccountCall): Promise<HostMounts> {
  return requestData(input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/storage-roots/host-mounts", { signal }),
  );
}

/** 管理员执行 5 项只读挂载路径检测（服务端带 5 秒超时保护，绝不写磁盘）。 */
export function probeStoragePath(
  input: AccountCall<StorageProbeInput>,
): Promise<StorageProbeResult> {
  return requestData(input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/storage-roots/probe", { body: input.payload, signal }),
  );
}

/** 管理员获取编辑或解绑存储根前的实时影响评估与挂载身份指纹。 */
export function getStorageRootImpact(input: NamedStorageRootCall): Promise<StorageRootImpact> {
  return requestData(input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/storage-roots/{name}/impact", {
      params: { path: { name: input.name } },
      signal,
    }),
  );
}

/** 管理员新增动态存储根、初始化成员权限并自动触发重扫。 */
export function createStorageRoot(
  input: AccountCall<CreateStorageRootInput>,
): Promise<StorageRootMutationResult> {
  return requestData(input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/storage-roots", { body: input.payload, signal }),
  );
}

/** 管理员编辑动态存储根配置（高危操作需携带 confirm_root_name）。 */
export function updateStorageRoot(
  input: NamedStorageRootCall<UpdateStorageRootInput>,
): Promise<StorageRootMutationResult> {
  return requestData(input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.PATCH("/api/storage-roots/{name}", {
      params: { path: { name: input.name } },
      body: input.payload,
      signal,
    }),
  );
}

/** 管理员解绑动态存储根（仅解绑平台登记，绝不删除磁盘真实文件）。 */
export function deleteStorageRoot(input: DeleteStorageRootCall): Promise<DeleteStorageRootResult> {
  return requestData(input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.DELETE("/api/storage-roots/{name}", {
      params: { path: { name: input.name }, query: { confirm_name: input.confirmName } },
      signal,
    }),
  );
}

/** 管理员按存储根视角读取全部账号的访问权限配置。 */
export function getStorageRootPermissions(input: NamedStorageRootCall): Promise<RootPermissions> {
  return requestData(input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/storage-roots/{name}/permissions", {
      params: { path: { name: input.name } },
      signal,
    }),
  );
}

/** 管理员按存储根批量更新成员访问权限。 */
export function updateStorageRootPermissions(
  input: NamedStorageRootCall<UpdateRootPermissionsInput>,
): Promise<RootPermissions> {
  return requestData(input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.PUT("/api/storage-roots/{name}/permissions", {
      params: { path: { name: input.name } },
      body: input.payload,
      signal,
    }),
  );
}

/** 管理员读取指定存储根的动态扫描忽略相对路径列表。 */
export function listStorageScanIgnores(input: NamedStorageRootCall): Promise<ScanIgnores> {
  return requestData(input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.GET("/api/storage-roots/{name}/scan-ignores", {
      params: { path: { name: input.name } },
      signal,
    }),
  );
}

/** 管理员新增一条动态扫描忽略相对路径。 */
export function addStorageScanIgnore(
  input: NamedStorageRootCall<CreateScanIgnoreInput>,
): Promise<ScanIgnoreEntry> {
  return requestData(input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/storage-roots/{name}/scan-ignores", {
      params: { path: { name: input.name } },
      body: input.payload,
      signal,
    }),
  );
}

/** 管理员删除指定存储根的一条扫描忽略项（204 无响应体）。 */
export function removeStorageScanIgnore(input: ScanIgnoreDeleteCall): Promise<void> {
  return boundedRequest(input.signal, STORAGE_REQUEST_TIMEOUT_MS, async (signal) => {
    const result = await input.client.DELETE("/api/storage-roots/{name}/scan-ignores/{ignore_id}", {
      params: { path: { name: input.name, ignore_id: input.ignoreId } },
      signal,
    });
    if (result.response.status !== 204) throw new Error("请求失败", { cause: toFailureView(null) });
  });
}

/** 管理员关闭指定存储根的待处理路径迁移提醒。 */
export function dismissStoragePathMigration(
  input: NamedStorageRootCall,
): Promise<PendingPathMigration> {
  return requestData(input.signal, STORAGE_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/storage-roots/{name}/path-migration/dismiss", {
      params: { path: { name: input.name } },
      signal,
    }),
  );
}
