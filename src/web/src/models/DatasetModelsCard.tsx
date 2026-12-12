// 数据集详情页嵌入的轻量卡片：「模型架构准入与关联权重」（支持快速检查、打开审核抽屉与权重反查跳转）。
import "./models.css";
import { useState, type ReactElement } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Alert, Button, Card, Space, Tag, Typography } from "antd";
import type { DatasetArchCheck, ModelWeight } from "../api/models";
import { toFailureView } from "../api/problems";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { formatBytes } from "../datasets/formatBytes";
import { InlineJobProgressBanner } from "../jobs/InlineJobProgressBanner";
import { useDatasetModelSummary, useModelJobFeedback, useSubmitDatasetArchChecks } from "./queries";
import {
  AutoVerdictTag,
  FreshnessTag,
  PipelineDecisionTag,
  WeightDiskStatusTag,
  WeightKindTag,
} from "./badges";
import { ReviewDrawer } from "./ReviewDrawer";

export interface DatasetModelsCardProps {
  /** 数据集永久编号；为空时不请求后端。 */
  readonly datasetId: string | null;
  /** 当前入口路径，供审核抽屉内回跳定位。 */
  readonly entryPath: string;
  /** 可选回调：在详情页内直接展开原文件查看器。 */
  readonly onOpenFileViewer?: () => void;
}

/** 在数据集详情页展示该数据集在各模型架构下的准入结论与关联权重列表。 */
export function DatasetModelsCard({
  datasetId,
  entryPath,
  onOpenFileViewer,
}: DatasetModelsCardProps): ReactElement | null {
  const queryClient = useQueryClient();
  const summaryQuery = useDatasetModelSummary(datasetId, Boolean(datasetId));
  const submitCheck = useSubmitDatasetArchChecks();
  const [reviewArchId, setReviewArchId] = useState<number | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [syncedDatasetId, setSyncedDatasetId] = useState<string | null>(datasetId);
  if (syncedDatasetId !== datasetId) {
    setSyncedDatasetId(datasetId);
    setNotice(null);
  }
  const jobFeedback = useModelJobFeedback((_settled, succeeded) => {
    void summaryQuery.refetch();
    void queryClient.invalidateQueries({ queryKey: ["models"] });
    if (succeeded) {
      setNotice("快速准入检查作业已完成，已自动刷新最新准入结论。");
    } else {
      setNotice(null);
    }
  }, datasetId);

  if (!datasetId) return null;

  // 防御校验：兼容历史测试替身未配置 /api/models/datasets/*/summary 时不崩溃。
  const raw = summaryQuery.data as
    { readonly checks?: unknown; readonly weights?: unknown } | undefined;
  const checks: readonly DatasetArchCheck[] = Array.isArray(raw?.checks)
    ? (raw.checks as DatasetArchCheck[])
    : [];
  const weights: readonly ModelWeight[] = Array.isArray(raw?.weights)
    ? (raw.weights as ModelWeight[])
    : [];

  function handleQuickCheck(archId: number, archName: string): void {
    if (!datasetId) return;
    setNotice(null);
    submitCheck.mutate(
      { archId, payload: { dataset_ids: [datasetId], deep: false } },
      {
        onSuccess: (job) => {
          jobFeedback.trackSubmittedJob(job);
          setNotice(`已提交「${archName}」快速准入检查作业（#${job.job_id}）。`);
        },
      },
    );
  }

  return (
    <section aria-label="模型架构准入与关联权重" className="browser-detail-section">
      <Card
        size="small"
        className="models-dataset-card"
        title="模型架构准入与关联权重"
        extra={
          <Link className="models-action-link" to="/models" search={{ tab: "admission" }}>
            前往模型与权重
          </Link>
        }
      >
        <div className="models-stack">
          {notice && <Alert type="success" showIcon title={notice} />}
          {jobFeedback.bannerJob && (
            <InlineJobProgressBanner
              job={jobFeedback.bannerJob}
              labelPrefix="快速准入检查"
              onClose={jobFeedback.failedSettledJob ? jobFeedback.clearJobFeedback : undefined}
            />
          )}
          {jobFeedback.failedSettledJob && jobFeedback.failedSettledJob.diagnostics.length > 0 && (
            <JobDiagnosticCard job={jobFeedback.failedSettledJob} />
          )}
          {submitCheck.error && <DiagnosticCard failure={toFailureView(submitCheck.error)} />}
          {summaryQuery.error && <DiagnosticCard failure={toFailureView(summaryQuery.error)} />}

          <div className="models-dataset-grid">
            <div className="models-soft-panel">
              <div className="models-panel-head">
                <Typography.Text strong>各架构准入结论</Typography.Text>
                <span className="models-step-pill-note">{String(checks.length)} 个架构</span>
              </div>
              {summaryQuery.isPending ? (
                <div className="models-sub-caption">正在加载模型准入与关联权重…</div>
              ) : checks.length === 0 ? (
                <div className="models-sub-caption">暂无已启用的模型架构准入记录。</div>
              ) : (
                <div className="models-stack">
                  {checks.map((item) => (
                    <div key={item.arch_id} className="models-dataset-row">
                      <Space size="small" wrap>
                        <Typography.Text strong>{item.arch_name}</Typography.Text>
                        <Tag className="models-mono">v{String(item.current_spec_version)}</Tag>
                        <AutoVerdictTag verdict={item.auto_verdict} />
                        <FreshnessTag freshness={item.freshness} />
                        <PipelineDecisionTag decision={item.pipeline_decision} />
                        {item.subset_total > 0 && (
                          <span className="models-sub-caption models-mono">
                            子集 {String(item.subset_passed + item.subset_warned)}/
                            {String(item.subset_total)}
                          </span>
                        )}
                      </Space>
                      <Space size="small" wrap>
                        <Button
                          size="small"
                          loading={
                            submitCheck.isPending && submitCheck.variables.archId === item.arch_id
                          }
                          onClick={() => {
                            handleQuickCheck(item.arch_id, item.arch_name);
                          }}
                        >
                          快速检查
                        </Button>
                        <Button
                          size="small"
                          type="primary"
                          ghost
                          onClick={() => {
                            setReviewArchId(item.arch_id);
                          }}
                        >
                          审核抽屉
                        </Button>
                      </Space>
                    </div>
                  ))}
                </div>
              )}
            </div>

            <div className="models-soft-panel">
              <div className="models-panel-head">
                <Space size="small">
                  <Typography.Text strong>关联权重</Typography.Text>
                  <span className="models-step-pill-note">{String(weights.length)} 个</span>
                </Space>
                <Link className="models-action-link" to="/models" search={{ tab: "weights" }}>
                  查看全部权重
                </Link>
              </div>
              {weights.length === 0 ? (
                <div className="models-sub-caption">暂无使用该数据集训练的已登记权重。</div>
              ) : (
                <div className="models-stack">
                  {weights.map((weight) => {
                    const weightSearch =
                      weight.arch_id != null
                        ? { tab: "weights" as const, archId: weight.arch_id }
                        : { tab: "weights" as const };
                    return (
                      <div key={weight.weight_id} className="models-dataset-row">
                        <Space size="small" wrap>
                          <Link to="/models" search={weightSearch}>
                            {weight.name}
                          </Link>
                          <Tag>{weight.arch_name ?? "独立模型"}</Tag>
                          <WeightKindTag kind={weight.weight_kind} />
                          <WeightDiskStatusTag status={weight.disk_status} />
                          <span className="models-sub-caption models-mono">
                            {formatBytes(weight.size_bytes)}
                          </span>
                        </Space>
                        <Link className="models-action-link" to="/models" search={weightSearch}>
                          在权重仓库查看 →
                        </Link>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
        </div>
      </Card>

      <ReviewDrawer
        open={reviewArchId !== null}
        archId={reviewArchId}
        datasetId={datasetId}
        entryPath={entryPath}
        onOpenFileViewer={onOpenFileViewer}
        onClose={() => {
          setReviewArchId(null);
        }}
      />
    </section>
  );
}
