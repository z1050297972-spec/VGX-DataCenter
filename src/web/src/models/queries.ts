// 模型架构、数据准入矩阵与权重仓库 React Query 钩子（M2-B）。
// 所有缓存均按当前登录账号隔离；作业活跃期间开启智能轮询，并在终态或写操作成功后联动刷新缓存。
import { useCallback, useEffect, useRef, useState } from "react";
import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { getJob, type Job } from "../api/jobs";
import { isJobSucceeded } from "../jobs/InlineJobProgressBanner";
import { isJobTerminal } from "../jobs/progress";
import {
  autoReviewDatasetArchChecks,
  createModelArchitecture,
  createModelWeight,
  deleteModelArchitecture,
  ensureModelArchitectureDir,
  exportModelPassedManifest,
  getDatasetArchCheck,
  getDatasetModelSummary,
  getLatestModelWeightsScan,
  getLatestStandaloneWeightsScan,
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
  scanStandaloneModelWeights,
  setModelWeightStatus,
  submitDatasetArchChecks,
  updateModelArchitecture,
  updateModelSettings,
  updateModelWeight,
  type AdmissionMatrixQuery,
  type AdmissionMatrixResult,
  type AutoReviewInput,
  type AutoReviewResult,
  type CreateArchitectureInput,
  type CreateWeightInput,
  type DatasetArchCheck,
  type DatasetModelSummary,
  type DeleteModelArchitectureResult,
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
  type ScanStandaloneWeightsInput,
  type SetWeightStatusInput,
  type StandaloneWeightsScanQuery,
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
    enabled: enabled && !!identity.data,
    queryFn: ({ signal }) => listModelTemplates({ client, payload: undefined, signal }),
    staleTime: 5 * 60_000,
    gcTime: MODEL_GC_TIME_MS,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

/** 读取全局默认权重存储盘与基础目录配置。 */
export function useModelSettings(enabled = true): UseQueryResult<ModelSettings> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  return useQuery({
    queryKey: ["models", identity.data?.account_id, "settings"],
    enabled: enabled && !!identity.data,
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
    enabled: enabled && !!identity.data,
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
    enabled: enabled && archId !== null && !!identity.data,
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
    enabled: enabled && archId !== null && !!identity.data,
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
    enabled: enabled && archId !== null && Boolean(datasetId) && !!identity.data,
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
    enabled: enabled && Boolean(datasetId) && !!identity.data,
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
    enabled: enabled && !!identity.data,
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
    enabled: enabled && archId !== null && !!identity.data,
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
 * 读取指定存储盘与分类子目录下最近一次独立模型权重扫描作业与候选快照；
 * 作业活跃期间自动轮询，终态后刷新权重列表缓存。
 */
export function useLatestStandaloneWeightsScan(
  params: StandaloneWeightsScanQuery,
  enabled = true,
): UseQueryResult<LatestWeightsScan> {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const queryClient = useQueryClient();
  const rootName = params.storage_root_name?.trim() ?? "";
  const baseRelDir = params.base_rel_dir?.trim() ?? "";
  const query = useQuery({
    queryKey: [
      "models",
      identity.data?.account_id,
      "weights-scan-standalone-latest",
      rootName,
      baseRelDir,
    ],
    enabled: enabled && Boolean(rootName) && !!identity.data,
    queryFn: ({ signal }) =>
      getLatestStandaloneWeightsScan({
        client,
        payload: { storage_root_name: rootName, base_rel_dir: baseRelDir },
        signal,
      }),
    staleTime: 0,
    gcTime: MODEL_GC_TIME_MS,
    refetchInterval: (current) => {
      const job = current.state.data?.job;
      return job && !safeIsTerminal(job) ? MODEL_POLL_INTERVAL_MS : false;
    },
    retry: false,
    refetchOnWindowFocus: false,
  });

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
    // 归入 ["jobs", ...] 命名空间，确保点击内联「取消任务」失效 ["jobs"] 时立即重取最新状态。
    queryKey: ["jobs", "model-tracked", identity.data?.account_id, jobId],
    enabled: Boolean(jobId) && !!identity.data,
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
    if (!jobId) {
      settledRef.current = null;
      return;
    }
    if (!job || !terminal) return;
    if (settledRef.current === job.job_id) return;
    settledRef.current = job.job_id;
    onSettled?.(job);
  }, [jobId, job, terminal, onSettled]);

  return query;
}

/** 模型页面内嵌作业反馈状态：区分活跃进度、真正成功与失败/取消/中断终态。 */
export interface ModelJobFeedback {
  readonly bannerJob: Job | null;
  readonly failedSettledJob: Job | null;
  readonly isJobActive: boolean;
  readonly trackSubmittedJob: (job: Job) => void;
  readonly clearJobFeedback: () => void;
}

/**
 * 统一管理模型相关异步作业的实时进度横幅与非成功终态留存，防止将失败/取消误报为绿色成功。
 */
export function useModelJobFeedback(
  onSettled?: (job: Job, succeeded: boolean) => void,
  scopeKey: string | number | null = null,
): ModelJobFeedback {
  const [syncedScope, setSyncedScope] = useState<string | number | null>(scopeKey);
  const [trackedJobId, setTrackedJobId] = useState<string | null>(null);
  const [submittedJob, setSubmittedJob] = useState<Job | null>(null);
  const [failedSettledJob, setFailedSettledJob] = useState<Job | null>(null);
  if (syncedScope !== scopeKey) {
    setSyncedScope(scopeKey);
    setTrackedJobId(null);
    setSubmittedJob(null);
    setFailedSettledJob(null);
  }
  const onSettledRef = useRef(onSettled);
  useEffect(() => {
    onSettledRef.current = onSettled;
  }, [onSettled]);

  const handleSettled = useCallback((settled: Job) => {
    const succeeded = isJobSucceeded(settled);
    setTrackedJobId(null);
    setSubmittedJob(null);
    setFailedSettledJob(succeeded ? null : settled);
    onSettledRef.current?.(settled, succeeded);
  }, []);

  const trackedQuery = useTrackedModelJob(trackedJobId, handleSettled);

  const trackSubmittedJob = useCallback((job: Job) => {
    setFailedSettledJob(null);
    setTrackedJobId(job.job_id);
    setSubmittedJob(safeIsTerminal(job) ? null : job);
  }, []);

  const clearJobFeedback = useCallback(() => {
    setTrackedJobId(null);
    setSubmittedJob(null);
    setFailedSettledJob(null);
  }, []);

  const activeJob = trackedJobId ? (trackedQuery.data ?? submittedJob) : null;
  const bannerJob = activeJob ?? failedSettledJob;
  const isJobActive =
    Boolean(trackedJobId) && (!trackedQuery.data || !safeIsTerminal(trackedQuery.data));

  return {
    bannerJob,
    failedSettledJob,
    isJobActive,
    trackSubmittedJob,
    clearJobFeedback,
  };
}

/** 管理员保存全局默认权重存储盘与基础目录配置。 */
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

/** 管理员删除无关联权重的模型架构记录（绝不删除磁盘物理目录与权重文件）。 */
export function useDeleteModelArchitecture(): UseMutationResult<
  DeleteModelArchitectureResult,
  Error,
  number
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (archId) =>
      deleteModelArchitecture({
        client,
        archId,
        payload: undefined,
        signal: new AbortController().signal,
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["models"] });
      await queryClient.invalidateQueries({ queryKey: ["audit"] });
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
      await queryClient.invalidateQueries({ queryKey: ["scheduling"] });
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
      await queryClient.invalidateQueries({ queryKey: ["scheduling"] });
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 批量对已完成自动检测的「待人工审核」数据集执行智能初审。 */
export function useAutoReviewDatasetArchChecks(): UseMutationResult<
  AutoReviewResult,
  Error,
  { readonly archId: number; readonly payload: AutoReviewInput }
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ archId, payload }) =>
      autoReviewDatasetArchChecks({
        client,
        archId,
        payload,
        signal: new AbortController().signal,
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["models"] });
      await queryClient.invalidateQueries({ queryKey: ["audit"] });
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
      await queryClient.invalidateQueries({ queryKey: ["scheduling"] });
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}

/** 发起独立通用模型（不绑定准入架构）一级权重目录扫描作业。 */
export function useScanStandaloneModelWeights(): UseMutationResult<
  Job,
  Error,
  ScanStandaloneWeightsInput
> {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload) =>
      scanStandaloneModelWeights({
        client,
        payload,
        signal: new AbortController().signal,
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["jobs"] });
      await queryClient.invalidateQueries({ queryKey: ["scheduling"] });
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
    retry: false,
  });
}
