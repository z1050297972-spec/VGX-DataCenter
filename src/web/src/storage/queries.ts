// 存储根与权限查询及变更钩子（10）：统一按账号编号隔离缓存，变更后同步刷新双向权限与目标根视图。
import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";
import {
  addStorageScanIgnore,
  createStorageRoot,
  deleteStorageRoot,
  dismissStoragePathMigration,
  getStorageRootImpact,
  getStorageRootPermissions,
  getStorageRoots,
  listHostMounts,
  listStorageScanIgnores,
  probeStoragePath,
  removeStorageScanIgnore,
  STORAGE_GC_TIME_MS,
  STORAGE_STALE_TIME_MS,
  updateStorageRoot,
  updateStorageRootPermissions,
  type CreateScanIgnoreInput,
  type CreateStorageRootInput,
  type DeleteStorageRootResult,
  type HostMounts,
  type PendingPathMigration,
  type RootPermissions,
  type ScanIgnoreEntry,
  type ScanIgnores,
  type StorageProbeInput,
  type StorageProbeResult,
  type StorageRootImpact,
  type StorageRootMutationResult,
  type StorageRoots,
  type UpdateRootPermissionsInput,
  type UpdateStorageRootInput,
} from "../api/storage";
import {
  getAccountStoragePermissions,
  updateAccountStoragePermissions,
  type AccountStoragePermissions,
  type UpdateAccountStoragePermissionsInput,
} from "../api/accounts";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";

/** 为当前账号提供一次挂载检查和手动重新检查能力；可选 enabled 供弹窗按需加载。 */
export function useStorageRoots(enabled = true): UseQueryResult<StorageRoots> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["storage-roots", identity.data?.account_id],
    enabled: enabled && !!identity.data,
    queryFn: ({ signal }) => getStorageRoots({ client, payload: undefined, signal }),
    staleTime: STORAGE_STALE_TIME_MS,
    gcTime: STORAGE_GC_TIME_MS,
    retry: false,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

/** 管理员按需查询宿主机外部 ext4/nfs 挂载点列表。 */
export function useHostMounts(enabled: boolean): UseQueryResult<HostMounts> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["storage-host-mounts", identity.data?.account_id],
    enabled: enabled && identity.data?.role === "administrator",
    queryFn: ({ signal }) => listHostMounts({ client, payload: undefined, signal }),
    staleTime: 0,
    gcTime: 0,
    retry: false,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

/** 管理员编辑或解绑存储根前实时拉取影响评估（每次打开强制拉取最新快照，防止误判活跃作业）。 */
export function useStorageRootImpact(
  name: string | null,
  sessionId = 0,
  enabled = true,
): UseQueryResult<StorageRootImpact> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["storage-root-impact", identity.data?.account_id, name, sessionId],
    enabled: enabled && Boolean(name) && identity.data?.role === "administrator",
    queryFn: ({ signal }) =>
      getStorageRootImpact({ client, name: name ?? "", payload: undefined, signal }),
    staleTime: 0,
    gcTime: 0,
    retry: false,
    refetchOnMount: "always",
    refetchInterval: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

/** 管理员按盘视角读取指定存储根下的全体账号权限。 */
export function useStorageRootPermissions(name: string | null): UseQueryResult<RootPermissions> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["storage-root-permissions", identity.data?.account_id, name],
    enabled: Boolean(name) && identity.data?.role === "administrator",
    queryFn: ({ signal }) =>
      getStorageRootPermissions({ client, name: name ?? "", payload: undefined, signal }),
    staleTime: 0,
    gcTime: 0,
    retry: false,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

/** 管理员读取指定存储根的动态扫描忽略项列表。 */
export function useStorageScanIgnores(name: string | null): UseQueryResult<ScanIgnores> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["storage-scan-ignores", identity.data?.account_id, name],
    enabled: Boolean(name) && identity.data?.role === "administrator",
    queryFn: ({ signal }) =>
      listStorageScanIgnores({ client, name: name ?? "", payload: undefined, signal }),
    staleTime: 0,
    gcTime: 0,
    retry: false,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

/** 管理员按人视角读取指定账号对全部动态存储根的访问权限。 */
export function useAccountStoragePermissions(
  accountId: string | null,
): UseQueryResult<AccountStoragePermissions> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["account-storage-permissions", identity.data?.account_id, accountId],
    enabled: Boolean(accountId) && identity.data?.role === "administrator",
    queryFn: ({ signal }) =>
      getAccountStoragePermissions({
        client,
        accountId: accountId ?? "",
        payload: undefined,
        signal,
      }),
    staleTime: 0,
    gcTime: 0,
    retry: false,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

/** 管理员执行 5 项挂载路径探针。 */
export function useProbeStoragePath(): UseMutationResult<
  StorageProbeResult,
  Error,
  StorageProbeInput
> {
  const client = useAccountClient();
  return useMutation({
    mutationFn: (payload) =>
      probeStoragePath({ client, payload, signal: new AbortController().signal }),
  });
}

function invalidateStorageLinkedCaches(queryClient: ReturnType<typeof useQueryClient>): void {
  void queryClient.invalidateQueries({ queryKey: ["datasets"] });
  void queryClient.invalidateQueries({ queryKey: ["models"] });
  void queryClient.invalidateQueries({ queryKey: ["jobs", "list"] });
}

/** 管理员新增存储根并刷新存储根、宿主机挂载与双向权限缓存。 */
export function useCreateStorageRoot(): UseMutationResult<
  StorageRootMutationResult,
  Error,
  CreateStorageRootInput
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload) =>
      createStorageRoot({ client, payload, signal: new AbortController().signal }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["storage-roots"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-host-mounts"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-root-permissions"] });
      void queryClient.invalidateQueries({ queryKey: ["account-storage-permissions"] });
      invalidateStorageLinkedCaches(queryClient);
    },
  });
}

/** 管理员更新存储根配置并刷新关联缓存。 */
export function useUpdateStorageRoot(): UseMutationResult<
  StorageRootMutationResult,
  Error,
  { name: string; payload: UpdateStorageRootInput }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ name, payload }) =>
      updateStorageRoot({ client, name, payload, signal: new AbortController().signal }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["storage-roots"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-host-mounts"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-root-impact"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-root-permissions"] });
      void queryClient.invalidateQueries({ queryKey: ["account-storage-permissions"] });
      invalidateStorageLinkedCaches(queryClient);
    },
  });
}

/** 管理员解绑存储根（不删磁盘文件）并刷新关联缓存。 */
export function useDeleteStorageRoot(): UseMutationResult<
  DeleteStorageRootResult,
  Error,
  { name: string; confirmName: string }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ name, confirmName }) =>
      deleteStorageRoot({
        client,
        name,
        confirmName,
        payload: undefined,
        signal: new AbortController().signal,
      }),
    onSuccess: (_result, variables) => {
      // 先移除已解绑根的 impact 缓存，避免弹窗卸载前失效重拉触发 404 Not Found。
      queryClient.removeQueries({
        predicate: (query) =>
          query.queryKey[0] === "storage-root-impact" && query.queryKey[2] === variables.name,
      });
      void queryClient.invalidateQueries({ queryKey: ["storage-roots"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-host-mounts"] });
      void queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === "storage-root-impact" && query.queryKey[2] !== variables.name,
      });
      void queryClient.invalidateQueries({ queryKey: ["storage-root-permissions"] });
      void queryClient.invalidateQueries({ queryKey: ["account-storage-permissions"] });
      invalidateStorageLinkedCaches(queryClient);
    },
  });
}

/** 管理员按盘批量保存成员权限，同步刷新存储根与账号双视角缓存。 */
export function useUpdateStorageRootPermissions(): UseMutationResult<
  RootPermissions,
  Error,
  { name: string; payload: UpdateRootPermissionsInput }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ name, payload }) =>
      updateStorageRootPermissions({ client, name, payload, signal: new AbortController().signal }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["storage-root-permissions"] });
      void queryClient.invalidateQueries({ queryKey: ["account-storage-permissions"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-roots"] });
      invalidateStorageLinkedCaches(queryClient);
    },
  });
}

/** 管理员按人批量保存存储根权限，同步刷新账号与存储根双视角缓存。 */
export function useUpdateAccountStoragePermissions(): UseMutationResult<
  AccountStoragePermissions,
  Error,
  { accountId: string; payload: UpdateAccountStoragePermissionsInput }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ accountId, payload }) =>
      updateAccountStoragePermissions({
        client,
        accountId,
        payload,
        signal: new AbortController().signal,
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["account-storage-permissions"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-root-permissions"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-roots"] });
      invalidateStorageLinkedCaches(queryClient);
    },
  });
}

/** 管理员新增存储根动态扫描忽略路径并刷新忽略列表与存储根计数。 */
export function useAddStorageScanIgnore(): UseMutationResult<
  ScanIgnoreEntry,
  Error,
  { name: string; payload: CreateScanIgnoreInput }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ name, payload }) =>
      addStorageScanIgnore({ client, name, payload, signal: new AbortController().signal }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["storage-scan-ignores"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-roots"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-root-impact"] });
    },
  });
}

/** 管理员删除存储根动态扫描忽略路径并刷新忽略列表与存储根计数。 */
export function useRemoveStorageScanIgnore(): UseMutationResult<
  void,
  Error,
  { name: string; ignoreId: number }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ name, ignoreId }) =>
      removeStorageScanIgnore({
        client,
        name,
        ignoreId,
        payload: undefined,
        signal: new AbortController().signal,
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["storage-scan-ignores"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-roots"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-root-impact"] });
    },
  });
}

/** 管理员关闭待处理路径迁移提醒并刷新存储根列表。 */
export function useDismissStoragePathMigration(): UseMutationResult<
  PendingPathMigration,
  Error,
  string
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (name) =>
      dismissStoragePathMigration({
        client,
        name,
        payload: undefined,
        signal: new AbortController().signal,
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["storage-roots"] });
      void queryClient.invalidateQueries({ queryKey: ["storage-root-impact"] });
    },
  });
}
