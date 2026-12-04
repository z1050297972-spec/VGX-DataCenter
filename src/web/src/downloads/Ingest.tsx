// 下载入库弹窗：支持直接修改名称/路径后一键检查并自动入库，或先仅预览检查再人工确认。
import { useEffect, useRef, useState, type ReactElement } from "react";
import { Alert, Button, Card, Checkbox, Flex, Input, Modal, Space, Typography } from "antd";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { useAccountClient } from "../accounts/runtime";
import {
  confirmIngest,
  getIngestPreview,
  submitIngestPreview,
  type IngestOptions,
  type IngestPreview,
} from "../api/downloadIngest";
import { getJob, listJobs, JOB_POLL_INTERVAL_MS, type Job } from "../api/jobs";
import { toFailureView } from "../api/problems";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { isJobTerminal } from "../jobs/progress";
import { useAbortableMutation } from "./_useAbortableMutation";

/** 一键自动入库完成后的结果摘要，供宿主页面展示成功反馈与直达数据集入口。 */
export interface AutoIngestCompleted {
  /** 已进入成功终态的入库写作业编号。 */
  applyJobId: string;
  /** 本次入库填写或推导的数据集名；未知时为 undefined。 */
  datasetName?: string;
}

/**
 * 为成功的数据集下载显示独立入库弹窗入口。
 * @param props - 下载作业属性。
 * @param props.job - 服务端完整作业记录。
 * @param props.onAutoIngestSuccess - 一键自动入库成功后的可选回调。
 * @returns 入库按钮与按需打开的 Modal；其他作业返回 null。
 */
export function IngestDownload({
  job,
  onAutoIngestSuccess,
}: {
  job: Job;
  onAutoIngestSuccess?: (completed: AutoIngestCompleted) => void;
}): ReactElement | null {
  const [open, setOpen] = useState(false);
  const [completed, setCompleted] = useState<AutoIngestCompleted | null>(null);
  if (
    job.state !== "completed" ||
    job.summary?.outcome !== "succeeded" ||
    job.parameters.repo_type !== "dataset"
  ) {
    return null;
  }
  return (
    <section>
      <Space orientation="vertical">
        <Button
          aria-label="入库"
          onClick={() => {
            setCompleted(null);
            setOpen(true);
          }}
        >
          入库
        </Button>
        {completed && !onAutoIngestSuccess && <AutoIngestSuccessAlert completed={completed} />}
      </Space>
      {open && (
        <Modal
          open
          title="下载数据集入库"
          footer={null}
          width={680}
          destroyOnHidden
          onCancel={() => {
            setOpen(false);
          }}
        >
          <IngestForm
            job={job}
            onAutoIngestSuccess={(result) => {
              setCompleted(result);
              onAutoIngestSuccess?.(result);
            }}
            onClose={() => {
              setOpen(false);
            }}
          />
        </Modal>
      )}
    </section>
  );
}

type IngestJob = Pick<Job, "job_id" | "parameters">;

function AutoIngestSuccessAlert({ completed }: { completed: AutoIngestCompleted }): ReactElement {
  return (
    <Alert
      type="success"
      showIcon
      title={`自动入库已完成（作业 #${completed.applyJobId}）`}
      description={
        <Space size="middle">
          <Link to="/datasets" search={completed.datasetName ? { q: completed.datasetName } : {}}>
            前往数据集
          </Link>
          <Link to="/jobs/$jobId" params={{ jobId: completed.applyJobId }}>
            查看入库作业
          </Link>
        </Space>
      }
    />
  );
}

// 查询在收到成功终态后读取预览或自动派发的后继入库写作业，错误交统一组件处理。
function useIngestResult(previewId: string, generation: number, autoApply: boolean) {
  const client = useAccountClient();
  const status = useQuery({
    queryKey: ["jobs", "ingest-preview", previewId, generation],
    queryFn: ({ signal }) => getJob({ client, jobId: previewId, payload: undefined, signal }),
    enabled: Boolean(previewId),
    refetchInterval: (query) =>
      query.state.data && isJobTerminal(query.state.data) ? false : JOB_POLL_INTERVAL_MS,
    retry: false,
  });
  const previewSucceeded = isPreviewSucceeded(previewId, status.data);
  const result = useQuery<IngestPreview>({
    queryKey: ["downloads", "ingest-preview", previewId, generation],
    queryFn: ({ signal }) => getIngestPreview(client, previewId, signal),
    enabled: previewSucceeded && !autoApply,
    retry: false,
  });
  const followup = useAutoIngestFollowup(previewId, generation, previewSucceeded && autoApply);
  const previewPending = previewWaiting(
    previewId,
    status.data,
    status.isError,
    !autoApply && result.isError,
  );
  const errors = [status, result, ...followup.queries]
    .filter((item) => item.isError)
    .map((item) => item.error);
  return {
    status,
    result,
    applyJob: followup.applyJob,
    applySucceeded: followup.applySucceeded,
    previewPending,
    applyPending: followup.applyPending,
    errors,
  };
}

function isPreviewSucceeded(previewId: string, job: Job | undefined): boolean {
  return Boolean(previewId) && job?.state === "completed" && job.summary?.outcome === "succeeded";
}

function useAutoIngestFollowup(previewId: string, generation: number, active: boolean) {
  const client = useAccountClient();
  const applyType = "download_ingest_apply";
  const followupLookup = useQuery({
    queryKey: ["jobs", "ingest-followup", previewId, generation],
    queryFn: async ({ signal }) => {
      const page = await listJobs({
        client,
        payload: { type_name: applyType, limit: 20 },
        signal,
      });
      return (
        page.items.find(
          (item) =>
            item.type_name === applyType && String(item.parameters.preview_job_id) === previewId,
        ) ?? null
      );
    },
    enabled: active,
    refetchInterval: (query) => (query.state.data ? false : JOB_POLL_INTERVAL_MS),
    retry: false,
  });
  const followupId = followupLookup.data?.job_id ?? "";
  const lookupTerminal = Boolean(followupLookup.data && isJobTerminal(followupLookup.data));
  const applyStatus = useQuery({
    queryKey: ["jobs", "ingest-apply", followupId, generation],
    queryFn: ({ signal }) => getJob({ client, jobId: followupId, payload: undefined, signal }),
    enabled: active && Boolean(followupId) && !lookupTerminal,
    refetchInterval: (query) =>
      query.state.data && isJobTerminal(query.state.data) ? false : JOB_POLL_INTERVAL_MS,
    retry: false,
  });
  const applyJob = applyStatus.data ?? followupLookup.data ?? undefined;
  const applySucceeded = isApplySucceeded(applyJob);
  const applyPending =
    active &&
    !followupLookup.isError &&
    !applyStatus.isError &&
    (!applyJob || !isJobTerminal(applyJob));
  return {
    applyJob,
    applySucceeded,
    applyPending,
    queries: [followupLookup, applyStatus] as const,
  };
}

function isApplySucceeded(job: Job | undefined): boolean {
  if (job?.state !== "completed") return false;
  const outcome = job.summary?.outcome;
  return outcome === "succeeded" || outcome === "succeeded_with_warnings";
}

function IngestForm({
  job,
  onAutoIngestSuccess,
  onClose,
}: {
  job: IngestJob;
  onAutoIngestSuccess?: (completed: AutoIngestCompleted) => void;
  onClose: () => void;
}): ReactElement {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [previewId, setPreviewId] = useState("");
  const [generation, setGeneration] = useState(0);
  const [autoApply, setAutoApply] = useState(false);
  const completedGen = useRef(0);
  // 手动确认刚返回 queued 时写入尚未执行，只刷新暂存与作业列表，datasets 交由终态刷新。
  const invalidateStaging = (): void => {
    void queryClient.invalidateQueries({ queryKey: ["downloads"] });
    void queryClient.invalidateQueries({ queryKey: ["jobs", "list"] });
  };
  const create = useAbortableMutation(
    (options: IngestOptions, signal) => submitIngestPreview(client, job.job_id, options, signal),
    {
      onMutate: (variables) => {
        setPreviewId("");
        setAutoApply(Boolean(variables.auto_apply));
      },
      onSuccess: (record) => {
        setGeneration((value) => value + 1);
        setPreviewId(record.job_id);
      },
    },
  );
  const state = useIngestResult(previewId, generation, autoApply);
  const confirm = useAbortableMutation<Job>(
    (_variables, signal) => confirmIngest(client, previewId, signal),
    {
      onSuccess: async (record) => {
        invalidateStaging();
        onClose();
        await navigate({ to: "/jobs/$jobId", params: { jobId: record.job_id } });
      },
    },
  );
  const completedApplyId = state.applySucceeded ? state.applyJob?.job_id : undefined;
  const resolvedDatasetName =
    create.variables?.dataset_name?.trim() ||
    (typeof job.parameters.repo_id === "string"
      ? job.parameters.repo_id.split("/").at(-1)?.trim()
      : undefined) ||
    undefined;
  useEffect(() => {
    if (!autoApply || !completedApplyId || completedGen.current === generation) {
      return;
    }
    completedGen.current = generation;
    void queryClient.invalidateQueries({ queryKey: ["downloads"] });
    void queryClient.invalidateQueries({ queryKey: ["datasets"] });
    void queryClient.invalidateQueries({ queryKey: ["jobs"] });
    onAutoIngestSuccess?.({ applyJobId: completedApplyId, datasetName: resolvedDatasetName });
    onClose();
    void navigate({ to: "/jobs/$jobId", params: { jobId: completedApplyId } });
  }, [
    autoApply,
    completedApplyId,
    generation,
    navigate,
    onAutoIngestSuccess,
    onClose,
    queryClient,
    resolvedDatasetName,
  ]);

  const busy = create.isPending || confirm.isPending || state.previewPending || state.applyPending;
  const previewData = autoApply ? undefined : state.result.data;
  const editorKey = `${String(generation)}/${previewData ? "ready" : "draft"}`;
  const mutationErrors = [create, confirm].filter((m) => m.isError).map((m) => m.error);
  return (
    <Flex vertical gap="middle">
      <Typography.Text type="secondary">
        存储根：{String(job.parameters.storage_root)}；位置填写该根内的相对路径。
      </Typography.Text>
      <IngestEditor
        key={editorKey}
        initial={initialOptions(job, previewData, create.variables)}
        data={previewData}
        busy={busy}
        onPreview={(options) => {
          create.mutate({ ...options, auto_apply: false });
        }}
        onAutoIngest={(options) => {
          create.mutate({ ...options, auto_apply: true });
        }}
        onConfirm={() => {
          confirm.mutate();
        }}
        onClose={onClose}
      />
      <IngestFeedback
        autoApply={autoApply}
        previewPending={state.previewPending}
        applyPending={state.applyPending}
        previewData={previewData}
        previewJob={state.status.data}
        applyJob={state.applyJob}
        applySucceeded={state.applySucceeded}
        errors={[...mutationErrors, ...state.errors]}
      />
    </Flex>
  );
}

function IngestFeedback({
  autoApply,
  previewPending,
  applyPending,
  previewData,
  previewJob,
  applyJob,
  applySucceeded,
  errors,
}: {
  autoApply: boolean;
  previewPending: boolean;
  applyPending: boolean;
  previewData: IngestPreview | undefined;
  previewJob: Job | undefined;
  applyJob: Job | undefined;
  applySucceeded: boolean;
  errors: readonly Error[];
}): ReactElement {
  return (
    <>
      {previewPending && (
        <Typography.Text>
          {autoApply ? "正在检查并准备自动入库…" : "正在生成入库预览…"}
        </Typography.Text>
      )}
      {applyPending && (
        <Typography.Text>
          {applyJob ? `正在执行入库写入（作业 #${applyJob.job_id}）…` : "正在等待入库写入作业派发…"}
        </Typography.Text>
      )}
      {previewData && (
        <Card size="small">
          <IngestContent data={previewData} />
        </Card>
      )}
      <FailedPreview job={previewJob} />
      {autoApply && applyJob && isJobTerminal(applyJob) && !applySucceeded && (
        <>
          <Alert type="error" title="自动入库写入未成功" />
          <JobDiagnosticCard job={applyJob} />
        </>
      )}
      {errors.map((error, index) => (
        <DiagnosticCard key={index} failure={toFailureView(error)} />
      ))}
    </>
  );
}

// 作业失败和检查不通过都展示统一诊断，报告仍保留在作业进度里。
function FailedPreview({ job }: { job: Job | undefined }): ReactElement | null {
  if (!job || !failedPreview(job)) return null;
  return (
    <>
      <Alert type="error" title="入库预览未成功" />
      <JobDiagnosticCard job={job} />
    </>
  );
}

// 完成状态不会继续占用表单，预览读取失败也允许用户重试。
function previewWaiting(
  id: string,
  job: Job | undefined,
  failed: boolean,
  resultFailed: boolean,
): boolean {
  return Boolean(id) && !failed && !resultFailed && (!job || !isJobTerminal(job));
}

// 终态结果完全采用服务端计数，不从诊断或本地猜测成功。
function failedPreview(job: Job | undefined): boolean {
  if (!job) return false;
  return isJobTerminal(job) && job.summary?.outcome !== "succeeded";
}

// 用新预览作为组件 key 重新初始化编辑器，避免 effect 复制远端状态造成级联渲染。
function initialOptions(
  job: IngestJob,
  data: IngestPreview | undefined,
  submitted: IngestOptions | undefined,
): IngestOptions {
  if (data) {
    const { dataset_name, target_subdir, format_entries } = data.parameters;
    return { dataset_name, target_subdir, format_entries };
  }
  if (submitted) {
    return {
      dataset_name: submitted.dataset_name,
      target_subdir: submitted.target_subdir,
      format_entries: submitted.format_entries,
    };
  }
  const repo = typeof job.parameters.repo_id === "string" ? job.parameters.repo_id : "";
  return { dataset_name: repo.split("/").at(-1) ?? "", target_subdir: null, format_entries: null };
}

// 用户修改选项后可直接一键检查并入库，也可仅预览检查核对 14 项后再确认。
function IngestEditor({
  initial,
  data,
  busy,
  onPreview,
  onAutoIngest,
  onConfirm,
  onClose,
}: {
  initial: IngestOptions;
  data: IngestPreview | undefined;
  busy: boolean;
  onPreview: (options: IngestOptions) => void;
  onAutoIngest: (options: IngestOptions) => void;
  onConfirm: () => void;
  onClose: () => void;
}): ReactElement {
  const [options, setOptions] = useState(initial);
  const [dirty, setDirty] = useState(false);
  function change(next: IngestOptions): void {
    setOptions(next);
    setDirty(true);
  }
  const missingRequiredName = !options.dataset_name;
  const canConfirmPreview = Boolean(data) && !dirty;
  return (
    <Flex vertical gap="small">
      <label>
        数据集名
        <Input
          aria-label="入库数据集名"
          value={options.dataset_name ?? ""}
          disabled={busy}
          onChange={(event) => {
            change({ ...options, dataset_name: event.target.value || null });
          }}
        />
      </label>
      <label>
        存放位置
        <Input
          aria-label="入库存放位置"
          placeholder="默认：下载/命名空间/仓库@commit 前 12 位"
          value={options.target_subdir ?? ""}
          disabled={busy}
          onChange={(event) => {
            change({ ...options, target_subdir: event.target.value || null });
          }}
        />
      </label>
      {data && <FormatChoices data={data} options={options} busy={busy} onChange={change} />}
      <Flex justify="space-between" align="center" wrap="wrap" gap="small">
        <Button autoInsertSpace={false} onClick={onClose}>
          取消
        </Button>
        <Space wrap>
          <Button
            disabled={busy || missingRequiredName}
            onClick={() => {
              onPreview(options);
            }}
          >
            仅预览检查
          </Button>
          {data && (
            <Button
              type={canConfirmPreview ? "primary" : "default"}
              disabled={!canConfirmPreview || busy}
              onClick={onConfirm}
            >
              确认入库
            </Button>
          )}
          <Button
            type={canConfirmPreview ? "default" : "primary"}
            disabled={busy || missingRequiredName}
            onClick={() => {
              onAutoIngest(options);
            }}
          >
            一键检查并入库
          </Button>
        </Space>
      </Flex>
    </Flex>
  );
}

// 候选与默认勾选分别保存，取消全部勾选后仍能重新选回默认版本。
function FormatChoices({
  data,
  options,
  busy,
  onChange,
}: {
  data: IngestPreview;
  options: IngestOptions;
  busy: boolean;
  onChange: (options: IngestOptions) => void;
}): ReactElement {
  const selected = options.format_entries ?? [];
  const available = data.format_entry_options;
  return (
    <Space wrap>
      {available.map((entry) => (
        <Checkbox
          key={`${entry.format}/${entry.version ?? ""}`}
          checked={selected.some(
            (item) => item.format === entry.format && item.version === entry.version,
          )}
          disabled={busy}
          onChange={(event) => {
            const entries = event.target.checked
              ? [...selected, entry]
              : selected.filter(
                  (item) => item.format !== entry.format || item.version !== entry.version,
                );
            onChange({ ...options, format_entries: entries });
          }}
        >
          按格式入口：{entry.format}/{entry.version}
        </Checkbox>
      ))}
    </Space>
  );
}

// 14 项沿用服务端的顺序，未知项保持空白，不在浏览器猜测数据属性。
function IngestContent({ data }: { data: IngestPreview }): ReactElement {
  return (
    <section>
      <Typography.Title level={4}>检查结果与数据集信息</Typography.Title>
      {data.checks.map((check) => (
        <div key={check}>{check}</div>
      ))}
      {data.notices.map((notice) => (
        <Alert key={notice} type="info" title={notice} />
      ))}
      {Object.entries(data.fields).map(([label, value]) => (
        <div key={label}>
          <Typography.Text strong>{label}：</Typography.Text>
          {value}
        </div>
      ))}
    </section>
  );
}
