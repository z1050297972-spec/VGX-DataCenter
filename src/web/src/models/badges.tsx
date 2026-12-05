// 模型管理模块共用的状态标签与辅助判定函数（M2-B）。
import type { ReactElement } from "react";
import { Tag } from "antd";
import {
  ARCH_DIR_STATUS_LABELS,
  ARCH_STATUS_LABELS,
  AUTO_VERDICT_LABELS,
  FRESHNESS_LABELS,
  PIPELINE_DECISION_LABELS,
  WEIGHT_DISK_STATUS_LABELS,
  WEIGHT_KIND_LABELS,
  WEIGHT_STATUS_LABELS,
  type ArchDirStatus,
  type ArchStatus,
  type AutoVerdict,
  type FreshnessStatus,
  type PipelineDecision,
  type WeightDiskStatus,
  type WeightKind,
  type WeightStatus,
} from "../api/models";
import type { StorageRoot } from "../api/storage";

/** 判断存储根是否可用于绑定模型权重（仅限 model_weights / mixed 且可写）。 */
export function isWritableWeightRoot(root: StorageRoot): boolean {
  return (root.usage_kind === "model_weights" || root.usage_kind === "mixed") && root.writable;
}

/** 判断新鲜度状态是否属于需要重检的过期态。 */
export function isStaleFreshness(freshness: FreshnessStatus): boolean {
  return freshness === "stale_data" || freshness === "stale_spec" || freshness === "stale_both";
}

/** 安全复制文本到剪贴板，在非 HTTPS 或无 clipboard API 环境下静默降级返回 false。 */
export async function copyTextToClipboard(text: string): Promise<boolean> {
  const clipboard =
    typeof navigator !== "undefined" ? (navigator.clipboard as Clipboard | undefined) : undefined;
  if (!clipboard) return false;
  try {
    await clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

/** 渲染架构目录物理状态标签。 */
export function ArchDirStatusTag({ status }: { readonly status: ArchDirStatus }): ReactElement {
  const colorMap: Record<ArchDirStatus, string | undefined> = {
    ready: "success",
    pending_create: "processing",
    missing: "error",
    offline: "warning",
  };
  return <Tag color={colorMap[status]}>{ARCH_DIR_STATUS_LABELS[status]}</Tag>;
}

/** 渲染架构启用/停用状态标签。 */
export function ArchStatusTag({ status }: { readonly status: ArchStatus }): ReactElement {
  return (
    <Tag color={status === "active" ? "success" : "default"}>{ARCH_STATUS_LABELS[status]}</Tag>
  );
}

/** 渲染数据集自动准入结论标签。 */
export function AutoVerdictTag({ verdict }: { readonly verdict: AutoVerdict }): ReactElement {
  const colorMap: Record<AutoVerdict, string | undefined> = {
    pass: "success",
    partial_pass: "warning",
    warning: "warning",
    fail: "error",
    error: "error",
    unchecked: "default",
  };
  return <Tag color={colorMap[verdict]}>{AUTO_VERDICT_LABELS[verdict]}</Tag>;
}

/** 渲染核验结果新鲜度 / 过期角标。 */
export function FreshnessTag({ freshness }: { readonly freshness: FreshnessStatus }): ReactElement {
  const colorMap: Record<FreshnessStatus, string | undefined> = {
    fresh: "success",
    unchecked: "default",
    stale_data: "warning",
    stale_spec: "orange",
    stale_both: "error",
    dataset_removed: "error",
  };
  return <Tag color={colorMap[freshness]}>{FRESHNESS_LABELS[freshness]}</Tag>;
}

/** 渲染人工准入放行结论标签。 */
export function PipelineDecisionTag({
  decision,
}: {
  readonly decision: PipelineDecision;
}): ReactElement {
  const colorMap: Record<PipelineDecision, string | undefined> = {
    pending_review: "default",
    ready: "success",
    needs_adaptation: "warning",
    rejected: "error",
  };
  return <Tag color={colorMap[decision]}>{PIPELINE_DECISION_LABELS[decision]}</Tag>;
}

/** 渲染权重类型标签。 */
export function WeightKindTag({ kind }: { readonly kind: WeightKind }): ReactElement {
  const colorMap: Record<WeightKind, string | undefined> = {
    base: "blue",
    pretrain: "geekblue",
    posttrain: "purple",
    teacher: "cyan",
    other: "default",
  };
  return <Tag color={colorMap[kind]}>{WEIGHT_KIND_LABELS[kind]}</Tag>;
}

/** 渲染权重磁盘观测状态标签。 */
export function WeightDiskStatusTag({
  status,
}: {
  readonly status: WeightDiskStatus;
}): ReactElement {
  const colorMap: Record<WeightDiskStatus, string | undefined> = {
    present: "success",
    transferring: "warning",
    missing: "error",
    offline: "orange",
    unchecked: "default",
  };
  return <Tag color={colorMap[status]}>{WEIGHT_DISK_STATUS_LABELS[status]}</Tag>;
}

/** 渲染权重台账生命周期状态标签。 */
export function WeightStatusTag({ status }: { readonly status: WeightStatus }): ReactElement {
  const colorMap: Record<WeightStatus, string | undefined> = {
    active: "success",
    archived: "default",
    retired: "error",
  };
  return <Tag color={colorMap[status]}>{WEIGHT_STATUS_LABELS[status]}</Tag>;
}
