// Alpha 详情只传登记编号、原帧区间和冻结摘要；所有转换及重冻结均由 worker 完成。
import { useState, type ReactElement } from "react";
import {
  Alert,
  Button,
  Card,
  Collapse,
  Flex,
  InputNumber,
  Progress,
  Radio,
  Select,
  Space,
  Switch,
  Tag,
  Typography,
} from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useAccountClient } from "../accounts/runtime";
import { confirmIngest } from "../api/conversionIngest";
import { boundedRequest } from "../api/_request";
import { getJob, JOB_REQUEST_TIMEOUT_MS, JOB_POLL_INTERVAL_MS, type Job } from "../api/jobs";
import type { components } from "../api/schema";
import { useJobAction } from "../jobs/_actions";
import { useJob } from "../jobs/queries";
import { isJobTerminal, jobStatusLabel } from "../jobs/progress";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import {
  useWorkflowDestination,
  WorkflowDestinationFields,
  type WorkflowDestinationState,
} from "./_workflowDestination";
import "./cleaning.css";

export type DepthPolicy = "keep" | "remove";
type Schema = components["schemas"];
type Task = Schema["WorkflowReport"]["tasks"][number];
type EpisodePlan = Task["episodes"][number];
type Edit = Schema["EpisodeIntervalEdit"];
type Range = Schema["CutRange"];

export interface WorkflowDetailProps {
  /** 已登记的 Alpha 数据集编号。 */
  readonly datasetId: string;
}

/**
 * 从登记索引恢复 Alpha 工作流，允许在确认前按原帧调整裁剪区间。
 * @param props - 数据集详情的登记编号。
 * @returns 任务选择、准备进度、冻结报告及逐任务执行状态。
 * @throws 无；请求和作业错误由诊断卡片展示。
 * @sideEffects 读取任务索引和最近作业，显式操作提交预览、编辑或确认。
 * @timeSemantics 活动作业每秒轮询，编辑成功后重新获取完整报告与摘要。
 */
export function AgibotWorkflow(props: WorkflowDetailProps): ReactElement {
  return <Detail key={props.datasetId} datasetId={props.datasetId} />;
}

function required<T>(value: T | undefined): T {
  if (value === undefined) throw new Error("缺少工作流响应");
  return value;
}

function buildPreviewPayload(
  depth: DepthPolicy,
  subset: boolean,
  ids: string[],
  outputRoot: string | undefined,
): Schema["PreviewBody"] {
  return {
    depth,
    ...(subset ? { task_ids: ids } : {}),
    ...(outputRoot ? { output_root: outputRoot } : {}),
  };
}

function canStartPreview(
  pending: boolean,
  subset: boolean,
  ids: string[],
  ready: boolean,
): boolean {
  return Boolean(!pending && (!subset || ids.length) && ready);
}

function Detail({ datasetId }: WorkflowDetailProps): ReactElement {
  const client = useAccountClient();
  const [depth, setDepth] = useState<DepthPolicy>("keep");
  const [subset, setSubset] = useState(false);
  const [ids, setIds] = useState<string[]>([]);
  const [autoConfirm, setAutoConfirm] = useState(false);
  const [submittedAutoConfirm, setSubmittedAutoConfirm] = useState(false);
  const [restore, setRestore] = useState(true);
  const destination = useWorkflowDestination("agibot_world_alpha");
  const params = { path: { dataset_id: datasetId } };
  const latest = useQuery({
    queryKey: ["alpha-latest", datasetId],
    retry: false,
    gcTime: 0,
    queryFn: ({ signal }) =>
      boundedRequest(signal, JOB_REQUEST_TIMEOUT_MS, async (s) =>
        required(
          (
            await client.GET("/api/agibot-workflows/datasets/{dataset_id}/alpha-latest", {
              params,
              signal: s,
            })
          ).data,
        ),
      ),
  });
  const tasks = useQuery({
    queryKey: ["alpha-tasks", datasetId],
    retry: false,
    queryFn: ({ signal }) =>
      boundedRequest(signal, JOB_REQUEST_TIMEOUT_MS, async (s) =>
        required(
          (
            await client.GET("/api/agibot-workflows/datasets/{dataset_id}/alpha-tasks", {
              params,
              signal: s,
            })
          ).data,
        ),
      ),
  });
  const submission = useJobAction<Schema["PreviewBody"]>(
    (body, signal) =>
      boundedRequest(signal, JOB_REQUEST_TIMEOUT_MS, async (s) =>
        required(
          (
            await client.POST("/api/agibot-workflows/datasets/{dataset_id}/preview", {
              params,
              body,
              signal: s,
            })
          ).data,
        ),
      ),
    false,
  );
  const clear = () => {
    setRestore(false);
    setSubmittedAutoConfirm(false);
    submission.reset();
  };
  const restored = restore && !submission.data ? latest.data : undefined;
  const id = submission.data?.job_id ?? restored?.preview_job_id;
  const canPreview = canStartPreview(submission.isPending, subset, ids, destination.ready);
  const submitPreview = () => {
    setRestore(false);
    setSubmittedAutoConfirm(autoConfirm);
    submission.mutate({
      ...buildPreviewPayload(depth, subset, ids, destination.outputRoot),
      ...(autoConfirm
        ? {
            auto_confirm: true,
            ...(destination.targetDir ? { target_dir: destination.targetDir } : {}),
          }
        : {}),
    });
  };
  return (
    <Flex vertical gap="middle" className="cleaning-workbench">
      <Radio.Group aria-label="深度策略" value={depth} disabled={submission.isPending}>
        {(["keep", "remove"] as const).map((policy) => (
          <Radio
            key={policy}
            value={policy}
            onChange={() => {
              clear();
              setDepth(policy);
            }}
          >
            {policy === "keep" ? "保留深度" : "去除深度"}
          </Radio>
        ))}
      </Radio.Group>
      {tasks.data && (
        <TaskSelector
          tasks={tasks.data}
          subset={subset}
          pending={submission.isPending}
          ids={ids}
          setSubset={setSubset}
          setIds={setIds}
          clear={clear}
        />
      )}
      <WorkflowDestinationFields
        destination={destination}
        disabled={submission.isPending}
        sampleSuffix="<任务名称>/{data, meta, videos}"
      />
      <Space>
        <Switch
          aria-label="预览完成后自动确认并执行入库"
          checked={autoConfirm}
          disabled={submission.isPending}
          onChange={(checked) => {
            setAutoConfirm(checked);
          }}
        />
        <span>预览完成后自动确认并执行入库</span>
      </Space>
      <Button aria-label="预览" disabled={!canPreview} onClick={submitPreview}>
        预览
      </Button>
      {[submission.error, latest.error, tasks.error].map(
        (error, i) => error && <DiagnosticCard key={i} failure={toFailureView(error)} />,
      )}
      {id && (
        <PreviewJob
          key={id}
          datasetId={datasetId}
          id={id}
          autoConfirm={Boolean(submission.data) && submittedAutoConfirm}
          restored={restored}
          destination={destination}
        />
      )}
    </Flex>
  );
}

function TaskSelector({
  tasks,
  subset,
  pending,
  ids,
  setSubset,
  setIds,
  clear,
}: {
  tasks: Schema["AlphaTaskItem"][];
  subset: boolean;
  pending: boolean;
  ids: string[];
  setSubset: (value: boolean) => void;
  setIds: (ids: string[]) => void;
  clear: () => void;
}): ReactElement {
  return (
    <Space wrap>
      <Button
        type={subset ? "default" : "primary"}
        disabled={pending}
        onClick={() => {
          clear();
          setSubset(false);
        }}
      >
        全量任务（共 {tasks.length} 个）
      </Button>
      <Button
        type={subset ? "primary" : "default"}
        disabled={!tasks.length || pending}
        onClick={() => {
          clear();
          setSubset(true);
        }}
      >
        指定任务
      </Button>
      {subset && (
        <Select
          mode="multiple"
          aria-label="选择任务"
          className="cleaning-task-select"
          placeholder="搜索任务号或名称"
          showSearch={{ optionFilterProp: "label" }}
          value={ids}
          options={tasks.map((t) => ({
            value: t.task_id,
            label: [t.task_id, t.task_name, t.robot_model].filter(Boolean).join(" · "),
          }))}
          onChange={(v: string[]) => {
            clear();
            setIds(v);
          }}
        />
      )}
    </Space>
  );
}

function completed(job?: Job): boolean {
  return (
    job?.summary?.outcome === "succeeded" || job?.summary?.outcome === "succeeded_with_warnings"
  );
}

function JobResult({ job }: { job: Job }): ReactElement {
  return (
    <>
      <p>
        {jobStatusLabel(job)}{" "}
        <Link to="/jobs/$jobId" params={{ jobId: job.job_id }}>
          查看作业 {job.job_id}
        </Link>
      </p>
      <JobDiagnosticCard job={job} />
    </>
  );
}

function useRelatedJob(edit: string | undefined | null) {
  const client = useAccountClient();
  return useQuery({
    queryKey: ["jobs", "detail", edit],
    enabled: !!edit,
    retry: false,
    queryFn: ({ signal }) =>
      getJob({ client, jobId: required(edit ?? undefined), payload: undefined, signal }),
    refetchInterval: (q) =>
      q.state.data && isJobTerminal(q.state.data) ? false : JOB_POLL_INTERVAL_MS,
  });
}

function active(id: string | null | undefined, job?: Job): boolean {
  return !!id && (!job || !isJobTerminal(job));
}

function Errors({ errors }: { errors: (Error | null)[] }): ReactElement {
  return (
    <>
      {errors.map((error, i) => error && <DiagnosticCard key={i} failure={toFailureView(error)} />)}
    </>
  );
}

function shouldLookupAlphaConfirm(
  autoConfirm: boolean,
  job: Job | undefined,
  view: Schema["ReportView"] | undefined,
  restoredConfirm: string | null | undefined,
): boolean {
  if (!completed(job) || restoredConfirm) return false;
  const triggered =
    autoConfirm || job?.parameters.auto_confirm === true || view?.confirmed === true;
  if (!triggered) return false;
  return !view || view.confirmed || view.report.executable_ids.length > 0;
}

function useAlphaAutoConfirm(input: {
  datasetId: string;
  id: string;
  autoConfirm: boolean;
  job: Job | undefined;
  view: Schema["ReportView"] | undefined;
  restoredConfirm: string | null | undefined;
}) {
  const client = useAccountClient();
  const enabled = shouldLookupAlphaConfirm(
    input.autoConfirm,
    input.job,
    input.view,
    input.restoredConfirm,
  );
  const query = useQuery({
    queryKey: [
      "alpha-latest",
      input.datasetId,
      "auto-confirm",
      input.id,
      Boolean(input.view?.confirmed),
    ],
    enabled,
    retry: false,
    gcTime: 0,
    queryFn: ({ signal }) =>
      boundedRequest(signal, JOB_REQUEST_TIMEOUT_MS, async (s) =>
        required(
          (
            await client.GET("/api/agibot-workflows/datasets/{dataset_id}/alpha-latest", {
              params: { path: { dataset_id: input.datasetId } },
              signal: s,
            })
          ).data,
        ),
      ),
  });
  const confirmId =
    input.restoredConfirm ??
    (query.data?.preview_job_id === input.id ? query.data.confirm_job_id : null) ??
    null;
  return { confirmId, error: query.error };
}

function PreviewJob({
  datasetId,
  id,
  autoConfirm,
  restored,
  destination,
}: {
  datasetId: string;
  id: string;
  autoConfirm: boolean;
  restored: Schema["AlphaLatest"] | undefined;
  destination: WorkflowDestinationState;
}): ReactElement {
  const job = useJob(id);
  const client = useAccountClient();
  const params = { path: { preview_job_id: id } };
  const matchedRestored = restored?.preview_job_id === id ? restored : undefined;
  const save = useJobAction<Schema["EditIntervalsBody"]>(
    (body, signal) =>
      boundedRequest(signal, JOB_REQUEST_TIMEOUT_MS, async (s) =>
        required(
          (
            await client.POST("/api/agibot-workflows/{preview_job_id}/edit-intervals", {
              params,
              body,
              signal: s,
            })
          ).data,
        ),
      ),
    false,
  );
  const edit = save.data?.job_id ?? matchedRestored?.edit_job_id;
  const editJob = useRelatedJob(edit);
  const report = useQuery({
    queryKey: ["agibot", id, "report", completed(editJob.data) ? edit : null],
    enabled: completed(job.data),
    retry: false,
    gcTime: 0,
    queryFn: ({ signal }) =>
      boundedRequest(signal, JOB_REQUEST_TIMEOUT_MS, async (s) =>
        required(
          (await client.GET("/api/agibot-workflows/{preview_job_id}/report", { params, signal: s }))
            .data,
        ),
      ),
  });
  // 开启 auto_confirm 或报告已标记确认但本地尚无 confirm_job_id 时，主动回查 alpha-latest 接管自动确认作业。
  const autoConfirmState = useAlphaAutoConfirm({
    datasetId,
    id,
    autoConfirm,
    job: job.data,
    view: report.data,
    restoredConfirm: matchedRestored?.confirm_job_id,
  });
  const locked = save.isPending || active(edit, editJob.data);
  return (
    <>
      <Errors
        errors={[job.error, save.error, editJob.error, report.error, autoConfirmState.error]}
      />
      {editJob.data && <JobResult job={editJob.data} />}
      {report.data ? (
        <Report
          key={report.data.report_sha256}
          view={report.data}
          locked={locked}
          restoredConfirm={autoConfirmState.confirmId}
          destination={destination}
          save={(edits) => {
            save.mutate({ report_sha256: report.data.report_sha256, edits });
          }}
        />
      ) : (
        <Preparation id={id} job={job.data} />
      )}
    </>
  );
}

function Preparation({ id, job }: { id: string; job: Job | undefined }): ReactElement {
  const progress = job?.progress;
  return job && isJobTerminal(job) ? (
    <JobResult job={job} />
  ) : (
    <Space orientation="vertical">
      <Tag>准备中 {progress?.stage_name}</Tag>
      {progress && (
        <span>
          {progress.done} / {progress.total ?? "未知"} {progress.unit}
        </span>
      )}
      {progress?.total != null && progress.total > 0 && (
        <Progress percent={Math.round((100 * progress.done) / progress.total)} />
      )}
      <Link to="/jobs/$jobId" params={{ jobId: id }}>
        查看作业 {id}
      </Link>
    </Space>
  );
}

function compact(frames: number[] | null): string {
  if (!frames) return "无可执行计划";
  if (!frames.length) return "0 帧";
  const parts: string[] = [];
  for (let start = 0; start < frames.length;) {
    let end = start;
    while (end + 1 < frames.length && frames[end + 1] === Number(frames[end]) + 1) end++;
    parts.push(
      start === end ? String(frames[start]) : String(frames[start]) + "–" + String(frames[end]),
    );
    start = end + 1;
  }
  return parts.join(", ") + "（共 " + String(frames.length) + " 帧）";
}

function Report({
  view,
  locked,
  restoredConfirm,
  destination,
  save,
}: {
  view: Schema["ReportView"];
  locked: boolean;
  restoredConfirm: string | null;
  destination: WorkflowDestinationState;
  save: (edits: Edit[]) => void;
}): ReactElement {
  const client = useAccountClient();
  const { report } = view;
  const id = report.preview_job_id;
  const [only, setOnly] = useState(false);
  const [drafts, setDrafts] = useState(new Map<string, Edit>());
  const confirm = useJobAction<Schema["ConfirmBody"]>(
    (body, signal) =>
      boundedRequest(signal, JOB_REQUEST_TIMEOUT_MS, async (s) =>
        required(
          (
            await client.POST("/api/agibot-workflows/{preview_job_id}/confirm", {
              params: { path: { preview_job_id: id } },
              body,
              signal: s,
            })
          ).data,
        ),
      ),
    false,
  );
  const confirmId = confirm.data?.job_id ?? restoredConfirm;
  const confirmJob = useRelatedJob(confirmId);
  const frozen = [
    view.confirmed,
    completed(confirmJob.data),
    active(confirmId, confirmJob.data),
  ].some(Boolean);
  const unavailable = [locked, confirm.isPending, frozen].some(Boolean);
  const dirty = drafts.size > 0;
  const total = (field: "before_frames" | "after_frames") =>
    report.tasks.every((t) => t[field] != null)
      ? report.tasks.reduce((n, t) => n + (t[field] ?? 0), 0)
      : "部分未知";
  return (
    <>
      <Space wrap>
        <Tag>总任务 {report.tasks.length}</Tag>
        <Tag>可执行 {report.executable_ids.length}</Tag>
        <Tag>预览已阻断 {report.tasks.length - report.executable_ids.length}</Tag>
        <Tag>
          裁前 {total("before_frames")} → 裁后 {total("after_frames")} 帧
        </Tag>
      </Space>
      <p>
        预览 #{id} · {report.version} · {report.depth === "keep" ? "保留深度" : "去除深度"}
      </p>
      <Collapse
        size="small"
        items={[
          {
            key: "sources",
            label: `登记范围（${String(report.source.sources.length)} 个来源）`,
            children: (
              <Typography.Text>
                {report.source.sources.map((s) => s.relative_path).join("、") || "无"}
              </Typography.Text>
            ),
          },
        ]}
      />
      <label>
        <Switch checked={only} onChange={setOnly} /> 仅看有裁剪/有问题
      </label>
      {report.tasks.map((task) => {
        const excluded = task.episodes.filter((ep) => ep.blockers.length > 0).length;
        const kept = task.episodes.length - excluded;
        return (
          <Card key={task.task_id} size="small" title={`任务 ${task.task_id} · ${task.task_name}`}>
            <Flex vertical gap="small">
              <Typography.Text type="secondary">
                {task.preparation} · {task.robot_model} · 拟名 {task.output_dir ?? "待定"}
              </Typography.Text>
              <Typography.Text>
                裁前 {task.before_frames ?? "未知"} 帧，计划裁后 {task.after_frames ?? "未知"} 帧
                {excluded > 0 && !task.blockers.length
                  ? ` · 保留 ${String(kept)} 集，已自动剔除 ${String(excluded)} 集`
                  : ""}
              </Typography.Text>
              {task.blockers.map((d, i) => (
                <Alert key={i} type="error" title={`预览阻断：${d.actual}`} />
              ))}
              {task.episodes.map((ep) => {
                const key = task.task_id + "/" + ep.source_episode_id;
                if (only && !drafts.has(key) && !hasIssues(ep, task)) return null;
                return (
                  <Episode
                    key={key}
                    ep={ep}
                    draft={drafts.get(key)}
                    editable={!frozen && report.executable_ids.includes(task.task_id)}
                    disabled={unavailable}
                    update={(next) => {
                      setDrafts((previous) => {
                        const updated = new Map(previous);
                        if (next === null) updated.delete(key);
                        else
                          updated.set(key, {
                            task_id: task.task_id,
                            source_episode_id: ep.source_episode_id,
                            cut_ranges: next,
                          });
                        return updated;
                      });
                    }}
                  />
                );
              })}
            </Flex>
          </Card>
        );
      })}
      {dirty && (
        <Space>
          <Alert type="warning" title="有未保存的区间调整" />
          <Button
            disabled={locked}
            onClick={() => {
              save(Array.from(drafts.values()));
            }}
          >
            保存区间调整并重新冻结
          </Button>
          <Button
            disabled={locked}
            onClick={() => {
              setDrafts(new Map());
            }}
          >
            重置修改
          </Button>
        </Space>
      )}
      <Button
        disabled={!report.executable_ids.length || dirty || unavailable || !destination.ready}
        onClick={() => {
          confirm.mutate({
            report_sha256: view.report_sha256,
            ...(destination.outputRoot ? { output_root: destination.outputRoot } : {}),
            ...(destination.targetDir ? { target_dir: destination.targetDir } : {}),
          });
        }}
      >
        确认整份报告
      </Button>
      {confirm.error && <DiagnosticCard failure={toFailureView(confirm.error)} />}
      {confirmId && <Execution preview={id} confirm={confirmId} />}
    </>
  );
}

function hasIssues(ep: EpisodePlan, task: Task): boolean {
  return Boolean(ep.intervals.length || ep.blockers.length || task.blockers.length);
}

function Episode({
  ep,
  draft,
  editable,
  disabled,
  update,
}: {
  ep: EpisodePlan;
  draft: Edit | undefined;
  editable: boolean;
  disabled: boolean;
  update: (cuts: Range[] | null) => void;
}): ReactElement {
  const original: Range[] = ep.intervals
    .filter((i) => i.action === "cut")
    .map((i) => [i.first, i.last]);
  const ranges = draft?.cut_ranges ?? original;
  const change = (next: Range[]) => {
    update(JSON.stringify(next) === JSON.stringify(original) ? null : next);
  };
  const label =
    ep.blockers.length > 0
      ? `原集 ${ep.source_episode_id} · 已自动剔除（不参与转换）`
      : `原集 ${ep.source_episode_id} · ${String(ep.before_frames ?? "未知")} → ${String(ep.after_frames ?? "未知")} 帧`;
  return (
    <Collapse
      size="small"
      items={[
        {
          key: ep.source_episode_id,
          label,
          children: (
            <Flex vertical gap="small">
              {ep.blockers.map((d, i) => (
                <Alert key={i} type="error" title={`阻断：${d.actual}`} />
              ))}
              {ep.intervals.map((v, i) => (
                <Typography.Text key={i}>
                  {v.action === "cut" ? "会裁" : "仅报告"} [{v.first}, {v.last}] · 源时间{" "}
                  {(v.start_ns / 1e9).toFixed(2)} s – {(v.end_ns / 1e9).toFixed(2)} s · {v.start_ns}{" "}
                  至 {v.end_ns} ns · {v.reason}
                </Typography.Text>
              ))}
              <Typography.Text type="secondary">
                保留原帧：{compact(ep.kept_indices)}
              </Typography.Text>
              {editable && !ep.blockers.length && (
                <Card size="small" type="inner" title="编辑裁剪区间">
                  <Flex vertical gap="small">
                    {ranges.map(([a, b], i) => (
                      <Space key={i} wrap>
                        <InputNumber
                          aria-label="起始帧"
                          disabled={disabled}
                          value={a}
                          min={0}
                          precision={0}
                          onChange={(n) => {
                            if (n !== null) change(ranges.map((r, j) => (j === i ? [n, b] : r)));
                          }}
                        />
                        <InputNumber
                          aria-label="结束帧"
                          disabled={disabled}
                          value={b}
                          min={0}
                          precision={0}
                          onChange={(n) => {
                            if (n !== null) change(ranges.map((r, j) => (j === i ? [a, n] : r)));
                          }}
                        />
                        <Button
                          aria-label="移除"
                          disabled={disabled}
                          onClick={() => {
                            change(ranges.filter((_, j) => i !== j));
                          }}
                        >
                          移除
                        </Button>
                      </Space>
                    ))}
                    <Space wrap>
                      {ep.intervals
                        .filter((v) => v.action === "report")
                        .map((v) => (
                          <Button
                            key={v.first}
                            disabled={disabled}
                            onClick={() => {
                              change(
                                [...ranges, [v.first, v.last] as Range].sort((a, b) => a[0] - b[0]),
                              );
                            }}
                          >
                            加入裁剪 [{v.first}, {v.last}]
                          </Button>
                        ))}
                      <Button
                        disabled={disabled}
                        onClick={() => {
                          const n = (ranges.at(-1)?.[1] ?? -1) + 1;
                          change([...ranges, [n, n]]);
                        }}
                      >
                        + 新增裁剪区间
                      </Button>
                    </Space>
                  </Flex>
                </Card>
              )}
            </Flex>
          ),
        },
      ]}
    />
  );
}

const labels = {
  ingested: "已成功入库",
  blocked: "预览阻断",
  failed: "运行失败",
  awaiting_warning: "待入库警告确认",
  ingest_pending: "等待转换、检查或入库",
};
function Execution({ preview, confirm }: { preview: string; confirm: string }): ReactElement {
  const job = useJob(confirm);
  const client = useAccountClient();
  const tasks = useQuery<components["schemas"]["TaskOutcome"][]>({
    queryKey: ["agibot", preview, "tasks"],
    enabled: completed(job.data),
    retry: false,
    refetchInterval: (q) =>
      q.state.data?.every((t) => ["ingested", "failed", "blocked"].includes(t.status))
        ? false
        : JOB_POLL_INTERVAL_MS,
    queryFn: ({ signal }) =>
      boundedRequest(signal, JOB_REQUEST_TIMEOUT_MS, async (s) =>
        required(
          (
            await client.GET("/api/agibot-workflows/{preview_job_id}/tasks", {
              params: { path: { preview_job_id: preview } },
              signal: s,
            })
          ).data,
        ),
      ),
  });
  const error = job.error ?? tasks.error;
  const progress = job.data && !isJobTerminal(job.data) ? job.data.progress : null;
  const warningIds = (tasks.data ?? [])
    .filter((t) => t.status === "awaiting_warning" && Boolean(t.check_job_id))
    .map((t) => t.check_job_id as string);
  return (
    <>
      {error && <DiagnosticCard failure={toFailureView(error)} />}
      {job.data ? (
        <>
          <JobResult job={job.data} />
          {progress && (
            <Space orientation="vertical">
              <span>
                {progress.stage_name} · {progress.done} / {progress.total ?? "未知"} {progress.unit}
              </span>
              {progress.total != null && progress.total > 0 && (
                <Progress percent={Math.round((100 * progress.done) / progress.total)} />
              )}
            </Space>
          )}
        </>
      ) : (
        !error && (
          <p>
            正在查询确认作业{" "}
            <Link to="/jobs/$jobId" params={{ jobId: confirm }}>
              查看作业 {confirm}
            </Link>
          </p>
        )
      )}
      <BatchWarningConfirm preview={preview} checkIds={warningIds} />
      {tasks.data?.map((t) => (
        <section key={t.task_id}>
          任务 {t.task_id} · {labels[t.status]} {t.diagnostics.map((d) => d.actual).join("；")}
          {t.status === "awaiting_warning" && t.check_job_id && (
            <WarningConfirmation checkId={t.check_job_id} />
          )}
          {t.check?.layers.flatMap((layer) =>
            layer.diagnostics.map((d, i) => (
              <span key={`${layer.name}-${String(i)}`}>
                {layer.name}：{d.actual}{" "}
              </span>
            )),
          )}
        </section>
      ))}
    </>
  );
}

function BatchWarningConfirm({
  preview,
  checkIds,
}: {
  preview: string;
  checkIds: readonly string[];
}): ReactElement | null {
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
    onSuccess: () => cache.invalidateQueries({ queryKey: ["agibot", preview, "tasks"] }),
    retry: false,
  });
  if (!checkIds.length && !confirmAll.data?.length) return null;
  return (
    <Space orientation="vertical">
      {checkIds.length > 0 && (
        <Button
          type="primary"
          disabled={confirmAll.isPending}
          onClick={() => {
            confirmAll.mutate(checkIds);
          }}
        >
          一键确认全部待入库（{checkIds.length}）
        </Button>
      )}
      {confirmAll.data && confirmAll.data.length > 0 && (
        <Alert type="success" title={`已批量提交 ${String(confirmAll.data.length)} 个入库作业`} />
      )}
      {confirmAll.error && <DiagnosticCard failure={toFailureView(confirmAll.error)} />}
    </Space>
  );
}

// 警告确认只带独立检查作业编号，避免将整批确认凭据用于发布。
function WarningConfirmation({ checkId }: { checkId: string }): ReactElement {
  const client = useAccountClient();
  const apply = useJobAction<string>((id, signal) => confirmIngest(client, id, signal), false);
  return (
    <>
      <Button
        disabled={apply.isPending || !!apply.data}
        onClick={() => {
          apply.mutate(checkId);
        }}
      >
        确认此任务的入库警告
      </Button>
      {apply.error && <DiagnosticCard failure={toFailureView(apply.error)} />}
      {apply.data && (
        <Link to="/jobs/$jobId" params={{ jobId: apply.data.job_id }}>
          查看入库作业
        </Link>
      )}
    </>
  );
}
