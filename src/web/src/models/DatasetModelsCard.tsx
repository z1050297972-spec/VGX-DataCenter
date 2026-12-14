// 数据集详情只反查关联权重，架构不参与数据集检查。
import "./models.css";
import type { ReactElement } from "react";
import { Link } from "@tanstack/react-router";
import { Card, Space, Tag } from "antd";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { formatBytes } from "../datasets/formatBytes";
import { useDatasetModelSummary } from "./queries";
import { WeightDiskStatusTag, WeightKindTag } from "./badges";

export function DatasetModelsCard({
  datasetId,
}: {
  readonly datasetId: string | null;
}): ReactElement | null {
  const summary = useDatasetModelSummary(datasetId);
  if (!datasetId) return null;
  const weights = summary.data?.weights ?? [];
  return (
    <section aria-label="关联权重" className="browser-detail-section">
      <Card
        size="small"
        className="models-dataset-card"
        title="关联权重"
        loading={summary.isPending}
        extra={
          <Link className="models-action-link" to="/models" search={{ tab: "weights" }}>
            查看全部权重
          </Link>
        }
      >
        {summary.error ? (
          <DiagnosticCard failure={toFailureView(summary.error)} />
        ) : weights.length === 0 ? (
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
      </Card>
    </section>
  );
}
