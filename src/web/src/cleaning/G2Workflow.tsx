// 打开抽屉时从数据库恢复批次；执行阶段先显示任务结果，完整冻结报告由用户按需读取。
import { useState, type ReactElement, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Collapse,
  Drawer,
  Flex,
  Progress,
  Radio,
  Select,
  Space,
  Tag,
  Typography,
} from "antd";
import { useAccountClient } from "../accounts/runtime";
import { confirmIngest } from "../api/conversionIngest";
import type { DatasetDetail } from "../api/datasets";
import { getJob, JOB_REQUEST_TIMEOUT_MS, JOB_POLL_INTERVAL_MS, type Job } from "../api/jobs";
import type { components } from "../api/schema";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { G2Episodes } from "./_g2Episodes";
import {
  useWorkflowDestination,
  WorkflowDestinationFields,
  type WorkflowDestinationState,
} from "./_workflowDestination";
import "./cleaning.css";

type Report = components["schemas"]["FrozenReport"];
type Latest = components["schemas"]["G2Latest"];
type Edit = components["schemas"]["G2EpisodeIntervalEdit"];
type Options = components["schemas"]["PreviewOptions"];
// 已有可操作结果时每五个进度周期刷新一次，提交复验或重跑后立即重取。
const RESULT_REFRESH_INTERVAL_MS = 5 * JOB_POLL_INTERVAL_MS;
const empty: Latest = {
  preview_id: null,
  edit_id: null,
  confirmation_id: null,
  execution_id: null,
};
const labels = {
  blocked: "预览阻断",
  failed: "执行失败",
  awaiting_warning: "等待入库警告确认",
  ingested: "已入库",
} as const;

function required<T>(v: T | undefined): T {
  if (v === undefined) throw new Error("缺少 G2 工作流响应");
  return v;
}
function ended(job?: Job) {
  return !!job?.ended_at || ["completed", "cancelled", "interrupted"].includes(job?.state ?? "");
}
function succeeded(job?: Job) {
  return (
    job?.state === "completed" &&
    ["succeeded", "succeeded_with_warnings"].includes(job.summary?.outcome ?? "")
  );
}
function useStatus(id: string | null) {
  const client = useAccountClient();
  return useQuery({
    queryKey: ["g2-job", id],
    enabled: !!id,
    queryFn: ({ signal }) => getJob({ client, jobId: id ?? "", signal, payload: undefined }),
    refetchInterval: (q) => (ended(q.state.data) ? false : JOB_POLL_INTERVAL_MS),
    retry: false,
  });
}
function JobLink({ id, children }: { id: string; children: ReactNode }) {
  return (
    <Link to="/jobs/$jobId" params={{ jobId: id }}>
      {children}
    </Link>
  );
}
function JobProgress({ id, job, title }: { id: string; job?: Job; title: string }) {
  const progress = job?.progress;
  const percent = progress?.total ? Math.round((100 * progress.done) / progress.total) : undefined;
  return (
    <Space orientation="vertical">
      <Space>
        <Tag>{title}</Tag>
        {progress?.stage_name}
        {progress && (
          <span>
            {progress.done} / {progress.total ?? "未知"}
          </span>
        )}
        <JobLink id={id}>查看作业</JobLink>
      </Space>
      {!ended(job) && percent !== undefined && <Progress percent={percent} />}
      {job?.diagnostics
        .flatMap((g) => g.samples)
        .map((d, i) => (
          <Alert key={i} type="error" title={d.actual} />
        ))}
    </Space>
  );
}

function PreviewForm({
  dataset,
  destination,
  submit,
  busy,
}: {
  dataset: string;
  destination: WorkflowDestinationState;
  submit: (o: Options) => void;
  busy: boolean;
}) {
  const client = useAccountClient();
  const [depth, setDepth] = useState<Report["depth"]>("keep");
  const [partial, setPartial] = useState(false);
  const [keys, setKeys] = useState<string[]>([]);
  const [autoConfirm, setAutoConfirm] = useState(false);
  const tasks = useQuery({
    queryKey: ["g2-scope", dataset],
    queryFn: async ({ signal }) =>
      required(
        (
          await client.GET("/api/agibot-workflows/datasets/{dataset_id}/g2-tasks", {
            params: { path: { dataset_id: dataset } },
            signal,
          })
        ).data,
      ),
  });
  return (
    <Card title="生成预览">
      <Space orientation="vertical">
        <Radio.Group aria-label="深度策略" value={depth}>
          <Radio
            value="keep"
            onChange={() => {
              setDepth("keep");
            }}
          >
            保留深度
          </Radio>
          <Radio
            value="remove"
            onChange={() => {
              setDepth("remove");
            }}
          >
            去除深度
          </Radio>
        </Radio.Group>
        <Radio.Group value={partial} aria-label="任务范围">
          <Radio
            value={false}
            onChange={() => {
              setPartial(false);
            }}
          >
            全量任务（共 {tasks.data?.length ?? "…"} 个）
          </Radio>
          <Radio
            value={true}
            onChange={() => {
              setPartial(true);
            }}
          >
            指定任务
          </Radio>
        </Radio.Group>
        {partial && (
          <Select
            mode="multiple"
            aria-label="选择任务"
            className="cleaning-task-select"
            placeholder="搜索并选择任务"
            value={keys}
            onChange={setKeys}
            showSearch={{ optionFilterProp: "label" }}
            options={tasks.data?.map((t) => ({
              value: t.task_key,
              label: `${t.label} · ${t.task_key}`,
            }))}
          />
        )}
        <Checkbox
          checked={autoConfirm}
          onChange={(event) => {
            setAutoConfirm(event.target.checked);
          }}
        >
          预览完成后自动确认并执行入库
        </Checkbox>
        <Button
          type="primary"
          disabled={busy || (partial && !keys.length) || !destination.ready}
          onClick={() => {
            const body: Options = {
              depth,
              auto_confirm: autoConfirm,
              ...(partial ? { task_keys: keys } : {}),
              ...(destination.outputRoot ? { output_root: destination.outputRoot } : {}),
              ...(autoConfirm && destination.targetDir
                ? { target_dir: destination.targetDir }
                : {}),
            };
            submit(body);
          }}
        >
          生成整份预览
        </Button>
        {tasks.error && <DiagnosticCard failure={toFailureView(tasks.error)} />}
      </Space>
    </Card>
  );
}

function Summary({
  report,
  results,
  running,
}: {
  report: Report;
  results: ResultData[];
  running: boolean;
}) {
  const count = (state: ResultData["status"]) => results.filter((t) => t.status === state).length;
  const executable = report.tasks.filter((t) => t.executable).length;
  const counts = {
    总任务: report.tasks.length,
    可执行: executable,
    预览阻断: report.tasks.length - executable,
    执行中: running
      ? Math.max(0, executable - results.filter((t) => t.status !== "blocked").length)
      : 0,
    待警告确认: count("awaiting_warning"),
    已入库: count("ingested"),
    失败: count("failed"),
  };
  return (
    <Space wrap>
      {Object.entries(counts).map(([label, n]) => (
        <Tag key={label}>
          {label} {n}
        </Tag>
      ))}
    </Space>
  );
}

function Review({
  report,
  locked,
  destinationReady,
  onEdit,
  onConfirm,
  results,
  running,
}: {
  report: Report;
  locked: boolean;
  destinationReady: boolean;
  onEdit: (edits: Edit[]) => void;
  onConfirm: () => void;
  results: ResultData[];
  running: boolean;
}) {
  const [drafts, setDrafts] = useState<Record<string, Edit>>({});
  const dirty = Object.keys(drafts).length > 0;
  const executable = report.tasks.some((t) => t.executable);
  function change(key: string, draft?: Edit) {
    setDrafts((previous) => {
      if (draft) return { ...previous, [key]: draft };
      return Object.fromEntries(Object.entries(previous).filter(([k]) => k !== key));
    });
  }
  return (
    <Card title="冻结报告">
      <Space orientation="vertical">
        <Summary report={report} results={results} running={running} />
        <G2Episodes report={report} editable={!locked} drafts={drafts} change={change} />
        {dirty && (
          <>
            <Alert type="warning" title="区间调整尚未保存" />
            <Space>
              <Button
                disabled={locked}
                onClick={() => {
                  onEdit(Object.values(drafts));
                }}
              >
                保存区间调整并重新冻结
              </Button>
              <Button
                disabled={locked}
                onClick={() => {
                  setDrafts({});
                }}
              >
                重置修改
              </Button>
            </Space>
          </>
        )}
        {!executable && <Alert title="没有可执行任务" type="warning" />}
        <Button
          type="primary"
          disabled={!executable || locked || dirty || !destinationReady}
          onClick={onConfirm}
        >
          确认整份报告
        </Button>
      </Space>
    </Card>
  );
}

// 开启 auto_confirm 的预览完成后，主动回查 g2-latest 关联当前预览自动入队的确认/执行作业。
function useG2AutoConfirmIds(ids: Latest, dataset: string, autoConfirm: boolean, previewJob?: Job) {
  const client = useAccountClient();
  const id = ids.preview_id ?? "";
  const requested = autoConfirm || previewJob?.parameters.auto_confirm === true;
  const enabled =
    Boolean(id) && requested && succeeded(previewJob) && !ids.confirmation_id && !ids.execution_id;
  const query = useQuery({
    queryKey: ["g2-latest", dataset, "auto-confirm", id],
    enabled,
    gcTime: 0,
    retry: false,
    queryFn: async ({ signal }) =>
      required(
        (
          await client.GET("/api/agibot-workflows/datasets/{dataset_id}/g2-latest", {
            params: { path: { dataset_id: dataset } },
            signal,
          })
        ).data,
      ),
  });
  const matched = query.data?.preview_id === id ? query.data : undefined;
  return {
    confirmationId: ids.confirmation_id ?? matched?.confirmation_id ?? null,
    directExecutionId: ids.execution_id ?? matched?.execution_id ?? null,
    autoLatest: query,
  };
}

// 跟踪作业与轻量结果；已执行批次仅在用户明确查看时加载完整投影。
function useReport(ids: Latest, dataset: string, autoConfirm: boolean) {
  const client = useAccountClient();
  const preview = useStatus(ids.preview_id),
    edit = useStatus(ids.edit_id);
  const id = ids.preview_id ?? "";
  const { confirmationId, directExecutionId, autoLatest } = useG2AutoConfirmIds(
    ids,
    dataset,
    autoConfirm,
    preview.data,
  );
  const confirm = useStatus(confirmationId);
  const execution = useQuery({
    queryKey: ["g2-execution", confirmationId],
    enabled: !directExecutionId && succeeded(confirm.data),
    queryFn: async ({ signal }) =>
      (
        await client.GET("/api/agibot-workflows/confirmations/{job_id}/execution", {
          params: { path: { job_id: confirmationId ?? "" } },
          signal,
        })
      ).data ?? null,
  });
  const executionId = directExecutionId ?? execution.data ?? null;
  const executionJob = useStatus(executionId);
  const executionEnded = ended(executionJob.data);
  const executionFailed = executionEnded && !succeeded(executionJob.data);
  const [requestedExecution, setRequestedExecution] = useState<string | null>(null);
  const loadReport = !executionId || requestedExecution === executionId;
  const report = useQuery<Report>({
    queryKey: ["g2-report", id, ids.edit_id, ended(edit.data)],
    enabled: loadReport && succeeded(preview.data),
    gcTime: 0,
    placeholderData: (old) => (old?.preview_id === id ? old : undefined),
    queryFn: async ({ signal }) =>
      required(
        (
          await client.GET("/api/agibot-workflows/previews/{preview_id}", {
            params: { path: { preview_id: id } },
            signal,
          })
        ).data,
      ) as Report,
    retry: false,
  });
  const results = useQuery({
    queryKey: ["g2-results", executionId],
    enabled: !!executionId,
    queryFn: async ({ signal }) =>
      required(
        (
          await client.GET("/api/agibot-workflows/executions/{job_id}/tasks", {
            params: { path: { job_id: executionId ?? "" } },
            signal,
          })
        ).data,
      ),
    refetchInterval: ({ state }) => {
      if (state.error || executionFailed) return false;
      const tasks = state.data;
      if (!tasks?.length) return JOB_POLL_INTERVAL_MS;
      // 已执行批次默认不加载完整报告；结合主执行作业终态与返回任务的终态集合停止轮询，避免因未加载报告或失败任务永久轮询。
      const expectedCount = report.data?.tasks.length;
      const countComplete =
        expectedCount === undefined ? tasks.length > 0 : tasks.length >= expectedCount;
      const allTerminal = tasks.every(
        (task) =>
          task.status === "ingested" || task.status === "blocked" || task.status === "failed",
      );
      if (executionEnded && countComplete && allTerminal) return false;
      return RESULT_REFRESH_INTERVAL_MS;
    },
  });
  return {
    preview,
    edit,
    confirm,
    confirmationId,
    autoLatest,
    report,
    execution,
    executionJob,
    executionId,
    results,
    revision: loadReport ? report.data : undefined,
    taskResults: results.data ?? [],
    showReport: () => {
      setRequestedExecution(executionId);
    },
  };
}
function busyConfirmation(id: string | null, job?: Job) {
  return !!id && (!ended(job) || succeeded(job));
}

interface Props {
  /** 当前登记数据集详情。 */ readonly detail: DatasetDetail;
}
/**
 * 在详情抽屉中准备 World 2026 预览、编辑原集区间、确认报告并跟踪入库。
 * @param props - 当前登记数据集详情；任务选择器的可选范围由服务器返回。
 * @returns 抽屉入口、范围选择、按原集折叠的报告与逐任务实际状态。
 * @throws 无；读取或提交失败时展示平台诊断。
 * @sideEffects 从 API 恢复当前作业与报告，提交预览或区间编辑，按当前摘要查看六路图和确认。
 * @timeSemantics 打开时恢复最新批次；等待结果时每秒刷新，已有结果后每五秒刷新，关闭即停止。
 */
export function G2Workflow(props: Props): ReactElement {
  const dataset = props.detail.entry.dataset_id ?? "";
  const [open, setOpen] = useState(false);
  const client = useAccountClient();
  const cache = useQueryClient();
  const key = ["g2-latest", dataset];
  const latest = useQuery({
    queryKey: key,
    enabled: open && !!dataset,
    // 每次打开先恢复本批身份；用户编辑区间期间，切换窗口或网络不能卸载表单。
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    queryFn: async ({ signal }) =>
      required(
        (
          await client.GET("/api/agibot-workflows/datasets/{dataset_id}/g2-latest", {
            params: { path: { dataset_id: dataset } },
            signal,
          })
        ).data,
      ),
  });
  async function update(ids: Partial<Latest>, expectedPreviewId?: string) {
    await cache.cancelQueries({ queryKey: key });
    cache.setQueryData<Latest>(key, (old) => {
      if (expectedPreviewId !== undefined && old?.preview_id !== expectedPreviewId) {
        return old ?? empty;
      }
      return { ...empty, ...old, ...ids };
    });
  }
  return (
    <>
      <Button
        onClick={() => {
          setOpen(true);
        }}
      >
        World 2026 清洗与转换
      </Button>
      <Drawer
        title="World 2026 清洗与转换"
        size="100%"
        open={open}
        onClose={() => {
          setOpen(false);
        }}
      >
        <div className="cleaning-workbench">
          {latest.error && <DiagnosticCard failure={toFailureView(latest.error)} />}
          {open && !latest.isFetching && (
            <WorkflowBody
              key={dataset}
              dataset={dataset}
              ids={latest.data ?? empty}
              update={update}
            />
          )}
        </div>
      </Drawer>
    </>
  );
}

function ProgressList({
  ids,
  state,
  editing,
}: {
  ids: Latest;
  state: ReturnType<typeof useReport>;
  editing: boolean;
}) {
  const { revision } = state;
  const execProgress = state.executionJob.data?.progress;
  const execPercent = execProgress?.total
    ? Math.round((100 * execProgress.done) / execProgress.total)
    : undefined;
  return (
    <>
      {ids.preview_id && !revision && (
        <JobProgress
          id={ids.preview_id}
          job={state.preview.data}
          title={ended(state.preview.data) ? "预览作业" : "正在准备预览"}
        />
      )}
      {ids.edit_id && (
        <JobProgress
          id={ids.edit_id}
          job={state.edit.data}
          title={editing ? "正在重新冻结" : "区间编辑作业"}
        />
      )}
      {state.confirmationId && (
        <JobProgress id={state.confirmationId} job={state.confirm.data} title="确认报告作业" />
      )}
      {state.executionId && (
        <Space orientation="vertical">
          <Space>
            <Tag>{ended(state.executionJob.data) ? "执行作业" : "正在执行入库"}</Tag>
            {execProgress?.stage_name}
            {execProgress && (
              <span>
                {execProgress.done} / {execProgress.total ?? "未知"}
              </span>
            )}
            <JobLink id={state.executionId}>查看执行作业</JobLink>
          </Space>
          {!ended(state.executionJob.data) && execPercent !== undefined && (
            <Progress percent={execPercent} />
          )}
        </Space>
      )}
    </>
  );
}

function sampleG2Suffix(report?: Report): string {
  const first = report?.tasks.find((t) => t.executable && t.proposed_dir);
  if (!first?.proposed_dir) return "<任务名称>/<episode_id>/{data, meta, videos}";
  const rawSub = first.subsets[0]?.relative_dir;
  const sub = rawSub
    ? rawSub.endsWith("/data") && rawSub !== "data"
      ? rawSub.slice(0, -"/data".length)
      : rawSub
    : "<episode_id>";
  return `${first.proposed_dir}/${sub}/{data, meta, videos}`;
}

function WorkflowBody({
  dataset,
  ids,
  update,
}: {
  dataset: string;
  ids: Latest;
  update: (ids: Partial<Latest>, expectedPreviewId?: string) => Promise<void>;
}) {
  const client = useAccountClient();
  const [autoConfirmPreviewId, setAutoConfirmPreviewId] = useState<string | null>(null);
  const state = useReport(
    ids,
    dataset,
    Boolean(ids.preview_id && autoConfirmPreviewId === ids.preview_id),
  );
  const destination = useWorkflowDestination("agibot_world_2026");
  const preview = useMutation({
    mutationFn: async (body: Options) =>
      required(
        (
          await client.POST("/api/agibot-workflows/datasets/{dataset_id}/previews", {
            params: { path: { dataset_id: dataset } },
            body,
            signal: AbortSignal.timeout(JOB_REQUEST_TIMEOUT_MS),
          })
        ).data,
      ),
    onSuccess: (job, body) => {
      setAutoConfirmPreviewId(body.auto_confirm ? job.job_id : null);
      return update({ ...empty, preview_id: job.job_id });
    },
  });
  const id = ids.preview_id ?? "";
  const confirm = useMutation({
    mutationFn: async (input: { previewId: string; body: components["schemas"]["Confirmation"] }) =>
      required(
        (
          await client.POST("/api/agibot-workflows/previews/{preview_id}/confirm", {
            params: { path: { preview_id: input.previewId } },
            body: input.body,
            signal: AbortSignal.timeout(JOB_REQUEST_TIMEOUT_MS),
          })
        ).data,
      ),
    onSuccess: (job, input) => update({ confirmation_id: job.job_id }, input.previewId),
  });
  const edit = useMutation({
    mutationFn: async (input: {
      previewId: string;
      body: components["schemas"]["G2IntervalEdits"];
    }) =>
      required(
        (
          await client.POST("/api/agibot-workflows/previews/{preview_id}/edit-intervals", {
            params: { path: { preview_id: input.previewId } },
            body: input.body,
            signal: AbortSignal.timeout(JOB_REQUEST_TIMEOUT_MS),
          })
        ).data,
      ),
    onSuccess: (job, input) => update({ edit_id: job.job_id }, input.previewId),
  });
  const { revision } = state;
  const editing = edit.isPending || (!!ids.edit_id && !ended(state.edit.data));
  const locked = [
    editing,
    state.report.isPlaceholderData,
    confirm.isPending,
    busyConfirmation(state.confirmationId, state.confirm.data),
    !!state.executionId,
  ].some(Boolean);
  const failures = [
    preview.error,
    edit.error,
    confirm.error,
    state.preview.error,
    state.edit.error,
    state.confirm.error,
    state.autoLatest.error,
    state.report.error,
    state.execution.error,
    state.executionJob.error,
    state.results.error,
  ];
  return (
    <Flex vertical gap="middle">
      <Card title="输出位置">
        <WorkflowDestinationFields
          destination={destination}
          disabled={preview.isPending || confirm.isPending}
          sampleSuffix={sampleG2Suffix(revision)}
        />
      </Card>
      <PreviewForm
        dataset={dataset}
        destination={destination}
        submit={(body) => {
          setAutoConfirmPreviewId(null);
          edit.reset();
          confirm.reset();
          preview.mutate(body);
        }}
        busy={preview.isPending || editing}
      />
      <ProgressList state={state} ids={ids} editing={editing} />
      {state.executionId && (
        <TaskResults
          key={state.executionId}
          executionId={state.executionId}
          tasks={state.taskResults}
        />
      )}
      {revision ? (
        <Review
          key={`${revision.preview_id}:${revision.digest}`}
          report={revision}
          locked={locked}
          destinationReady={destination.ready}
          running={!!state.executionId}
          results={state.taskResults}
          onEdit={(edits) => {
            edit.mutate({ previewId: id, body: { digest: revision.digest, edits } });
          }}
          onConfirm={() => {
            confirm.mutate({
              previewId: id,
              body: {
                digest: revision.digest,
                ...(destination.outputRoot ? { output_root: destination.outputRoot } : {}),
                ...(destination.targetDir ? { target_dir: destination.targetDir } : {}),
              },
            });
          }}
        />
      ) : (
        state.executionId && (
          <div>
            <Button onClick={state.showReport} loading={state.report.isFetching}>
              查看冻结报告
            </Button>
          </div>
        )
      )}
      {confirm.error && <Alert type="warning" title="确认未生效，请重新预览" />}
      {failures.filter(Boolean).map((f, i) => (
        <DiagnosticCard key={i} failure={toFailureView(f)} />
      ))}
    </Flex>
  );
}
type ResultData = NonNullable<ReturnType<typeof useReport>["results"]["data"]>[number];

type RecoveryAction = "recheck" | "retry";
type RecoveryJob = { taskKey: string; jobId: string; action: RecoveryAction };

function TaskResults({
  executionId,
  tasks,
}: {
  executionId: string;
  tasks: readonly ResultData[];
}) {
  const cache = useQueryClient();
  // 换发授权后，结果接口会暂时省略排队中的任务。链接随批次保存，仍能查看每次提交。
  const [submitted, setSubmitted] = useState<RecoveryJob[]>([]);
  function onSubmitted(job: RecoveryJob) {
    setSubmitted((previous) => [...previous, job]);
    return cache.invalidateQueries({ queryKey: ["g2-results", executionId] });
  }
  return (
    <>
      <BatchTaskActions executionId={executionId} tasks={tasks} onSubmitted={onSubmitted} />
      {submitted.map(({ jobId, taskKey, action }) => (
        <Space key={jobId}>
          {taskKey}
          <JobLink id={jobId}>{action === "retry" ? "查看重跑作业" : "查看复验作业"}</JobLink>
        </Space>
      ))}
      {tasks.map((t) => (
        <Result key={t.task_key} task={t}>
          {(t.retry_job_id || t.recheck_job_id) && (
            <TaskRecovery
              key={t.retry_job_id ?? t.recheck_job_id}
              task={t}
              onSubmitted={onSubmitted}
            />
          )}
        </Result>
      ))}
    </>
  );
}

function BatchConfirmAction({
  executionId,
  warningIds,
}: {
  executionId: string;
  warningIds: readonly string[];
}) {
  const client = useAccountClient();
  const cache = useQueryClient();
  const confirmAll = useMutation({
    mutationFn: async (ids: readonly string[]) => {
      const created: string[] = [];
      for (const id of ids) {
        const job = await confirmIngest(client, id, AbortSignal.timeout(JOB_REQUEST_TIMEOUT_MS));
        created.push(job.job_id);
      }
      return created;
    },
    onSuccess: () => cache.invalidateQueries({ queryKey: ["g2-results", executionId] }),
    retry: false,
  });
  if (!warningIds.length && !confirmAll.data?.length) return null;
  return (
    <Space orientation="vertical">
      {warningIds.length > 0 && (
        <Button
          type="primary"
          disabled={confirmAll.isPending}
          onClick={() => {
            confirmAll.mutate(warningIds);
          }}
        >
          一键确认全部待入库（{warningIds.length}）
        </Button>
      )}
      {confirmAll.data && confirmAll.data.length > 0 && (
        <Alert type="success" title={`已批量提交 ${String(confirmAll.data.length)} 个入库作业`} />
      )}
      {confirmAll.error && <DiagnosticCard failure={toFailureView(confirmAll.error)} />}
    </Space>
  );
}

function BatchRetryAction({
  recoverable,
  onSubmitted,
}: {
  recoverable: readonly { taskKey: string; action: RecoveryAction; sourceId: string }[];
  onSubmitted: (job: RecoveryJob) => Promise<void>;
}) {
  const client = useAccountClient();
  const retryAll = useMutation({
    mutationFn: async (
      items: readonly { taskKey: string; action: RecoveryAction; sourceId: string }[],
    ) => {
      for (const item of items) {
        const job = required(
          (
            await client.POST(`/api/agibot-workflows/tasks/{job_id}/${item.action}`, {
              params: { path: { job_id: item.sourceId } },
              signal: AbortSignal.timeout(JOB_REQUEST_TIMEOUT_MS),
            })
          ).data,
        );
        await onSubmitted({ taskKey: item.taskKey, jobId: job.job_id, action: item.action });
      }
    },
    retry: false,
  });
  if (!recoverable.length) return null;
  return (
    <Space orientation="vertical">
      <Button
        disabled={retryAll.isPending}
        onClick={() => {
          retryAll.mutate(recoverable);
        }}
      >
        一键重试全部失败任务（{recoverable.length}）
      </Button>
      {retryAll.error && <DiagnosticCard failure={toFailureView(retryAll.error)} />}
    </Space>
  );
}

function BatchTaskActions({
  executionId,
  tasks,
  onSubmitted,
}: {
  executionId: string;
  tasks: readonly ResultData[];
  onSubmitted: (job: RecoveryJob) => Promise<void>;
}) {
  const warningIds = tasks
    .filter((t) => t.status === "awaiting_warning" && Boolean(t.ingest_preview_id))
    .map((t) => t.ingest_preview_id as string);
  const recoverable = tasks.flatMap<{
    taskKey: string;
    action: RecoveryAction;
    sourceId: string;
  }>((t) => {
    if (t.recheck_job_id) {
      return [{ taskKey: t.task_key, action: "recheck", sourceId: t.recheck_job_id }];
    }
    if (t.retry_job_id) {
      return [{ taskKey: t.task_key, action: "retry", sourceId: t.retry_job_id }];
    }
    return [];
  });
  return (
    <Space orientation="vertical">
      <BatchConfirmAction executionId={executionId} warningIds={warningIds} />
      <BatchRetryAction recoverable={recoverable} onSubmitted={onSubmitted} />
    </Space>
  );
}

function TaskRecovery({
  task,
  onSubmitted,
}: {
  task: ResultData;
  onSubmitted: (job: RecoveryJob) => Promise<void>;
}) {
  const client = useAccountClient();
  // 同一旧作业的复验和重跑会争用授权，两个按钮共享提交状态；其他任务可以继续提交。
  const recovery = useMutation({
    mutationFn: async ({ action, sourceId }: { action: RecoveryAction; sourceId: string }) =>
      required(
        (
          await client.POST(`/api/agibot-workflows/tasks/{job_id}/${action}`, {
            params: { path: { job_id: sourceId } },
            signal: AbortSignal.timeout(JOB_REQUEST_TIMEOUT_MS),
          })
        ).data,
      ),
    onSuccess: (job, { action }) =>
      onSubmitted({ taskKey: task.task_key, jobId: job.job_id, action }),
    retry: false,
  });
  function button(action: RecoveryAction, sourceId: string | null | undefined, label: string) {
    return sourceId ? (
      <Button
        disabled={recovery.isPending || recovery.isSuccess}
        onClick={() => {
          recovery.mutate({ action, sourceId });
        }}
      >
        {label}
      </Button>
    ) : null;
  }
  return (
    <>
      <Space>
        {button("recheck", task.recheck_job_id, "复验已有暂存并入库")}
        {button("retry", task.retry_job_id, "重新清洗并入库")}
      </Space>
      {recovery.error && <DiagnosticCard failure={toFailureView(recovery.error)} />}
    </>
  );
}

function Result({ task: t, children }: { task: ResultData; children: ReactNode }) {
  const checkItems = t.checks.flatMap(([subset, check]) =>
    typeof subset === "string" && check && typeof check !== "string"
      ? [
          {
            key: subset,
            label: `${subset} · ${check.result}`,
            children: (
              <Flex vertical gap="small">
                {check.layers.map((layer) => (
                  <Typography.Text key={layer.name}>
                    {layer.name}：{layer.result} {layer.diagnostics.map((d) => d.actual).join("，")}
                  </Typography.Text>
                ))}
              </Flex>
            ),
          },
        ]
      : [],
  );
  return (
    <section>
      <Card size="small" title={`${t.task_key}：${labels[t.status]}`}>
        <Flex vertical gap="small">
          {t.dataset_id && (
            <Link to="/datasets" search={{ q: t.dataset_id }}>
              {t.dataset_id}
            </Link>
          )}
          {t.ingest_preview_id && <JobLink id={t.ingest_preview_id}>查看入库检查</JobLink>}
          {checkItems.length > 0 && <Collapse size="small" items={checkItems} />}
          {children}
          {t.status === "awaiting_warning" && t.ingest_preview_id && (
            <ApproveWarning id={t.ingest_preview_id} />
          )}
          {t.diagnostics.map((d, i) => (
            <Typography.Text key={i}>{d.actual}</Typography.Text>
          ))}
        </Flex>
      </Card>
    </section>
  );
}
function ApproveWarning({ id }: { id: string }): ReactElement {
  const client = useAccountClient();
  const approve = useMutation({
    mutationFn: () => confirmIngest(client, id, AbortSignal.timeout(JOB_REQUEST_TIMEOUT_MS)),
    retry: false,
  });
  return (
    <>
      <Button
        disabled={approve.isPending || approve.isSuccess}
        onClick={() => {
          approve.mutate();
        }}
      >
        确认检查警告并入库
      </Button>
      {approve.data && <JobLink id={approve.data.job_id}>查看入库作业</JobLink>}
      {approve.error && <DiagnosticCard failure={toFailureView(approve.error)} />}
    </>
  );
}
