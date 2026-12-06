// M1-08 表单流程状态；不复制 HTTP 字段或在浏览器内决定计划步骤。
import type {
  ConfirmCreationInput,
  CreationOptions,
  CreationPreview,
  DatasetPreviewInput,
  LinkPreviewInput,
  QueuedNavigationJob,
} from "../api/datasetCreation";
import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { isJobTerminal as terminal } from "../jobs/progress";
import { useJobAction } from "../jobs/_actions";
import {
  getJob,
  listJobs,
  JOB_POLL_INTERVAL_MS,
  JOB_GC_TIME_MS,
  JOB_STALE_TIME_MS,
} from "../api/jobs";
import {
  getCreationOptions,
  getCreationPreview,
  submitLinkPreview,
  submitDatasetPreview,
  confirmCreation,
  type FormatSelection,
} from "../api/datasetCreation";
import { toFailureView } from "../api/problems";
import type { Job } from "../api/jobs";
import type { RequestFailureView } from "../api/problems";
import { useDatasetWriteRefresh } from "./useDatasetWriteRefresh";

/** 可分享定位只保存编号，目标路径和未提交表单只在内存中。 */
export interface CreationSearch {
  /** 采集任务模式；省略时沿用普通新增。 */
  mode?: "collection";
  /** 可选现有数据集永久编号，只用于建链表单预选；不是任意导航路径。 */
  dataset_id?: string;
  /** 可选成功预览编号文本；刷新后读取保存结果，禁止 Number 转换。 */
  preview_job_id?: CreationPreview["preview_job_id"];
  /** Router 输入非法时显示可修正提示，不回显坏输入或发请求。 */
  invalidCreationSearch?: true;
}

/**
 * 校验真实 Router 解码后的创建页面查询参数。
 * @param _input - Router search 原值，数字样式可能已经是 number，不能转为文本蒙混通过。
 * @returns 规范文本编号与预选项；非法值只返回 invalidCreationSearch=true。
 * @throws 无；坏 URL 留在表单提示，不使根路由崩溃。
 * @sideEffects 无；不解析 URLSearchParams、不写浏览器存储。
 * @timeSemantics 同步纯转换，不发请求。
 */
export function validateCreationSearch(_input: Record<string, unknown>): CreationSearch {
  const dataset = _input.dataset_id;
  const mode = _input.mode;
  const preview = _input.preview_job_id;
  if (
    !validDatasetId(dataset) ||
    (preview !== undefined && !decimalId(preview)) ||
    (mode !== undefined && mode !== "collection")
  )
    return { invalidCreationSearch: true };
  return {
    mode: mode === "collection" ? mode : undefined,
    dataset_id: typeof dataset === "string" ? dataset : undefined,
    preview_job_id: typeof preview === "string" ? preview : undefined,
  };
}

/** 页面局部阶段；服务端响应仍使用生成类型。 */
export type CreationStage = "editing" | "previewing" | "reviewing" | "submitting" | "submitted";

/** 两个页面复用的流程结果，不把失败伪装成空预览。 */
export interface CreationFlow {
  /** 当前阶段，editing 可填参数，reviewing 才能确认，pending 阶段禁用重复提交。 */
  stage: CreationStage;
  /** 格式/来源登记候选；尚未取到为 undefined，表单不可提交。 */
  options: CreationOptions | undefined;
  /** 成功并与当前表单参数一致的预览；修改任一参数立刻清空，强制重新预览。 */
  preview: CreationPreview | undefined;
  /** 当前预览作业；终态后停止轮询，不将已有结果复用于新参数。 */
  previewJob: Job | undefined;
  /** 本次提交是否启用了预览无冲突自动生效。 */
  autoApplied: boolean;
  /** 自动生效模式下已进入结果态（预览成功且未撤销）。 */
  autoApplyActive: boolean;
  /** 自动生效触发的后台 nav_write_apply 作业（若已入队且可查到）。 */
  autoWriteJob: Job | undefined;
  /** 正在查询自动写入后继作业。 */
  autoWriteLoading: boolean;
  /** 排队提醒，空表示当前快照没有同数据集排队写作业。 */
  queuedJobs: QueuedNavigationJob[];
  /** 服务端预览返回的入口候选；首次预览前为空。 */
  formatEntryOptions: FormatSelection[];
  /** 当前统一诊断；冲突保留对象、实际、期望、后果与下一步。 */
  failure: RequestFailureView | undefined;
  /** 提交任一种预览，参数类型由当前页面区分。 */
  previewParameters: (parameters: LinkPreviewInput | DatasetPreviewInput) => void;
  /** 确认当前预览；仅传预览编号和用户已确认的排队编号。 */
  confirm: (parameters: ConfirmCreationInput) => void;
  /** 修改表单或冲突后退回编辑阶段，丢弃旧预览确认资格。 */
  edit: () => void;
}

/** hook 的显式输入，不保存目标到可分享 URL。 */
export interface CreationFlowInput {
  /** 当前创建类型，不能拿另一种预览直接确认。 */
  operation: CreationPreview["operation"];
  /** 类型化 Router 提供的预览编号，未预览为 undefined。 */
  previewJobId: CreationPreview["preview_job_id"] | undefined;
  /** 预览成功后写回类型化 search，允许刷新后重读预览。 */
  onPreviewed: (preview: CreationPreview) => void;
}

/**
 * 驱动两种表单从填参数、预览到确认入队的流程。
 * @param _input - 当前操作、文本预览定位及预览定位回调。
 * @returns CreationFlow；只允许成功预览进入 reviewing，参数变化后必须重新预览。
 * @throws Error 缺少账号客户端或 QueryClient Provider；请求失败保存在 failure。
 * @sideEffects 用 TanStack Query 和统一客户端读候选、提交预览、轮询 M0 作业、读取保存结果及确认；成功入队后显示卡片，作业终态刷新 datasets 缓存。
 * @timeSemantics 预览作业按 JOB_POLL_INTERVAL_MS 轮询且终态停止，使用 JOB_STALE_TIME_MS/JOB_GC_TIME_MS；离页取消读请求，所有 POST 不重试。
 */
export function useCreationFlow(_input: CreationFlowInput): CreationFlow {
  const client = useAccountClient();
  const account = useCurrentAccount();
  const cache = useQueryClient();
  const [activeId, setActiveId] = useState(_input.previewJobId);
  const [invalidated, setInvalidated] = useState(false);
  const [submittedAutoApply, setSubmittedAutoApply] = useState(false);
  const notified = useRef<string | undefined>(undefined);
  const refreshedAutoPreview = useRef<string | undefined>(undefined);
  const previewAction = useJobAction<LinkPreviewInput | DatasetPreviewInput>(
    (payload, signal) =>
      "dataset_id" in payload
        ? submitLinkPreview({ client, payload, signal })
        : submitDatasetPreview({ client, payload, signal }),
    false,
  );
  const applyAction = useJobAction<ConfirmCreationInput>(
    (payload, signal) => confirmCreation({ client, payload, signal }),
    { cardTitle: _input.operation === "create_link" ? "建链" : "新增数据集" },
  );
  const { options, job, result, successful } = usePreviewQueries(
    client,
    account.data?.account_id,
    activeId,
    invalidated,
  );
  const view = matchingPreview(result.data, activeId, _input.operation, successful && !invalidated);
  const valid = !!view;
  const autoApplied =
    submittedAutoApply ||
    Boolean(job.data?.parameters.auto_apply) ||
    Boolean(view?.parameters.auto_apply);
  const autoApplyActive = autoApplied && successful && !invalidated && Boolean(activeId);
  const { autoWriteJob, autoWriteLoading, autoWriteError } = useAutoWriteFollowup(
    client,
    account.data?.account_id,
    activeId,
    autoApplyActive,
  );
  useDatasetWriteRefresh(autoWriteJob);
  useEffect(() => {
    if (autoApplyActive && activeId && refreshedAutoPreview.current !== activeId) {
      refreshedAutoPreview.current = activeId;
      void cache.invalidateQueries({ queryKey: ["datasets"] });
      void cache.invalidateQueries({ queryKey: ["jobs"] });
    }
  }, [autoApplyActive, activeId, cache]);
  const onPreviewed = _input.onPreviewed;
  useEffect(() => {
    if (valid && result.data && notified.current !== result.data.preview_job_id) {
      notified.current = result.data.preview_job_id;
      onPreviewed(result.data);
    }
  }, [valid, result.data, onPreviewed]);
  const failure = failureOf([
    applyAction.error,
    previewAction.error,
    result.error,
    job.error,
    autoWriteError,
    options.error,
  ]);
  const stage =
    applyAction.isSuccess || autoApplyActive
      ? "submitted"
      : creationStage(
          previewAction.isPending,
          applyAction.isPending,
          previewRunning(activeId, invalidated, job.data),
          valid,
        );
  return {
    stage,
    options: options.data,
    preview: view,
    previewJob: job.data,
    autoApplied,
    autoApplyActive,
    autoWriteJob,
    autoWriteLoading,
    queuedJobs: view?.queued_jobs ?? [],
    failure,
    formatEntryOptions: entryOptions(result.data),
    previewParameters: (parameters) => {
      if (stage === "previewing" || stage === "submitting") return;
      setInvalidated(true);
      setSubmittedAutoApply(Boolean(parameters.auto_apply));
      applyAction.reset();
      previewAction.mutate(parameters, {
        onSuccess: (record) => {
          setActiveId(record.job_id);
          setInvalidated(false);
        },
      });
    },
    confirm: (parameters) => {
      if (!valid || applyAction.isPending || applyAction.isSuccess) return;
      applyAction.mutate(parameters);
    },
    edit: () => {
      setInvalidated(true);
      setSubmittedAutoApply(false);
      previewAction.reset();
      applyAction.reset();
    },
  };
}

function decimalId(value: unknown): value is string {
  return (
    typeof value === "string" &&
    /^[1-9][0-9]{0,18}$/.test(value) &&
    BigInt(value) <= 9223372036854775807n
  );
}
function creationStage(
  previewing: boolean,
  submitting: boolean,
  running: boolean,
  valid: boolean,
): CreationStage {
  if (submitting) return "submitting";
  if (previewing || running) return "previewing";
  return valid ? "reviewing" : "editing";
}

function usePreviewQueries(
  client: ReturnType<typeof useAccountClient>,
  accountId: string | undefined,
  activeId: string | undefined,
  invalidated: boolean,
) {
  const options = useQuery({
    queryKey: ["creation", accountId, "options"],
    queryFn: ({ signal }) => getCreationOptions({ client, payload: undefined, signal }),
    retry: false,
    staleTime: JOB_STALE_TIME_MS,
    gcTime: JOB_GC_TIME_MS,
  });
  const job = useQuery({
    queryKey: ["creation", accountId, "job", activeId],
    queryFn: ({ signal }) => getJob({ client, jobId: activeId ?? "", payload: undefined, signal }),
    enabled: !!activeId,
    retry: false,
    staleTime: JOB_STALE_TIME_MS,
    gcTime: JOB_GC_TIME_MS,
    refetchInterval: (query) =>
      query.state.data && terminal(query.state.data) ? false : JOB_POLL_INTERVAL_MS,
    refetchOnWindowFocus: false,
  });
  const successful = isSuccessful(job.data);
  const result = useQuery({
    queryKey: ["creation", accountId, "preview", activeId],
    queryFn: ({ signal }) =>
      getCreationPreview({ client, previewJobId: activeId ?? "", payload: undefined, signal }),
    enabled: successful && !invalidated,
    retry: false,
    staleTime: JOB_STALE_TIME_MS,
    gcTime: JOB_GC_TIME_MS,
    refetchOnWindowFocus: false,
  });
  return { options, job, result, successful };
}

/** 后继 nav_write_apply 查找的短暂重试间隔、次数与游标翻页上限，覆盖 >50 排队作业或瞬时派发延迟。 */
const FOLLOWUP_LOOKUP_INTERVAL_MS = 800;
const FOLLOWUP_LOOKUP_MAX_POLLS = 3;
const FOLLOWUP_LOOKUP_MAX_PAGES = 3;

async function lookupNavWriteFollowup(
  client: ReturnType<typeof useAccountClient>,
  previewJobId: string | undefined,
  signal: AbortSignal,
): Promise<Job | null> {
  if (!previewJobId) return null;
  let cursor: string | undefined = undefined;
  for (let pageIdx = 0; pageIdx < FOLLOWUP_LOOKUP_MAX_PAGES; pageIdx += 1) {
    const page = await listJobs({
      client,
      payload: { type_name: "nav_write_apply", limit: 50, ...(cursor ? { cursor } : {}) },
      signal,
    });
    const found = page.items.find(
      (item) =>
        item.type_name === "nav_write_apply" &&
        String(item.parameters.preview_job_id) === previewJobId,
    );
    if (found) return found;
    if (!page.next_cursor) break;
    cursor = page.next_cursor;
  }
  return null;
}

function useAutoWriteFollowup(
  client: ReturnType<typeof useAccountClient>,
  accountId: string | undefined,
  activeId: string | undefined,
  enabled: boolean,
) {
  const attemptsByPreviewRef = useRef<Map<string, number>>(new Map());
  const lookup = useQuery({
    queryKey: ["creation", accountId, "followup", activeId],
    queryFn: async ({ signal }) => {
      const attempt = (attemptsByPreviewRef.current.get(activeId ?? "") ?? 0) + 1;
      if (activeId) attemptsByPreviewRef.current.set(activeId, attempt);
      const found = await lookupNavWriteFollowup(client, activeId, signal);
      return { job: found, exhausted: found !== null || attempt >= FOLLOWUP_LOOKUP_MAX_POLLS };
    },
    enabled,
    retry: false,
    staleTime: JOB_STALE_TIME_MS,
    gcTime: JOB_GC_TIME_MS,
    refetchInterval: (query) =>
      query.state.error || query.state.data?.job || query.state.data?.exhausted
        ? false
        : FOLLOWUP_LOOKUP_INTERVAL_MS,
    refetchOnWindowFocus: false,
  });
  const followupJob = lookup.data?.job ?? null;
  const followupId = followupJob?.job_id;
  const lookupRetrying = lookup.isSuccess && !lookup.data.exhausted;
  const detail = useQuery({
    queryKey: ["creation", accountId, "followup-job", followupId],
    queryFn: ({ signal }) =>
      getJob({ client, jobId: followupId ?? "", payload: undefined, signal }),
    enabled: enabled && Boolean(followupId),
    retry: false,
    staleTime: JOB_STALE_TIME_MS,
    gcTime: JOB_GC_TIME_MS,
    refetchInterval: (query) =>
      query.state.data && terminal(query.state.data) ? false : JOB_POLL_INTERVAL_MS,
    refetchOnWindowFocus: false,
  });
  return {
    autoWriteJob: detail.data ?? followupJob ?? undefined,
    autoWriteLoading:
      enabled && (lookup.isPending || lookupRetrying || (Boolean(followupId) && detail.isPending)),
    autoWriteError: detail.error ?? lookup.error,
  };
}
function isSuccessful(job: Job | undefined): boolean {
  return (
    job?.state === "completed" &&
    (job.summary?.outcome === "succeeded" || job.summary?.outcome === "succeeded_with_warnings")
  );
}
function matchingPreview(
  value: CreationPreview | undefined,
  id: string | undefined,
  operation: CreationPreview["operation"],
  valid: boolean,
): CreationPreview | undefined {
  if (!valid || !value || value.preview_job_id !== id || value.operation !== operation)
    return undefined;
  return value;
}
function previewRunning(
  id: string | undefined,
  invalidated: boolean,
  job: Job | undefined,
): boolean {
  return !!id && !invalidated && (!job || !terminal(job));
}
function failureOf(errors: unknown[]): RequestFailureView | undefined {
  const error = errors.find((value) => value !== null && value !== undefined);
  return error ? toFailureView(error) : undefined;
}
function entryOptions(preview: CreationPreview | undefined): FormatSelection[] {
  return preview?.format_entry_options ?? [];
}

// 预选编号不接受路径或空白；独立核对以保持 URL 校验规则清晰。
function validDatasetId(value: unknown): boolean {
  return (
    value === undefined ||
    (typeof value === "string" && value.length <= 256 && /^[^/\\\s\x00]+$/.test(value))
  );
}
