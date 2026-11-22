// 详情页只提交策略和服务端报告引用，作业编号与确认状态由服务端生成。
import { useState, type ReactElement } from "react";
import { Button, Radio, Space } from "antd";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useAccountClient } from "../accounts/runtime";
import { confirmIngest } from "../api/conversionIngest";
import { boundedRequest } from "../api/_request";
import { JOB_REQUEST_TIMEOUT_MS, JOB_POLL_INTERVAL_MS, type Job } from "../api/jobs";
import type { components } from "../api/schema";
import { useJobAction } from "../jobs/_actions";
import { useJob } from "../jobs/queries";
import { isJobTerminal, jobStatusLabel } from "../jobs/progress";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";

export type DepthPolicy = "keep" | "remove";

export interface WorkflowDetailProps {
  /** 当前详情的登记编号；不从用户表单读取路径、任务或型号。 */
  readonly datasetId: string;
}

/**
 * 展示显式深度选择、全量报告、整份确认和逐任务入库状态，不提供区间或子集编辑器。
 * @param props - 当前已登记数据集详情；两工具共用同一入口。
 * @returns 准备中只示进度；完成后按任务、原集展示会裁、仅报告、阻断、原时间及保留帧。
 * @throws 无；登记不适用、报告过期或作业失败显示服务端诊断。
 * @sideEffects 仅显式操作提交预览或确认；未选深度不预览，零可执行任务不确认。
 * @timeSemantics 改选深度使旧报告不可确认；展示服务端快照，不用裁后播放时间代替源时间。
 */
export function AgibotWorkflow(props: WorkflowDetailProps): ReactElement {
  const [depth, setDepth] = useState<DepthPolicy>();
  return (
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
      <Preview
        key={props.datasetId + ":" + (depth ?? "")}
        datasetId={props.datasetId}
        depth={depth}
      />
    </Space>
  );
}

function required<T>(data: T | undefined): T {
  if (data === undefined) throw new Error("缺少工作流响应");
  return data;
}

function Preview({
  datasetId,
  depth,
}: WorkflowDetailProps & { depth: DepthPolicy | undefined }): ReactElement {
  const client = useAccountClient();
  const submission = useJobAction(
    (selected: DepthPolicy, signal) =>
      boundedRequest(signal, JOB_REQUEST_TIMEOUT_MS, async (bounded) =>
        required(
          (
            await client.POST("/api/agibot-workflows/datasets/{dataset_id}/preview", {
              params: { path: { dataset_id: datasetId } },
              body: { depth: selected },
              signal: bounded,
            })
          ).data,
        ),
      ),
    false,
  );
  return (
    <>
      <Button
        aria-label="预览"
        disabled={!depth || submission.isPending}
        onClick={() => {
          if (depth) submission.mutate(depth);
        }}
      >
        预览
      </Button>
      {submission.error && <DiagnosticCard failure={toFailureView(submission.error)} />}
      {submission.data ? (
        <PreviewJob key={submission.data.job_id} id={submission.data.job_id} />
      ) : (
        <Button disabled>确认整份报告</Button>
      )}
    </>
  );
}

function completed(job?: Job): boolean {
  return (
    job?.summary?.outcome === "succeeded" || job?.summary?.outcome === "succeeded_with_warnings"
  );
}

function PreviewJob({ id }: { id: string }): ReactElement {
  const job = useJob(id);
  const client = useAccountClient();
  const report = useQuery({
    queryKey: ["agibot", id, "report"],
    enabled: completed(job.data),
    retry: false,
    queryFn: ({ signal }) =>
      boundedRequest(signal, JOB_REQUEST_TIMEOUT_MS, async (bounded) =>
        required(
          (
            await client.GET("/api/agibot-workflows/{preview_job_id}/report", {
              params: { path: { preview_job_id: id } },
              signal: bounded,
            })
          ).data,
        ),
      ),
  });
  if (report.data) return <Report view={report.data} />;
  const error = job.error ?? report.error;
  return (
    <>
      {error && <DiagnosticCard failure={toFailureView(error)} />}
      {job.data && isJobTerminal(job.data) ? (
        <JobResult job={job.data} />
      ) : (
        <p>准备中 {job.data?.progress?.stage_name}</p>
      )}
      <Button disabled>确认整份报告</Button>
    </>
  );
}

function JobResult({ job }: { job: Job }): ReactElement {
  return (
    <p>
      {jobStatusLabel(job)}{" "}
      <Link to="/jobs/$jobId" params={{ jobId: job.job_id }}>
        查看作业 {job.job_id}
      </Link>
    </p>
  );
}

function Report({ view }: { view: components["schemas"]["ReportView"] }): ReactElement {
  const client = useAccountClient();
  const id = view.report.preview_job_id;
  const confirmation = useJobAction<string>(
    (digest, signal) =>
      boundedRequest(signal, JOB_REQUEST_TIMEOUT_MS, async (bounded) =>
        required(
          (
            await client.POST("/api/agibot-workflows/{preview_job_id}/confirm", {
              params: { path: { preview_job_id: id } },
              body: { report_sha256: digest },
              signal: bounded,
            })
          ).data,
        ),
      ),
    false,
  );
  return (
    <>
      <p>
        预览 #{id} · {view.report.version} · 可执行任务 {view.report.executable_ids.length} 个
      </p>
      <p>登记范围：{view.report.source.sources.map((s) => s.relative_path).join("、")}</p>
      {view.report.tasks.map((task) => (
        <section key={task.task_id}>
          <h3>
            任务 {task.task_id} · {task.task_name}
          </h3>
          <p>
            {task.preparation} · {task.robot_model} ·{" "}
            {task.depth_action === "keep" ? "保留深度" : "去除深度"} · 拟名{" "}
            {task.output_dir ?? "待定"}
          </p>
          <p>
            裁前 {task.before_frames ?? "未知"} 帧，计划裁后 {task.after_frames ?? "未知"} 帧
          </p>
          {task.blockers.map((d, i) => (
            <p key={i}>预览阻断：{d.actual}</p>
          ))}
          {task.episodes.map((ep) => (
            <details key={ep.source_episode_id}>
              <summary>
                原集 {ep.source_episode_id} · {ep.before_frames ?? "未知"} →{" "}
                {ep.after_frames ?? "未知"} 帧
              </summary>
              {ep.blockers.map((d, i) => (
                <p key={i}>阻断：{d.actual}</p>
              ))}
              {ep.intervals.map((v, i) => (
                <p key={i}>
                  {v.action === "cut" ? "会裁" : "仅报告"} [{v.first}, {v.last}] · 源时间{" "}
                  {v.start_ns} 至 {v.end_ns} ns · {v.reason}
                </p>
              ))}
              <p>保留原帧：{ep.kept_indices?.join(", ") ?? "无可执行计划"}</p>
            </details>
          ))}
        </section>
      ))}
      <Button
        disabled={
          !view.report.executable_ids.length || confirmation.isPending || !!confirmation.data
        }
        onClick={() => {
          confirmation.mutate(view.report_sha256);
        }}
      >
        确认整份报告
      </Button>
      {confirmation.error && <DiagnosticCard failure={toFailureView(confirmation.error)} />}
      {confirmation.data && <Execution preview={id} confirm={confirmation.data.job_id} />}
    </>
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
  return (
    <>
      {error && <DiagnosticCard failure={toFailureView(error)} />}
      {job.data && <JobResult job={job.data} />}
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
