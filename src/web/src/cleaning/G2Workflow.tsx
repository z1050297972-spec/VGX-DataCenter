// 详情页展示不可编辑的冻结报告；警告须单独确认才可入库。
import { useState, type ReactElement } from "react";
import type { DatasetDetail } from "../api/datasets";

import { useMutation, useQuery } from "@tanstack/react-query";
import { useAccountClient } from "../accounts/runtime";
import { confirmIngest } from "../api/conversionIngest";
import { getJob, JOB_REQUEST_TIMEOUT_MS } from "../api/jobs";
import type { components } from "../api/schema";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";

type Report = components["schemas"]["FrozenReport"];
type Depth = Report["depth"];
const labels = {
  blocked: "预览阻断",
  failed: "执行失败",
  awaiting_warning: "等待入库警告确认",
  ingested: "已入库",
} as const;
function useStatus(jobId: string) {
  const client = useAccountClient();
  return useQuery({
    queryKey: ["g2-job", jobId],
    enabled: !!jobId,
    queryFn: ({ signal }) => getJob({ client, jobId, signal, payload: undefined }),
    refetchInterval: (q) =>
      q.state.data?.ended_at ||
      ["completed", "interrupted", "cancelled"].includes(q.state.data?.state ?? "")
        ? false
        : 1500,
    retry: false,
  });
}
interface Props {
  readonly detail: DatasetDetail;
}

function usePreview(dataset: string) {
  const [id, setId] = useState("");
  const status = useStatus(id);
  const client = useAccountClient();
  const submit = useMutation({
    mutationFn: async (choice: Depth) => {
      const { data } = await client.POST("/api/agibot-workflows/datasets/{dataset_id}/previews", {
        params: { path: { dataset_id: dataset } },
        body: { depth: choice },
        signal: AbortSignal.timeout(JOB_REQUEST_TIMEOUT_MS),
      });
      if (!data) throw new Error("预览未提交");
      return data.job_id;
    },
    onSuccess: setId,
    retry: false,
  });
  const report = useQuery({
    queryKey: ["g2-report", id],
    enabled: status.data?.state === "completed" && status.data.summary?.outcome !== "failed",
    retry: false,
    queryFn: async ({ signal }) => {
      const { data } = await client.GET("/api/agibot-workflows/previews/{preview_id}", {
        params: { path: { preview_id: id } },
        signal,
      });
      if (!data) throw new Error("报告未冻结");
      return data as Report;
    },
  });
  const frozen = report.data?.dataset_id === dataset ? report.data : undefined;
  return { id, setId, status, submit, report, frozen };
}

function useConfirmation(id: string) {
  const [confirmId, setConfirmId] = useState("");
  const confirmed = useStatus(confirmId);
  const client = useAccountClient();
  const confirm = useMutation({
    mutationFn: async (digest: string) => {
      const { data } = await client.POST("/api/agibot-workflows/previews/{preview_id}/confirm", {
        params: { path: { preview_id: id } },
        body: { digest },
        signal: AbortSignal.timeout(JOB_REQUEST_TIMEOUT_MS),
      });
      if (!data) throw new Error("确认未提交");
      return data.job_id;
    },
    onSuccess: setConfirmId,
    retry: false,
  });
  const execution = useQuery({
    queryKey: ["g2-execution", confirmId],
    enabled: confirmed.data?.state === "completed",
    queryFn: async ({ signal }) =>
      (
        await client.GET("/api/agibot-workflows/confirmations/{job_id}/execution", {
          params: { path: { job_id: confirmId } },
          signal,
        })
      ).data ?? null,
    retry: false,
  });
  return { confirmId, setConfirmId, confirmed, confirm, execution };
}

function useResults(executionId: string | null | undefined) {
  const client = useAccountClient();
  return useQuery({
    queryKey: ["g2-tasks", executionId],
    enabled: !!executionId,
    queryFn: async ({ signal }) =>
      (
        await client.GET("/api/agibot-workflows/executions/{job_id}/tasks", {
          params: { path: { job_id: executionId ?? "" } },
          signal,
        })
      ).data ?? [],
    refetchInterval: 3000,
    retry: false,
  });
}

type Preview = ReturnType<typeof usePreview>;
type Confirmation = ReturnType<typeof useConfirmation>;

/**
 * 呈现自动匹配 World 2026 的统一详情操作与整份报告。
 * @param props - 当前登记详情；不接受子集、任务、型号、Episode、区间或存储根覆盖值。
 * @returns 默认未选深度的表单、准备进度、任务→子集→集的冻结计划及逐任务实际状态。
 * @throws 无；读取或提交失败在页面显示平台诊断，不把缺相机标为已复核。
 * @sideEffects 仅经平台 API 提交 keep/remove、按报告身份取六路图，并提交整份摘要；不直读文件。
 * @timeSemantics 准备中及零可执行任务禁确认；确认意向未复验不算执行许可，入库警告另行确认。
 */
export function G2Workflow(props: Props): ReactElement {
  const preview = usePreview(props.detail.entry.dataset_id ?? "");
  const confirmation = useConfirmation(preview.id);
  const results = useResults(confirmation.execution.data);
  const failure = [
    preview.submit.error,
    preview.report.error,
    preview.status.error,
    confirmation.confirm.error,
    confirmation.confirmed.error,
    confirmation.execution.error,
    results.error,
  ].find(Boolean);
  return (
    <section aria-label="World 2026 清洗">
      <h3>World 2026 清洗</h3>
      <PreviewForm preview={preview} confirmation={confirmation} />
      <PreviewProgress preview={preview} />
      {preview.frozen && <Plan report={preview.frozen} />}
      <ConfirmReport frozen={preview.frozen} confirmation={confirmation} />
      {failure && <DiagnosticCard failure={toFailureView(failure)} />}
      {results.data?.map((t) => (
        <Result key={t.task_key} task={t} />
      ))}
    </section>
  );
}

function PreviewForm({ preview, confirmation }: { preview: Preview; confirmation: Confirmation }) {
  const [depth, setDepth] = useState<Depth | null>(null);
  const { submit, setId } = preview;
  const { confirm, setConfirmId } = confirmation;
  const busy = submit.isPending || confirm.isPending;
  function clearReport() {
    setId("");
    setConfirmId("");
    confirm.reset();
  }
  return (
    <>
      <fieldset disabled={busy}>
        <legend>深度策略</legend>
        {(["keep", "remove"] as const).map((v) => (
          <label key={v}>
            <input
              type="radio"
              name="g2-depth"
              checked={depth === v}
              onChange={() => {
                setDepth(v);
                clearReport();
              }}
            />
            {v === "keep" ? "保留深度" : "去除深度"}
          </label>
        ))}
      </fieldset>
      <button
        type="button"
        disabled={!depth || busy}
        onClick={() => {
          if (depth) {
            clearReport();
            submit.mutate(depth);
          }
        }}
      >
        生成整份预览
      </button>
    </>
  );
}

function PreviewProgress({ preview }: { preview: Preview }) {
  const { id, frozen, status } = preview;
  if (!id || frozen) return null;
  return (
    <p>
      {status.data?.summary?.outcome === "failed" ? "预览失败" : "正在准备预览"}{" "}
      {status.data?.progress?.stage_name}
    </p>
  );
}

function ConfirmReport({
  frozen,
  confirmation,
}: {
  frozen: Report | undefined;
  confirmation: Confirmation;
}) {
  const { confirmId, confirm } = confirmation;
  const executable = frozen?.tasks.some((t) => t.executable);
  const canConfirm = executable && !confirmId && !confirm.isPending && !confirm.error;
  return (
    <>
      {frozen && !executable && <p>没有可执行任务</p>}
      <button
        type="button"
        disabled={!canConfirm}
        onClick={() => {
          if (frozen) confirm.mutate(frozen.digest);
        }}
      >
        确认整份报告
      </button>
      <ConfirmProgress confirmation={confirmation} />
      {confirm.error && <p>确认未生效，请重新预览</p>}
    </>
  );
}
function ConfirmProgress({ confirmation }: { confirmation: Confirmation }) {
  const { confirmId, execution, confirmed } = confirmation;
  if (!confirmId || execution.data) return null;
  return (
    <p>
      {confirmed.data?.summary?.outcome === "failed"
        ? "确认复验失败，请重新预览"
        : "正在复验整份报告"}
    </p>
  );
}
type ResultData = NonNullable<ReturnType<typeof useResults>["data"]>[number];

function Result({ task: t }: { task: ResultData }) {
  return (
    <section>
      <h4>
        {t.task_key}：{labels[t.status]}
      </h4>
      {t.dataset_id && <p>{t.dataset_id}</p>}
      {t.ingest_preview_id && <a href={"/jobs/" + t.ingest_preview_id}>查看入库检查</a>}
      {t.checks.map(
        ([subset, check]) =>
          typeof subset === "string" &&
          check &&
          typeof check !== "string" && (
            <details key={subset}>
              <summary>
                {subset} · {check.result}
              </summary>
              {check.layers.map((layer) => (
                <p key={layer.name}>
                  {layer.name}：{layer.result} {layer.diagnostics.map((d) => d.actual).join("，")}
                </p>
              ))}
            </details>
          ),
      )}
      {t.status === "awaiting_warning" && t.ingest_preview_id && (
        <ApproveWarning id={t.ingest_preview_id} />
      )}
      {t.diagnostics.map((d, i) => (
        <p key={i}>{d.actual}</p>
      ))}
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
      <button
        type="button"
        disabled={approve.isPending || approve.isSuccess}
        onClick={() => {
          approve.mutate();
        }}
      >
        确认检查警告并入库
      </button>
      {approve.data && <a href={"/jobs/" + approve.data.job_id}>查看入库作业</a>}
      {approve.error && <DiagnosticCard failure={toFailureView(approve.error)} />}
    </>
  );
}
function Plan({ report }: { report: Report }): ReactElement {
  return (
    <>
      <p>输出 {report.version}</p>
      {report.diagnostics.map((d, i) => (
        <p key={i}>{d.actual}</p>
      ))}
      {report.tasks.map((t) => (
        <section key={t.task_key}>
          <h4>
            {t.task_key} → {t.proposed_dir ?? "无法命名"}
          </h4>
          <p>
            {t.depth_action} · {t.executable ? "可执行" : "预览阻断"}
          </p>
          {t.diagnostics.map((d, i) => (
            <p key={i}>{d.actual}</p>
          ))}
          {t.subsets.map((s) => (
            <section key={s.relative_dir}>
              <h5>{s.relative_dir}</h5>
              {s.diagnostics.map((d, i) => (
                <p key={i}>{d.actual}</p>
              ))}
              {s.episodes.map((e) => (
                <details open key={e.source_episode}>
                  <summary>
                    原集 {e.source_episode} · {e.status} · {e.before ?? "未知"} →{" "}
                    {e.after ?? "未知"} 帧
                  </summary>
                  <p>保留原帧：{e.kept?.join(", ") ?? "未知"}</p>
                  {e.diagnostics.map((d, i) => (
                    <p key={i}>{d.actual}</p>
                  ))}
                  {e.intervals.map((v, i) => (
                    <section key={i}>
                      <p>
                        {v.action === "cut" ? "会裁" : v.action === "blocked" ? "阻断" : "仅报告"}：
                        {v.reason} [{v.first}, {v.last}] · {v.source_seconds.join(" – ")} 秒
                      </p>
                      {v.sheet_id && (
                        <img
                          loading="lazy"
                          alt="六路复核图"
                          src={`/api/agibot-workflows/previews/${report.preview_id}/${report.digest}/sheets/${encodeURIComponent(v.sheet_id)}`}
                        />
                      )}
                      {v.diagnostics.map((d, n) => (
                        <p key={n}>{d.actual}</p>
                      ))}
                    </section>
                  ))}
                </details>
              ))}
            </section>
          ))}
        </section>
      ))}
    </>
  );
}
