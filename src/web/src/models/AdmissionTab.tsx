// Tab 2 · 数据准入矩阵：架构筛选、批量/过期重检、ACL 过滤清单导出/落盘送往 L4 工具与审核抽屉。
import { useState, type Key, type ReactElement } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Empty,
  Flex,
  Input,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import {
  AUTO_VERDICT_LABELS,
  PIPELINE_DECISION_LABELS,
  type AdmissionMatrixItem,
  type AdmissionMatrixResult,
  type AutoVerdict,
  type ModelArchitecture,
  type PassedManifestExport,
  type PipelineDecision,
  type SavedManifestResult,
} from "../api/models";
import { toFailureView } from "../api/problems";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { InlineJobProgressBanner } from "../jobs/InlineJobProgressBanner";
import {
  useAutoReviewDatasetArchChecks,
  useExportModelPassedManifest,
  useModelAdmissionMatrix,
  useModelArchitectures,
  useModelJobFeedback,
  useSaveModelPassedManifest,
  useSubmitDatasetArchChecks,
} from "./queries";
import {
  AutoVerdictTag,
  FreshnessTag,
  PipelineDecisionTag,
  copyTextToClipboard,
  isStaleFreshness,
} from "./badges";
import { AdmissionGuidePanel } from "./AdmissionGuide";
import { ReviewDrawer } from "./ReviewDrawer";
import {
  ARCH_CHECK_BATCH_LIMIT,
  chunkDatasetIds,
  downloadManifestJson,
  downloadReleaseInputTsv,
} from "./manifestExport";

const VERDICT_OPTIONS = (Object.keys(AUTO_VERDICT_LABELS) as AutoVerdict[]).map((value) => ({
  value,
  label: AUTO_VERDICT_LABELS[value],
}));

const DECISION_OPTIONS = (Object.keys(PIPELINE_DECISION_LABELS) as PipelineDecision[]).map(
  (value) => ({
    value,
    label: PIPELINE_DECISION_LABELS[value],
  }),
);

// 保存至服务器后一键送往 L4 工具（lingbot_pretrain_utils）的 3 个下游模式快捷入口。
const L4_MANIFEST_TOOL_LINKS = [
  { mode: "verify_group", label: "前往 L4 管线验收（verify_group）" },
  { mode: "norm_stats", label: "前往计算归一化统计（norm_stats）" },
  { mode: "export_txt", label: "前往导出 .txt 清单（export_txt）" },
] as const;

interface SavedManifestView {
  readonly result: SavedManifestResult;
  readonly passOnly: boolean;
  readonly onlyReady: boolean;
  readonly excludeStale: boolean;
}

function buildMatrixColumns(handlers: {
  readonly busy: boolean;
  readonly onReview: (datasetId: string) => void;
  readonly onQuickCheck: (row: AdmissionMatrixItem) => void;
}): ColumnsType<AdmissionMatrixItem> {
  return [
    {
      title: "数据集名称 / ID",
      key: "dataset",
      render: (_, row) => (
        <div className="models-cell-stack">
          <Space size="small" wrap>
            <Typography.Text strong>{row.dataset_name}</Typography.Text>
            {row.dataset_removed && <Tag color="error">已移除</Tag>}
          </Space>
          <span className="models-sub-caption models-mono">
            {row.dataset_id}
            {row.robot_model ? ` · ${row.robot_model}` : ""}
            {row.fps !== null ? ` · ${String(row.fps)} FPS` : ""}
          </span>
        </div>
      ),
    },
    {
      title: "子集通过率",
      key: "subsets",
      render: (_, row) =>
        row.subset_total > 0 ? (
          <div className="models-cell-stack">
            <span className="models-mono">
              {String(row.subset_passed + row.subset_warned)}/{String(row.subset_total)}
            </span>
            <span className="models-sub-caption">
              过 {String(row.subset_passed)} · 警 {String(row.subset_warned)} · 败{" "}
              {String(row.subset_failed)}
              {row.subset_skipped_offline > 0
                ? ` · 离线跳过 ${String(row.subset_skipped_offline)}`
                : ""}
            </span>
          </div>
        ) : (
          <Typography.Text type="secondary">-</Typography.Text>
        ),
    },
    {
      title: "自动结论",
      key: "auto_verdict",
      render: (_, row) => <AutoVerdictTag verdict={row.auto_verdict} />,
    },
    {
      title: "新鲜度 / 过期角标",
      key: "freshness",
      render: (_, row) => <FreshnessTag freshness={row.freshness} />,
    },
    {
      title: "人工准入结论",
      key: "decision",
      render: (_, row) => (
        <Flex vertical gap={2}>
          <PipelineDecisionTag decision={row.pipeline_decision} />
          {row.reviewed_by_name && (
            <span className="models-sub-caption">审核：{row.reviewed_by_name}</span>
          )}
        </Flex>
      ),
    },
    {
      title: "操作",
      key: "actions",
      render: (_, row) => (
        <Space size="small" wrap>
          <Button
            size="small"
            type="primary"
            ghost
            onClick={() => {
              handlers.onReview(row.dataset_id);
            }}
          >
            审核抽屉
          </Button>
          <Button
            size="small"
            disabled={row.dataset_removed || handlers.busy}
            onClick={() => {
              handlers.onQuickCheck(row);
            }}
          >
            快速检查
          </Button>
        </Space>
      ),
    },
  ];
}

function resolveEffectiveArch(
  architectures: readonly ModelArchitecture[],
  chosenArchId: number | null,
): ModelArchitecture | null {
  return (
    architectures.find((item) => item.arch_id === chosenArchId) ??
    architectures.find((item) => item.status === "active") ??
    architectures[0] ??
    null
  );
}

function collectStaleDatasetIds(items: readonly AdmissionMatrixItem[]): string[] {
  return items
    .filter((item) => !item.dataset_removed && isStaleFreshness(item.freshness))
    .map((item) => item.dataset_id);
}

function collectUncheckedDatasetIds(items: readonly AdmissionMatrixItem[]): string[] {
  return items
    .filter(
      (item) =>
        !item.dataset_removed &&
        (item.freshness === "unchecked" || item.auto_verdict === "unchecked"),
    )
    .map((item) => item.dataset_id);
}

function collectAutoReviewableDatasetIds(items: readonly AdmissionMatrixItem[]): string[] {
  return items
    .filter(
      (item) =>
        !item.dataset_removed &&
        item.pipeline_decision === "pending_review" &&
        item.subset_skipped_offline === 0 &&
        (item.auto_verdict === "pass" ||
          item.auto_verdict === "warning" ||
          item.auto_verdict === "fail" ||
          item.auto_verdict === "partial_pass"),
    )
    .map((item) => item.dataset_id);
}

function buildMatrixFilterPayload(state: {
  readonly onlyStale: boolean;
  readonly autoVerdict: AutoVerdict | undefined;
  readonly pipelineDecision: PipelineDecision | undefined;
  readonly searchText: string;
  readonly includeRemoved: boolean;
}) {
  return {
    only_stale: state.onlyStale,
    auto_verdict: state.autoVerdict ?? null,
    pipeline_decision: state.pipelineDecision ?? null,
    search: state.searchText.trim() || null,
    include_removed: state.includeRemoved,
  };
}

function formatManifestExportNotice(manifest: PassedManifestExport): string {
  return `已导出通过子集清单（${String(manifest.dataset_count)} 个数据集 / ${String(manifest.subset_count)} 个通过子集，已按当前账号存储根权限过滤并附带 data_signature 与导出时间戳）。`;
}

function useSyncedChosenArch(
  initialArchId: number | undefined,
): [number | null, (next: number | null) => void] {
  const [syncedPropArchId, setSyncedPropArchId] = useState<number | undefined>(initialArchId);
  const [chosenArchId, setChosenArchId] = useState<number | null>(initialArchId ?? null);
  if (syncedPropArchId !== initialArchId) {
    setSyncedPropArchId(initialArchId);
    setChosenArchId(initialArchId ?? null);
  }
  return [chosenArchId, setChosenArchId];
}

function AdmissionJobFeedback({
  feedback,
}: {
  readonly feedback: ReturnType<typeof useModelJobFeedback>;
}): ReactElement | null {
  if (!feedback.bannerJob) return null;
  return (
    <>
      <InlineJobProgressBanner
        job={feedback.bannerJob}
        labelPrefix="准入检测"
        onClose={feedback.failedSettledJob ? feedback.clearJobFeedback : undefined}
      />
      {feedback.failedSettledJob && feedback.failedSettledJob.diagnostics.length > 0 && (
        <JobDiagnosticCard job={feedback.failedSettledJob} />
      )}
    </>
  );
}

export interface AdmissionTabProps {
  readonly initialArchId?: number;
  readonly onArchIdChange?: (archId: number | undefined) => void;
}

/** Tab 2：模型架构数据准入矩阵与审核工作台。 */
export function AdmissionTab({ initialArchId, onArchIdChange }: AdmissionTabProps): ReactElement {
  const queryClient = useQueryClient();
  const archQuery = useModelArchitectures(true);
  const architectures = archQuery.data?.items ?? [];

  const [chosenArchId, setChosenArchId] = useSyncedChosenArch(initialArchId);
  const activeArch = resolveEffectiveArch(architectures, chosenArchId);
  const effectiveArchId = activeArch?.arch_id ?? null;

  const [onlyStale, setOnlyStale] = useState(false);
  const [autoVerdict, setAutoVerdict] = useState<AutoVerdict | undefined>(undefined);
  const [pipelineDecision, setPipelineDecision] = useState<PipelineDecision | undefined>(undefined);
  const [searchText, setSearchText] = useState("");
  const [includeRemoved, setIncludeRemoved] = useState(false);

  const [selectedRowKeys, setSelectedRowKeys] = useState<Key[]>([]);
  const [manifestOnlyReady, setManifestOnlyReady] = useState(false);
  const [manifestExcludeStale, setManifestExcludeStale] = useState(false);
  const [manifestPassOnly, setManifestPassOnly] = useState(false);
  const [manifestOnlySelected, setManifestOnlySelected] = useState(true);
  const [batchSubmitting, setBatchSubmitting] = useState(false);
  const [savedManifest, setSavedManifest] = useState<SavedManifestView | null>(null);
  const [copiedManifestPath, setCopiedManifestPath] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [reviewDatasetId, setReviewDatasetId] = useState<string | null>(null);

  const jobFeedback = useModelJobFeedback((_settled, succeeded) => {
    void queryClient.invalidateQueries({ queryKey: ["models"] });
    if (succeeded) {
      setNotice("准入检测作业已完成，已刷新矩阵结果。");
    } else {
      setNotice(null);
    }
  });

  const matrixQuery = useModelAdmissionMatrix(
    effectiveArchId,
    buildMatrixFilterPayload({
      onlyStale,
      autoVerdict,
      pipelineDecision,
      searchText,
      includeRemoved,
    }),
    effectiveArchId !== null,
    jobFeedback.isJobActive,
  );

  const submitChecks = useSubmitDatasetArchChecks();
  const autoReviewChecks = useAutoReviewDatasetArchChecks();
  const exportManifest = useExportModelPassedManifest();
  const saveManifest = useSaveModelPassedManifest();

  const items = matrixQuery.data?.items ?? [];
  const staleDatasetIds = collectStaleDatasetIds(items);
  const uncheckedDatasetIds = collectUncheckedDatasetIds(items);
  const autoReviewableIds = collectAutoReviewableDatasetIds(items);
  const selectedDatasetIds = selectedRowKeys.map(String);
  const exportDatasetIds =
    selectedDatasetIds.length > 0 && manifestOnlySelected ? selectedDatasetIds : undefined;
  const submittingChecks = batchSubmitting || submitChecks.isPending;

  async function triggerChecks(
    datasetIds: readonly string[],
    deep: boolean,
    label: string,
  ): Promise<void> {
    if (effectiveArchId === null || datasetIds.length === 0) return;
    const chunks = chunkDatasetIds(datasetIds, ARCH_CHECK_BATCH_LIMIT);
    if (chunks.length === 0) return;
    setNotice(null);
    setBatchSubmitting(true);
    const submittedIds: string[] = [];
    let lastJob = null;
    try {
      for (const batch of chunks) {
        const job = await submitChecks.mutateAsync({
          archId: effectiveArchId,
          payload: { dataset_ids: batch, deep },
        });
        submittedIds.push(`#${job.job_id}`);
        lastJob = job;
      }
      if (lastJob) {
        jobFeedback.trackSubmittedJob(lastJob);
      }
      setSelectedRowKeys([]);
      const totalCount = chunks.reduce((sum, batch) => sum + batch.length, 0);
      if (chunks.length === 1) {
        setNotice(
          `已提交「${label}」作业（${submittedIds[0] ?? ""}，共 ${String(totalCount)} 个数据集），结果将自动刷新。`,
        );
      } else {
        setNotice(
          `已按每批 ${String(ARCH_CHECK_BATCH_LIMIT)} 条分 ${String(chunks.length)} 批提交「${label}」作业（${submittedIds.join("、")}，共 ${String(totalCount)} 个数据集），结果将自动刷新。`,
        );
      }
    } catch {
      if (lastJob) {
        jobFeedback.trackSubmittedJob(lastJob);
      }
    } finally {
      setBatchSubmitting(false);
    }
  }

  function handleExportManifest(): void {
    if (effectiveArchId === null) return;
    setNotice(null);
    exportManifest.mutate(
      {
        archId: effectiveArchId,
        query: {
          include_warn: !manifestPassOnly,
          only_ready: manifestOnlyReady,
          exclude_stale: manifestExcludeStale,
          ...(exportDatasetIds ? { dataset_ids: exportDatasetIds } : {}),
        },
      },
      {
        onSuccess: (manifest) => {
          downloadManifestJson(manifest);
          setNotice(formatManifestExportNotice(manifest));
        },
      },
    );
  }

  function handleExportReleaseTsv(): void {
    if (effectiveArchId === null) return;
    setNotice(null);
    exportManifest.mutate(
      {
        archId: effectiveArchId,
        query: {
          include_warn: !manifestPassOnly,
          only_ready: manifestOnlyReady,
          exclude_stale: manifestExcludeStale,
          ...(exportDatasetIds ? { dataset_ids: exportDatasetIds } : {}),
        },
      },
      {
        onSuccess: (manifest) => {
          const result = downloadReleaseInputTsv(manifest);
          const missingHint =
            result.missingRelPathCount > 0
              ? `；其中 ${String(result.missingRelPathCount)} 条缺少相对路径请核对`
              : "";
          setNotice(
            `已导出 5 列 release-input.tsv（共 ${String(result.rowCount)} 条通过子集；robot_config 列保持留空不猜测，提交 build-release 前请按实际 YAML 补填${missingHint}）。`,
          );
        },
      },
    );
  }

  function handleSaveManifest(): void {
    if (effectiveArchId === null) return;
    setNotice(null);
    setCopiedManifestPath(false);
    // 记录发起保存时刻的筛选快照，确保即便后续改动复选框，已落盘清单卡片上的 L4 跳转参数仍与文件一致。
    const passOnlySnapshot = manifestPassOnly;
    const onlyReadySnapshot = manifestOnlyReady;
    const excludeStaleSnapshot = manifestExcludeStale;
    const selectedSnapshot = exportDatasetIds;
    saveManifest.mutate(
      {
        archId: effectiveArchId,
        payload: {
          include_warn: !passOnlySnapshot,
          only_ready: onlyReadySnapshot,
          exclude_stale: excludeStaleSnapshot,
          ...(selectedSnapshot ? { dataset_ids: selectedSnapshot } : {}),
        },
      },
      {
        onSuccess: (saved) => {
          const applied = saved.manifest.export_filters;
          setSavedManifest({
            result: saved,
            passOnly: applied ? !applied.include_warn : passOnlySnapshot,
            onlyReady: applied ? applied.only_ready : onlyReadySnapshot,
            excludeStale: applied ? applied.exclude_stale : excludeStaleSnapshot,
          });
          setNotice(
            `已保存通过子集清单至服务器（${String(saved.manifest.dataset_count)} 个数据集 / ${String(saved.manifest.subset_count)} 个子集），可直接复制路径或一键送往 L4 工具。`,
          );
        },
      },
    );
  }

  function handleCopySavedPath(filePath: string): void {
    void copyTextToClipboard(filePath).then((ok) => {
      if (ok) setCopiedManifestPath(true);
    });
  }

  function handleAutoReview(): void {
    if (effectiveArchId === null) return;
    setNotice(null);
    const targetIds = selectedDatasetIds.length > 0 ? selectedDatasetIds : autoReviewableIds;
    autoReviewChecks.mutate(
      {
        archId: effectiveArchId,
        payload: { dataset_ids: targetIds },
      },
      {
        onSuccess: (res) => {
          const sampledHint =
            res.sampled_subset_dataset_ids.length > 0
              ? `；其中 ${String(res.sampled_subset_dataset_ids.length)} 个多子集容器当前为 12 子集快速抽样，正式导出全量清单前建议勾选执行一次「深度全检」`
              : "";
          setNotice(
            `已完成智能初审：共审 ${String(res.reviewed_count)} 个（放行「可进管线」 ${String(res.ready_count)} 个、标记「需适配」 ${String(res.needs_adaptation_count)} 个）${sampledHint}。`,
          );
        },
      },
    );
  }

  const columns = buildMatrixColumns({
    busy: submittingChecks,
    onReview: setReviewDatasetId,
    onQuickCheck: (row) => {
      void triggerChecks([row.dataset_id], false, `快速检查 ${row.dataset_name}`);
    },
  });

  const activeError =
    archQuery.error ??
    matrixQuery.error ??
    submitChecks.error ??
    autoReviewChecks.error ??
    exportManifest.error ??
    saveManifest.error;
  const isEmptyArchs = architectures.length === 0 && !archQuery.isPending;

  return (
    <div className="models-tab-body">
      {activeError && <DiagnosticCard failure={toFailureView(activeError)} />}
      {notice && <Alert type="success" showIcon title={notice} />}
      <AdmissionJobFeedback feedback={jobFeedback} />

      {isEmptyArchs ? (
        <Card>
          <Empty description="尚未配置任何模型架构，请先在「架构与规则」页签创建架构。" />
        </Card>
      ) : (
        <>
          <AdmissionFiltersCard
            architectures={architectures}
            effectiveArchId={effectiveArchId}
            autoVerdict={autoVerdict}
            pipelineDecision={pipelineDecision}
            searchText={searchText}
            onlyStale={onlyStale}
            includeRemoved={includeRemoved}
            matrix={matrixQuery.data}
            onArchChange={(next) => {
              setChosenArchId(next);
              onArchIdChange?.(next);
              setSelectedRowKeys([]);
              setSavedManifest(null);
              setCopiedManifestPath(false);
            }}
            onVerdictChange={setAutoVerdict}
            onDecisionChange={setPipelineDecision}
            onSearchChange={setSearchText}
            onOnlyStaleChange={setOnlyStale}
            onIncludeRemovedChange={setIncludeRemoved}
          />

          <AdmissionBatchCard
            selectedCount={selectedDatasetIds.length}
            staleCount={staleDatasetIds.length}
            uncheckedCount={uncheckedDatasetIds.length}
            autoReviewCount={autoReviewableIds.length}
            submitting={submittingChecks}
            autoReviewing={autoReviewChecks.isPending}
            exporting={exportManifest.isPending}
            savingManifest={saveManifest.isPending}
            hasArch={effectiveArchId !== null}
            manifestOnlyReady={manifestOnlyReady}
            manifestExcludeStale={manifestExcludeStale}
            manifestPassOnly={manifestPassOnly}
            manifestOnlySelected={manifestOnlySelected}
            savedManifest={savedManifest}
            copiedManifestPath={copiedManifestPath}
            onQuickBatch={() => {
              void triggerChecks(selectedDatasetIds, false, "批量快速抽样检查");
            }}
            onDeepBatch={() => {
              void triggerChecks(selectedDatasetIds, true, "批量深度全检");
            }}
            onRecheckStale={() => {
              void triggerChecks(staleDatasetIds, false, "一键重检过期数据集");
            }}
            onCheckUnchecked={() => {
              void triggerChecks(uncheckedDatasetIds, false, "批量检查未检数据集");
            }}
            onAutoReview={handleAutoReview}
            onManifestOnlyReadyChange={setManifestOnlyReady}
            onManifestExcludeStaleChange={setManifestExcludeStale}
            onManifestPassOnlyChange={setManifestPassOnly}
            onManifestOnlySelectedChange={setManifestOnlySelected}
            onExportManifest={handleExportManifest}
            onExportReleaseTsv={handleExportReleaseTsv}
            onSaveManifest={handleSaveManifest}
            onCopySavedPath={handleCopySavedPath}
          />

          <Card>
            <Table<AdmissionMatrixItem>
              rowKey="dataset_id"
              loading={matrixQuery.isPending}
              dataSource={items}
              columns={columns}
              rowSelection={{
                selectedRowKeys,
                onChange: setSelectedRowKeys,
                getCheckboxProps: (row) => ({ disabled: row.dataset_removed }),
              }}
              pagination={{ pageSize: 20, showSizeChanger: false }}
              scroll={{ x: "max-content" }}
            />
          </Card>

          <ReviewDrawer
            open={reviewDatasetId !== null}
            archId={effectiveArchId}
            datasetId={reviewDatasetId}
            checkSpec={activeArch?.check_spec}
            onClose={() => {
              setReviewDatasetId(null);
            }}
          />
        </>
      )}
    </div>
  );
}

function AdmissionFiltersCard({
  architectures,
  effectiveArchId,
  autoVerdict,
  pipelineDecision,
  searchText,
  onlyStale,
  includeRemoved,
  matrix,
  onArchChange,
  onVerdictChange,
  onDecisionChange,
  onSearchChange,
  onOnlyStaleChange,
  onIncludeRemovedChange,
}: {
  readonly architectures: readonly ModelArchitecture[];
  readonly effectiveArchId: number | null;
  readonly autoVerdict: AutoVerdict | undefined;
  readonly pipelineDecision: PipelineDecision | undefined;
  readonly searchText: string;
  readonly onlyStale: boolean;
  readonly includeRemoved: boolean;
  readonly matrix: AdmissionMatrixResult | undefined;
  readonly onArchChange: (archId: number) => void;
  readonly onVerdictChange: (val: AutoVerdict | undefined) => void;
  readonly onDecisionChange: (val: PipelineDecision | undefined) => void;
  readonly onSearchChange: (val: string) => void;
  readonly onOnlyStaleChange: (val: boolean) => void;
  readonly onIncludeRemovedChange: (val: boolean) => void;
}): ReactElement {
  const staleCount =
    (matrix?.freshness_counts.stale_data ?? 0) +
    (matrix?.freshness_counts.stale_spec ?? 0) +
    (matrix?.freshness_counts.stale_both ?? 0);

  return (
    <Card size="small">
      <div className="models-stack">
        <div className="models-filter-bar">
          <div className="models-field">
            <label htmlFor="matrix-arch-select" className="models-field-label">
              目标模型架构
            </label>
            <Select<number>
              id="matrix-arch-select"
              aria-label="目标模型架构"
              className="models-select-wide"
              virtual={false}
              value={effectiveArchId ?? undefined}
              options={architectures.map((arch) => ({
                value: arch.arch_id,
                label: `${arch.name} (${arch.slug} · v${String(arch.spec_version)})`,
              }))}
              onChange={onArchChange}
            />
          </div>
          <div className="models-field">
            <label htmlFor="matrix-verdict-filter" className="models-field-label">
              自动结论
            </label>
            <Select<AutoVerdict | undefined>
              id="matrix-verdict-filter"
              aria-label="筛选自动结论"
              className="models-select-medium"
              allowClear
              placeholder="全部结论"
              value={autoVerdict}
              options={VERDICT_OPTIONS}
              onChange={onVerdictChange}
            />
          </div>
          <div className="models-field">
            <label htmlFor="matrix-decision-filter" className="models-field-label">
              人工结论
            </label>
            <Select<PipelineDecision | undefined>
              id="matrix-decision-filter"
              aria-label="筛选人工结论"
              className="models-select-medium"
              allowClear
              placeholder="全部人工结论"
              value={pipelineDecision}
              options={DECISION_OPTIONS}
              onChange={onDecisionChange}
            />
          </div>
          <div className="models-field">
            <label htmlFor="matrix-search-input" className="models-field-label">
              关键词搜索
            </label>
            <Input
              id="matrix-search-input"
              aria-label="搜索数据集"
              className="models-search-input"
              allowClear
              placeholder="数据集名称 / ID / 机型"
              value={searchText}
              onChange={(event) => {
                onSearchChange(event.target.value);
              }}
            />
          </div>
          <span
            className={
              onlyStale ? "models-switch-chip models-switch-chip-active" : "models-switch-chip"
            }
          >
            <Switch
              size="small"
              aria-label="仅看过期"
              checked={onlyStale}
              onChange={onOnlyStaleChange}
            />
            <span>仅看过期</span>
          </span>
          <span
            className={
              includeRemoved ? "models-switch-chip models-switch-chip-active" : "models-switch-chip"
            }
          >
            <Switch
              size="small"
              aria-label="包含已移除数据集"
              checked={includeRemoved}
              onChange={onIncludeRemovedChange}
            />
            <span>含已移除</span>
          </span>
        </div>

        {matrix && (
          <div className="models-stats-grid">
            <div className="models-stat-card models-stat-card-tinted">
              <span className="models-stat-label">可见数据集数</span>
              <span className="models-stat-value">{String(matrix.total_count)}</span>
            </div>
            <div className="models-stat-card models-stat-card-tinted">
              <span className="models-stat-label">自动通过 / 告警</span>
              <span className="models-stat-value">
                {String(matrix.verdict_counts.pass ?? 0)} /{" "}
                {String(matrix.verdict_counts.warning ?? 0)}
              </span>
            </div>
            <div
              className={
                staleCount > 0
                  ? "models-stat-card models-stat-card-warn"
                  : "models-stat-card models-stat-card-tinted"
              }
            >
              <span className="models-stat-label">待重检过期数</span>
              <span className="models-stat-value">{String(staleCount)}</span>
            </div>
            <div
              className={
                (matrix.decision_counts.ready ?? 0) > 0
                  ? "models-stat-card models-stat-card-accent"
                  : "models-stat-card models-stat-card-tinted"
              }
            >
              <span className="models-stat-label">人工放行（可进管线）</span>
              <span className="models-stat-value">{String(matrix.decision_counts.ready ?? 0)}</span>
            </div>
          </div>
        )}
      </div>
    </Card>
  );
}

interface ExportScopePill {
  readonly key: string;
  readonly label: string;
  readonly active: boolean;
}

function buildExportScopePills(params: {
  readonly selectedCount: number;
  readonly manifestOnlySelected: boolean;
  readonly manifestPassOnly: boolean;
  readonly manifestOnlyReady: boolean;
  readonly manifestExcludeStale: boolean;
}): readonly ExportScopePill[] {
  const onlySelected = params.selectedCount > 0 && params.manifestOnlySelected;
  return [
    {
      key: "target",
      label: onlySelected ? `范围：已勾选 ${String(params.selectedCount)} 个` : "范围：全部已通过",
      active: onlySelected,
    },
    {
      key: "verdict",
      label: params.manifestPassOnly ? "结果：仅严格通过" : "结果：含警告",
      active: params.manifestPassOnly,
    },
    {
      key: "decision",
      label: params.manifestOnlyReady ? "审核：仅可进管线" : "审核：不限",
      active: params.manifestOnlyReady,
    },
    {
      key: "freshness",
      label: params.manifestExcludeStale ? "时效：仅最新" : "时效：含已过期",
      active: params.manifestExcludeStale,
    },
  ];
}

function AdmissionBatchCard({
  selectedCount,
  staleCount,
  uncheckedCount,
  autoReviewCount,
  submitting,
  autoReviewing,
  exporting,
  savingManifest,
  hasArch,
  manifestOnlyReady,
  manifestExcludeStale,
  manifestPassOnly,
  manifestOnlySelected,
  savedManifest,
  copiedManifestPath,
  onQuickBatch,
  onDeepBatch,
  onRecheckStale,
  onCheckUnchecked,
  onAutoReview,
  onManifestOnlyReadyChange,
  onManifestExcludeStaleChange,
  onManifestPassOnlyChange,
  onManifestOnlySelectedChange,
  onExportManifest,
  onExportReleaseTsv,
  onSaveManifest,
  onCopySavedPath,
}: {
  readonly selectedCount: number;
  readonly staleCount: number;
  readonly uncheckedCount: number;
  readonly autoReviewCount: number;
  readonly submitting: boolean;
  readonly autoReviewing: boolean;
  readonly exporting: boolean;
  readonly savingManifest: boolean;
  readonly hasArch: boolean;
  readonly manifestOnlyReady: boolean;
  readonly manifestExcludeStale: boolean;
  readonly manifestPassOnly: boolean;
  readonly manifestOnlySelected: boolean;
  readonly savedManifest: SavedManifestView | null;
  readonly copiedManifestPath: boolean;
  readonly onQuickBatch: () => void;
  readonly onDeepBatch: () => void;
  readonly onRecheckStale: () => void;
  readonly onCheckUnchecked: () => void;
  readonly onAutoReview: () => void;
  readonly onManifestOnlyReadyChange: (val: boolean) => void;
  readonly onManifestExcludeStaleChange: (val: boolean) => void;
  readonly onManifestPassOnlyChange: (val: boolean) => void;
  readonly onManifestOnlySelectedChange: (val: boolean) => void;
  readonly onExportManifest: () => void;
  readonly onExportReleaseTsv: () => void;
  readonly onSaveManifest: () => void;
  readonly onCopySavedPath: (filePath: string) => void;
}): ReactElement {
  const [guideOpen, setGuideOpen] = useState(false);
  const scopePills = buildExportScopePills({
    selectedCount,
    manifestOnlySelected,
    manifestPassOnly,
    manifestOnlyReady,
    manifestExcludeStale,
  });

  return (
    <Card
      size="small"
      title="批量检查与清单导出"
      extra={
        <Space size="small" wrap>
          <span className="models-sub-caption">已按当前账号存储根权限自动过滤</span>
          <Button
            size="small"
            type={guideOpen ? "primary" : "default"}
            ghost={guideOpen}
            aria-expanded={guideOpen}
            onClick={() => {
              setGuideOpen((prev) => !prev);
            }}
          >
            {guideOpen ? "收起使用说明" : "使用说明"}
          </Button>
        </Space>
      }
    >
      <div className="models-stack">
        <div className="models-workflow-grid">
          <section className="models-step-panel" aria-label="第一步 批量检查数据">
            <div className="models-step-head">
              <div className="models-step-title-group">
                <span className="models-step-num" aria-hidden="true">
                  1
                </span>
                <div className="models-step-title-text">
                  <Typography.Text strong>批量检查数据</Typography.Text>
                  <span className="models-sub-caption">检查格式是否符合架构规则</span>
                </div>
              </div>
              <span className="models-step-pill-note">只看不改</span>
            </div>

            <div className="models-step-group">
              <div className="models-step-group-label">
                <span>针对表格已勾选</span>
                <span className="models-mono">
                  {selectedCount > 0 ? `已选 ${String(selectedCount)} 个` : "请先在下方勾选"}
                </span>
              </div>
              <Space wrap size="small">
                <Tooltip title="对表格已勾选的数据集做快速抽查（子目录超 32 个时均匀抽 12 个，每子目录抽少量片段），速度快，适合日常初筛">
                  <Button
                    type="primary"
                    disabled={selectedCount === 0 || submitting}
                    loading={submitting}
                    onClick={onQuickBatch}
                  >
                    快速抽样检查（默认）
                    {selectedCount > 0 ? ` (${String(selectedCount)})` : ""}
                  </Button>
                </Tooltip>
                <Tooltip title="对表格已勾选的数据集逐个子目录、逐段数据全量检查，耗时较长但最稳妥，适合正式训练前把关">
                  <Button disabled={selectedCount === 0 || submitting} onClick={onDeepBatch}>
                    深度全检
                  </Button>
                </Tooltip>
              </Space>
            </div>

            <div className="models-step-group models-step-group-divider">
              <div className="models-step-group-label">
                <span>一键处理当前列表</span>
                <span className="models-mono">超 200 条自动分批</span>
              </div>
              <Space wrap size="small">
                <Tooltip title="自动挑出当前列表里数据变动或规则升级后尚未重检的旧记录，按快速抽样重查一遍">
                  <Button disabled={staleCount === 0 || submitting} onClick={onRecheckStale}>
                    一键重检过期数据集
                    {staleCount > 0 ? ` (${String(staleCount)})` : ""}
                  </Button>
                </Tooltip>
                {uncheckedCount > 0 && (
                  <Tooltip title="自动挑出当前列表里还没检查过的数据集，按快速抽样批量开查">
                    <Button disabled={submitting} onClick={onCheckUnchecked}>
                      批量检查未检数据集 ({String(uncheckedCount)})
                    </Button>
                  </Tooltip>
                )}
                <Tooltip title="对已完成自动检查但仍处于「待人工审核」的数据集自动给初审结论：L1 硬门槛全过且无全维同帧拷贝的直接放行「可进管线」，其余标为「需适配」并写明原因（不会覆盖已审核记录）">
                  <Button
                    disabled={autoReviewCount === 0 || autoReviewing || submitting}
                    loading={autoReviewing}
                    onClick={onAutoReview}
                  >
                    智能初审待复核{autoReviewCount > 0 ? ` (${String(autoReviewCount)})` : ""}
                  </Button>
                </Tooltip>
              </Space>
            </div>
          </section>

          <section className="models-step-panel" aria-label="第二步 筛选并导出清单">
            <div className="models-step-head">
              <div className="models-step-title-group">
                <span className="models-step-num" aria-hidden="true">
                  2
                </span>
                <div className="models-step-title-text">
                  <Typography.Text strong>筛选并导出清单</Typography.Text>
                  <span className="models-sub-caption">仅导出检查通过的数据，按需缩小范围</span>
                </div>
              </div>
              <span className="models-step-pill-note">自动滤除未过项</span>
            </div>

            <div className="models-filter-chips">
              {selectedCount > 0 && (
                <Tooltip title="勾上后只从表格已勾选的数据集里导；取消勾选则导出当前架构下所有符合条件的数据">
                  <span
                    className={
                      manifestOnlySelected
                        ? "models-filter-chip models-filter-chip-active"
                        : "models-filter-chip"
                    }
                  >
                    <Checkbox
                      checked={manifestOnlySelected}
                      onChange={(event) => {
                        onManifestOnlySelectedChange(event.target.checked);
                      }}
                    >
                      仅导出已勾选 ({String(selectedCount)})
                    </Checkbox>
                  </span>
                </Tooltip>
              )}
              <Tooltip title="勾上后只导出人工确认过「可进管线」的数据；不勾则还没人工审核、但自动检查通过的也会导出">
                <span
                  className={
                    manifestOnlyReady
                      ? "models-filter-chip models-filter-chip-active"
                      : "models-filter-chip"
                  }
                >
                  <Checkbox
                    checked={manifestOnlyReady}
                    onChange={(event) => {
                      onManifestOnlyReadyChange(event.target.checked);
                    }}
                  >
                    仅已审核「可进管线」
                  </Checkbox>
                </span>
              </Tooltip>
              <Tooltip title="勾上后只导出检查结果还是最新的数据，避免把数据或规则变动前的旧结果导出去">
                <span
                  className={
                    manifestExcludeStale
                      ? "models-filter-chip models-filter-chip-active"
                      : "models-filter-chip"
                  }
                >
                  <Checkbox
                    checked={manifestExcludeStale}
                    onChange={(event) => {
                      onManifestExcludeStaleChange(event.target.checked);
                    }}
                  >
                    排除已过期数据/规则
                  </Checkbox>
                </span>
              </Tooltip>
              <Tooltip title="勾上后只保留完全没有警告的数据；不勾则带轻微警告的也会一并导出">
                <span
                  className={
                    manifestPassOnly
                      ? "models-filter-chip models-filter-chip-active"
                      : "models-filter-chip"
                  }
                >
                  <Checkbox
                    checked={manifestPassOnly}
                    onChange={(event) => {
                      onManifestPassOnlyChange(event.target.checked);
                    }}
                  >
                    仅严格通过（不含告警）
                  </Checkbox>
                </span>
              </Tooltip>
            </div>

            <div className="models-scope-row">
              <span>将要导出：</span>
              {scopePills.map((pill) => (
                <span
                  key={pill.key}
                  className={
                    pill.active ? "models-scope-pill models-scope-pill-active" : "models-scope-pill"
                  }
                >
                  {pill.label}
                </span>
              ))}
            </div>

            <div className="models-step-footer">
              <Tooltip title="把筛选通过的 JSON 清单存到当前 8601 工作站（仅完成第 1 步，不会自动往远端训练集群传数据），并在下方弹出工具箱 L4 快捷入口">
                <Button
                  type="primary"
                  ghost
                  loading={savingManifest}
                  disabled={!hasArch}
                  onClick={onSaveManifest}
                >
                  保存至服务器 / 送往 L4 工具
                </Button>
              </Tooltip>
              <Tooltip title="把完整清单下载到你电脑本地（含筛选条件与通过子目录路径），适合留档、发给同事或自写脚本读取">
                <Button loading={exporting} disabled={!hasArch} onClick={onExportManifest}>
                  下载 JSON 清单
                </Button>
              </Tooltip>
              <Tooltip title="下载 5 列表格到你电脑本地，用于数据打包发布上训练集群（robot_config 列故意留空，下载后按实际配置补填）">
                <Button loading={exporting} disabled={!hasArch} onClick={onExportReleaseTsv}>
                  下载 release-input.tsv
                </Button>
              </Tooltip>
            </div>
            <ExportClusterFootnote
              guideOpen={guideOpen}
              onToggle={() => {
                setGuideOpen((prev) => !prev);
              }}
            />
          </section>
        </div>

        {guideOpen && <AdmissionGuidePanel />}

        {savedManifest && (
          <SavedManifestCallout
            saved={savedManifest}
            copiedPath={copiedManifestPath}
            onCopy={onCopySavedPath}
          />
        )}
      </div>
    </Card>
  );
}

function ExportClusterFootnote({
  guideOpen,
  onToggle,
}: {
  readonly guideOpen: boolean;
  readonly onToggle: () => void;
}): ReactElement {
  return (
    <div className="models-export-footnote">
      <span className="models-sub-caption">
        注：「保存至服务器」仅将清单落盘到当前工作站（第 1 步），不会自动推送数据到远端训练集群。
      </span>
      <Button type="link" size="small" onClick={onToggle}>
        {guideOpen ? "收起上集群 5 步流程" : "查看上集群 5 步流程"}
      </Button>
    </div>
  );
}

function SavedManifestCallout({
  saved,
  copiedPath,
  onCopy,
}: {
  readonly saved: SavedManifestView;
  readonly copiedPath: boolean;
  readonly onCopy: (filePath: string) => void;
}): ReactElement {
  const { result, passOnly, onlyReady, excludeStale } = saved;
  return (
    <div className="models-path-callout">
      <Flex justify="space-between" align="center" gap="small" wrap>
        <Typography.Text strong>
          已保存通过子集清单至服务器（{String(result.manifest.dataset_count)} 个数据集 /{" "}
          {String(result.manifest.subset_count)} 个子集）
        </Typography.Text>
        <Button
          size="small"
          type="primary"
          onClick={() => {
            onCopy(result.file_path);
          }}
        >
          {copiedPath ? "已复制路径" : "复制路径"}
        </Button>
      </Flex>
      <pre className="models-path-code">{result.file_path}</pre>
      <span className="models-sub-caption">
        已完成第 1 步（清单已存于当前 8601 工作站，尚未传往远端训练集群）→ 下一步请跳至工具箱跑封版
        / 统计 / 真链路验收，验收通过后再打包发版并传集群：
      </span>
      <Space wrap size="small">
        <Typography.Text type="secondary">一键送往 L4 工具：</Typography.Text>
        {L4_MANIFEST_TOOL_LINKS.map((entry) => (
          <Link
            key={entry.mode}
            className="models-action-link"
            to="/tools"
            search={{
              toolId: "lingbot_pretrain_utils",
              mode: entry.mode,
              manifest: result.file_path,
              passOnly,
              onlyReady,
              excludeStale,
            }}
          >
            {entry.label}
          </Link>
        ))}
      </Space>
    </div>
  );
}
