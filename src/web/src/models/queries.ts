// 模型架构、数据准入矩阵与权重仓库 React Query 钩子（M2-B）。
// 所有缓存均按当前登录账号隔离；作业活跃期间开启智能轮询，并在终态或写操作成功后联动刷新缓存。
import { useEffect, useRef } from "react";
import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { getJob, type Job } from "../api/jobs";
import { isJobTerminal } from "../jobs/progress";
import {
  createModelArchitecture,
  createModelWeight,
  ensureModelArchitectureDir,
  exportModelPassedManifest,
  getDatasetArchCheck,
  getDatasetModelSummary,
  getLatestModelWeightsScan,
  getModelAdmissionMatrix,
  getModelArchitecture,
  getModelSettings,
  listModelArchitectures,
  listModelTemplates,
  listModelWeights,
  MODEL_GC_TIME_MS,
  MODEL_POLL_INTERVAL_MS,
  MODEL_STALE_TIME_MS,
  reactivateModelArchitecture,
  retireModelArchitecture,
  saveDatasetArchReview,
  saveModelPassedManifest,
  scanModelArchitectureWeights,
  setModelWeightStatus,
  submitDatasetArchChecks,
  updateModelArchitecture,
  updateModelSettings,
  updateModelWeight,
  type AdmissionMatrixQuery,
  type AdmissionMatrixResult,
  type CreateArchitectureInput,
  type CreateWeightInput,
  type DatasetArchCheck,
  type DatasetModelSummary,
  type ExportManifestQuery,
  type LatestWeightsScan,
  type ModelArchitecture,
  type ModelArchitecturesResponse,
  type ModelSettings,
  type ModelTemplatesResponse,
  type ModelWeight,
  type ModelWeightList,
  type ModelWeightQuery,
  type PassedManifestExport,
  type RunArchChecksInput,
  type SaveManifestInput,
  type SaveManualReviewInput,
  type SavedManifestResult,
  type ScanModelWeightsInput,
  type SetWeightStatusInput,
  type UpdateArchitectureInput,
  type UpdateModelSettingsInput,
  type UpdateWeightInput,
} from "../api/models";

function safeIsTerminal(job: Job | null | undefined): boolean {
  if (!job) return true;
  try {
    return isJobTerminal(job);
  } catch {
    return job.state === "completed" || job.state === "cancelled" || job.state === "interrupted";
  }
}

/** 读取内置模型架构预设模板（只读常量数据，长新鲜期减少重复请求）。 */
export function useModelTemplates(enabled = true): UseQueryResult<ModelTemplatesResponse> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["models", identity.data?.account_id, "templates"],
    enabled: enabled && !!identity.data && !identity.data.must_change_password,
    queryFn: ({ signal }) => listModelTemplates({ client, payload: undefined, signal }),
    staleTime: 5 * 60_000,
    gcTime: MODEL_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

/** 读取全局默认权重存储根与基础目录配置。 */
export function useModelSettings(enabled = true): UseQueryResult<ModelSettings> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["models", identity.data?.account_id, "settings"],
    enabled: enabled && !!identity.data && !identity.data.must_change_password,
    queryFn: ({ signal }) => getModelSettings({ client, payload: undefined, signal }),
    staleTime: MODEL_STALE_TIME_MS,
    gcTime: MODEL_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

/** 读取模型架构列表（可选包含已停用架构）。 */
export function useModelArchitectures(
  includeRetired = false,
  enabled = true,
): UseQueryResult<ModelArchitecturesResponse> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["models", identity.data?.account_id, "architectures", includeRetired],
    enabled: enabled && !!identity.data && !identity.data.must_change_password,
    queryFn: ({ signal }) =>
      listModelArchitectures({ client, payload: { includeRetired }, signal }),
    staleTime: MODEL_STALE_TIME_MS,
    gcTime: MODEL_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

/** 读取单个模型架构详情（供跨页面抽屉补齐 L3 人工清单定义）。 */
export function useModelArchitecture(
  archId: number | null,
  enabled = true,
): UseQueryResult<ModelArchitecture> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["models", identity.data?.account_id, "architecture", archId],
    enabled: enabled && archId !== null && !!identity.data && !identity.data.must_change_password,
    queryFn: ({ signal }) =>
      getModelArchitecture({ client, archId: archId ?? 0, payload: undefined, signal }),
    staleTime: MODEL_STALE_TIME_MS,
    gcTime: MODEL_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

/** 读取某架构下的可见数据集准入矩阵；当外部传入 polling=true 时按周期刷新。 */
export function useModelAdmissionMatrix(
  archId: number | null,
  filters: AdmissionMatrixQuery,
  enabled = true,
  polling = false,
): UseQueryResult<AdmissionMatrixResult> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["models", identity.data?.account_id, "admission-matrix", archId, filters],
    enabled: enabled && archId !== null && !!identity.data && !identity.data.must_change_password,
    queryFn: ({ signal }) =>
      getModelAdmissionMatrix({ client, archId: archId ?? 0, payload: filters, signal }),
    staleTime: MODEL_STALE_TIME_MS,
    gcTime: MODEL_GC_TIME_MS,
    refetchInterval: polling ? MODEL_POLL_INTERVAL_MS : false,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

/** 读取单数据集单架构完整核验与人工审核详情。 */
export function useDatasetArchCheck(
  archId: number | null,
  datasetId: string | null,
  enabled = true,
): UseQueryResult<DatasetArchCheck> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["models", identity.data?.account_id, "check", archId, datasetId],
    enabled:
      enabled &&
      archId !== null &&
      Boolean(datasetId) &&
      !!identity.data &&
      !identity.data.must_change_password,
    queryFn: ({ signal }) =>
      getDatasetArchCheck({
        client,
        archId: archId ?? 0,
        datasetId: datasetId ?? "",
        payload: undefined,
        signal,
      }),
    staleTime: 0,
    gcTime: MODEL_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

/** 读取单数据集的跨架构准入结论与关联权重摘要（数据集详情页嵌入卡片使用）。 */
export function useDatasetModelSummary(
  datasetId: string | null,
  enabled = true,
): UseQueryResult<DatasetModelSummary> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["models", identity.data?.account_id, "dataset-summary", datasetId],
    enabled:
      enabled && Boolean(datasetId) && !!identity.data && !identity.data.must_change_password,
    queryFn: ({ signal }) => getDatasetModelSummary({ client, payload: datasetId ?? "", signal }),
    staleTime: MODEL_STALE_TIME_MS,
    gcTime: MODEL_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

/** 列出当前账号可见的模型权重台账与汇总指标。 */
export function useModelWeights(
  filters: ModelWeightQuery,
  enabled = true,
): UseQueryResult<ModelWeightList> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["models", identity.data?.account_id, "weights", filters],
    enabled: enabled && !!identity.data && !identity.data.must_change_password,
    queryFn: ({ signal }) => listModelWeights({ client, payload: filters, signal }),
    staleTime: MODEL_STALE_TIME_MS,
    gcTime: MODEL_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

/**
 * 读取指定架构最近一次权重一级目录扫描作业与候选快照；
 * 当作业处于排队/运行中自动开启轮询，进入终态后立即停止并刷新权重与架构缓存。
 */
export function useLatestWeightsScan(
  archId: number | null,
  enabled = true,
): UseQueryResult<LatestWeightsScan> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: ["models", identity.data?.account_id, "weights-scan-latest", archId],
    enabled: enabled && archId !== null && !!identity.data && !identity.data.must_change_password,
    queryFn: ({ signal }) =>
      getLatestModelWeightsScan({ client, archId: archId ?? 0, payload: undefined, signal }),
    staleTime: 0,
    gcTime: MODEL_GC_TIME_MS,
    refetchInterval: (current) => {
      const job = current.state.data?.job;
      return job && !safeIsTerminal(job) ? MODEL_POLL_INTERVAL_MS : false;
    },
    retry: false,
    refetchOnWindowFocus: false,
  });

  // 仅在扫描作业首次观察到进入终态时触发关联缓存失效，防止死循环请求。
  const settledJobIdRef = useRef<string | null>(null);
  const job = query.data?.job;
  const terminal = safeIsTerminal(job);
  useEffect(() => {
    if (!job || !terminal) return;
    if (settledJobIdRef.current === job.job_id) return;
    settledJobIdRef.current = job.job_id;
    void queryClient.invalidateQueries({
      queryKey: ["models", identity.data?.account_id, "weights"],
    });
    void queryClient.invalidateQueries({
      queryKey: ["models", identity.data?.account_id, "architectures"],
    });
  }, [job, terminal, queryClient, identity.data?.account_id]);

  return query;
}

/**
 * 追踪一个由模型页面提交的异步作业（如补建目录或批量准入检测），
 * 运行期间自动轮询，抵达终态后回调刷新相关模型缓存。
 */
export function useTrackedModelJob(
  jobId: string | null,
  onSettled?: (job: Job) => void,
): UseQueryResult<Job> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const settledRef = useRef<string | null>(null);
  const query = useQuery({
    queryKey: ["models", identity.data?.account_id, "tracked-job", jobId],
    enabled: Boolean(jobId) && !!identity.data && !identity.data.must_change_password,
    queryFn: ({ signal }) => getJob({ client, jobId: jobId ?? "", payload: undefined, signal }),
    staleTime: 0,
    gcTime: MODEL_GC_TIME_MS,
    refetchInterval: (current) =>
      current.state.data && safeIsTerminal(current.state.data) ? false : MODEL_POLL_INTERVAL_MS,
    retry: false,
    refetchOnWindowFocus: false,
  });

  const job = query.data;
  const terminal = safeIsTerminal(job);
  useEffect(() => {
    if (!job || !terminal) return;
    if (settledRef.current === job.job_id) return;
    settledRef.current = job.job_id;
    onSettled?.(job);
  }, [job, terminal, onSettled]);

  return query;
}

/** 管理员保存全局默认权重存储根与基础目录配置。 */
export function useUpdateModelSettings(): UseMutationResult<
  ModelSettings,
  Error,
  UpdateModelSettingsInput
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload) =>
      updateModelSettings({ client, payload, signal: new AbortController().signal }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 管理员新建模型架构。 */
export function useCreateModelArchitecture(): UseMutationResult<
  ModelArchitecture,
  Error,
  CreateArchitectureInput
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload) =>
      createModelArchitecture({ client, payload, signal: new AbortController().signal }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 管理员编辑模型架构与准入规则。 */
export function useUpdateModelArchitecture(): UseMutationResult<
  ModelArchitecture,
  Error,
  { readonly archId: number; readonly payload: UpdateArchitectureInput }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ archId, payload }) =>
      updateModelArchitecture({ client, archId, payload, signal: new AbortController().signal }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 管理员停用模型架构（不删除物理目录）。 */
export function useRetireModelArchitecture(): UseMutationResult<ModelArchitecture, Error, number> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (archId) =>
      retireModelArchitecture({
        client,
        archId,
        payload: undefined,
        signal: new AbortController().signal,
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 管理员恢复已停用的模型架构。 */
export function useReactivateModelArchitecture(): UseMutationResult<
  ModelArchitecture,
  Error,
  number
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (archId) =>
      reactivateModelArchitecture({
        client,
        archId,
        payload: undefined,
        signal: new AbortController().signal,
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 提交模型架构物理目录补建作业。 */
export function useEnsureModelArchitectureDir(): UseMutationResult<Job, Error, number> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (archId) =>
      ensureModelArchitectureDir({
        client,
        archId,
        payload: undefined,
        signal: new AbortController().signal,
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["jobs"] });
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 提交数据集准入检测作业（快速抽样或深度全检）。 */
export function useSubmitDatasetArchChecks(): UseMutationResult<
  Job,
  Error,
  { readonly archId: number; readonly payload: RunArchChecksInput }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ archId, payload }) =>
      submitDatasetArchChecks({ client, archId, payload, signal: new AbortController().signal }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["jobs"] });
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 保存单数据集人工复核清单与放行结论。 */
export function useSaveDatasetArchReview(): UseMutationResult<
  DatasetArchCheck,
  Error,
  { readonly archId: number; readonly datasetId: string; readonly payload: SaveManualReviewInput }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ archId, datasetId, payload }) =>
      saveDatasetArchReview({
        client,
        archId,
        datasetId,
        payload,
        signal: new AbortController().signal,
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 按需导出 ACL 过滤通过子集清单 JSON。 */
export function useExportModelPassedManifest(): UseMutationResult<
  PassedManifestExport,
  Error,
  { readonly archId: number; readonly query: ExportManifestQuery }
> {
  const client = useAccountClient();
  return useMutation({
    mutationFn: ({ archId, query }) =>
      exportModelPassedManifest({
        client,
        archId,
        payload: query,
        signal: new AbortController().signal,
      }),
    retry: false,
  });
}

/** 将 ACL 过滤通过子集清单原子保存至服务器受控目录，返回可直接送往 L4 工具的绝对路径。 */
export function useSaveModelPassedManifest(): UseMutationResult<
  SavedManifestResult,
  Error,
  { readonly archId: number; readonly payload: SaveManifestInput }
> {
  const client = useAccountClient();
  return useMutation({
    mutationFn: ({ archId, payload }) =>
      saveModelPassedManifest({
        client,
        archId,
        payload,
        signal: new AbortController().signal,
      }),
    retry: false,
  });
}

/** 手动登记或占位模型权重。 */
export function useCreateModelWeight(): UseMutationResult<ModelWeight, Error, CreateWeightInput> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload) =>
      createModelWeight({ client, payload, signal: new AbortController().signal }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 编辑模型权重元数据。 */
export function useUpdateModelWeight(): UseMutationResult<
  ModelWeight,
  Error,
  { readonly weightId: number; readonly payload: UpdateWeightInput }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ weightId, payload }) =>
      updateModelWeight({ client, weightId, payload, signal: new AbortController().signal }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 切换权重归档/停用/恢复状态（不删除磁盘文件）。 */
export function useSetModelWeightStatus(): UseMutationResult<
  ModelWeight,
  Error,
  { readonly weightId: number; readonly payload: SetWeightStatusInput }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ weightId, payload }) =>
      setModelWeightStatus({ client, weightId, payload, signal: new AbortController().signal }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 发起模型架构权重一级目录扫描作业。 */
export function useScanModelWeights(): UseMutationResult<
  Job,
  Error,
  { readonly archId: number; readonly payload: ScanModelWeightsInput }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ archId, payload }) =>
      scanModelArchitectureWeights({
        client,
        archId,
        payload,
        signal: new AbortController().signal,
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["jobs"] });
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}
