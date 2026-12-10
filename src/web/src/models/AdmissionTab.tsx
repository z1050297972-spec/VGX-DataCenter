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
import { AdmissionGuide } from "./AdmissionGuide";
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
        <div className="models-stack">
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
          <div className="models-stack">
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
  const exportManifest = useExportModelPassedManifest();
  const saveManifest = useSaveModelPassedManifest();

  const items = matrixQuery.data?.items ?? [];
  const staleDatasetIds = collectStaleDatasetIds(items);
  const uncheckedDatasetIds = collectUncheckedDatasetIds(items);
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
            submitting={submittingChecks}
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
          <Space size="small">
            <Switch aria-label="仅看过期" checked={onlyStale} onChange={onOnlyStaleChange} />
            <span>仅看过期</span>
          </Space>
          <Space size="small">
            <Switch
              aria-label="包含已移除数据集"
              checked={includeRemoved}
              onChange={onIncludeRemovedChange}
            />
            <span>含已移除</span>
          </Space>
        </div>

        {matrix && (
          <div className="models-stats-grid">
            <div className="models-stat-card">
              <span className="models-stat-label">可见数据集数</span>
              <span className="models-stat-value">{String(matrix.total_count)}</span>
            </div>
            <div className="models-stat-card">
              <span className="models-stat-label">自动通过 / 告警</span>
              <span className="models-stat-value">
                {String(matrix.verdict_counts.pass ?? 0)} /{" "}
                {String(matrix.verdict_counts.warning ?? 0)}
              </span>
            </div>
            <div className="models-stat-card">
              <span className="models-stat-label">待重检过期数</span>
              <span className="models-stat-value">{String(staleCount)}</span>
            </div>
            <div className="models-stat-card">
              <span className="models-stat-label">人工放行（可进管线）</span>
              <span className="models-stat-value">{String(matrix.decision_counts.ready ?? 0)}</span>
            </div>
          </div>
        )}
      </div>
    </Card>
  );
}

function formatExportScopeSummary(params: {
  readonly selectedCount: number;
  readonly manifestOnlySelected: boolean;
  readonly manifestPassOnly: boolean;
  readonly manifestOnlyReady: boolean;
  readonly manifestExcludeStale: boolean;
}): string {
  const targetPart =
    params.selectedCount > 0 && params.manifestOnlySelected
      ? `仅已勾选 ${String(params.selectedCount)} 个数据集`
      : "当前架构全部可见且已检通过的数据集";
  const verdictPart = params.manifestPassOnly
    ? "仅严格「通过」子集（不含告警）"
    : "包含「通过」与「告警」子集";
  const decisionPart = params.manifestOnlyReady ? "仅人工审核「可进管线」" : "不限人工审核状态";
  const freshnessPart = params.manifestExcludeStale
    ? "仅新鲜度「最新」（排除已过期）"
    : "包含未重检的已过期记录";
  return `${targetPart} · ${verdictPart} · ${decisionPart} · ${freshnessPart}`;
}

function AdmissionBatchCard({
  selectedCount,
  staleCount,
  uncheckedCount,
  submitting,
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
  readonly submitting: boolean;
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
  readonly onManifestOnlyReadyChange: (val: boolean) => void;
  readonly onManifestExcludeStaleChange: (val: boolean) => void;
  readonly onManifestPassOnlyChange: (val: boolean) => void;
  readonly onManifestOnlySelectedChange: (val: boolean) => void;
  readonly onExportManifest: () => void;
  readonly onExportReleaseTsv: () => void;
  readonly onSaveManifest: () => void;
  readonly onCopySavedPath: (filePath: string) => void;
}): ReactElement {
  const exportScopeSummary = formatExportScopeSummary({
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
      extra={<Tag color="blue">清单已按当前账号存储根权限自动过滤</Tag>}
    >
      <div className="models-stack">
        <div className="models-section-box">
          <div className="models-field">
            <Typography.Text strong>步骤 1 · 批量自动检查</Typography.Text>
            <span className="models-sub-caption">
              只读校验数据集是否符合当前架构规则，不改动原文件且保留已有人工审核结论；勾选下方表格后点左侧按钮，或直接一键检查当前列表中的过期/未检项。
            </span>
          </div>
          <Space wrap size="small">
            <Tooltip title="对表格已勾选数据集做快速检测（>32 个子集时均匀抽样 12 个，每子集抽检首/中/末少量 episode），适合日常初筛">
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
            <Tooltip title="对表格已勾选数据集全量扫描全部子集与全部 episode，耗时较长但最完整，适合正式放行前终审">
              <Button disabled={selectedCount === 0 || submitting} onClick={onDeepBatch}>
                深度全检
              </Button>
            </Tooltip>
            <Tooltip title="针对当前列表中「数据已变更 / 规则已升级 / 均变更」的数据集，按快速抽样模式一键重检（超 200 条自动分批）">
              <Button disabled={staleCount === 0 || submitting} onClick={onRecheckStale}>
                一键重检过期数据集
                {staleCount > 0 ? ` (${String(staleCount)})` : ""}
              </Button>
            </Tooltip>
            {uncheckedCount > 0 && (
              <Tooltip title="针对当前列表中尚未检测过的数据集，按快速抽样模式一键开检（超 200 条自动分批）">
                <Button disabled={submitting} onClick={onCheckUnchecked}>
                  批量检查未检数据集 ({String(uncheckedCount)})
                </Button>
              </Tooltip>
            )}
          </Space>
        </div>

        <div className="models-section-box">
          <div className="models-field">
            <Typography.Text strong>步骤 2 · 筛选并导出通过清单</Typography.Text>
            <span className="models-sub-caption">
              默认仅汇总自动检测通过的子集（自动排除不通过/异常/未检及无权访问的存储根），勾选下列条件可进一步收紧导出范围：
            </span>
          </div>
          <Space wrap size="middle">
            {selectedCount > 0 && (
              <Tooltip title="勾选后仅从表格已勾选数据集筛选；取消勾选则面向当前架构下全部可见且已检通过的数据集">
                <Checkbox
                  checked={manifestOnlySelected}
                  onChange={(event) => {
                    onManifestOnlySelectedChange(event.target.checked);
                  }}
                >
                  仅导出已勾选 ({String(selectedCount)})
                </Checkbox>
              </Tooltip>
            )}
            <Tooltip title="叠加要求在审核抽屉中人工标记为「可进管线」；不勾则未人工审核的也会按自动通过结果导出">
              <Checkbox
                checked={manifestOnlyReady}
                onChange={(event) => {
                  onManifestOnlyReadyChange(event.target.checked);
                }}
              >
                仅已审核「可进管线」
              </Checkbox>
            </Tooltip>
            <Tooltip title="仅保留新鲜度为「最新」的结果，剔除数据变动或规则升级后尚未重检的旧记录">
              <Checkbox
                checked={manifestExcludeStale}
                onChange={(event) => {
                  onManifestExcludeStaleChange(event.target.checked);
                }}
              >
                排除已过期数据/规则
              </Checkbox>
            </Tooltip>
            <Tooltip title="勾选后只保留纯「通过」子集；不勾则将「通过」与带「告警」的子集一起纳入清单">
              <Checkbox
                checked={manifestPassOnly}
                onChange={(event) => {
                  onManifestPassOnlyChange(event.target.checked);
                }}
              >
                仅严格通过（不含告警）
              </Checkbox>
            </Tooltip>
          </Space>

          <div className="models-scope-summary">
            <Typography.Text type="secondary">当前导出范围：</Typography.Text>
            <span>{exportScopeSummary}</span>
          </div>

          <Space wrap size="small">
            <Tooltip title="下载完整结构化 JSON 清单到本机（含筛选条件、data_signature 与通过子集路径），适合存档或自写脚本读取">
              <Button loading={exporting} disabled={!hasArch} onClick={onExportManifest}>
                下载 JSON 清单
              </Button>
            </Tooltip>
            <Tooltip title="下载 5 列制表符表到本机（robot_config 列留空待按实际 YAML 补填），用于发布打包（build-release）">
              <Button loading={exporting} disabled={!hasArch} onClick={onExportReleaseTsv}>
                下载 release-input.tsv
              </Button>
            </Tooltip>
            <Tooltip title="将同口径 JSON 写入服务器受控目录，获取绝对路径并一键送往 L4 工具（verify_group / norm_stats / export_txt）">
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
          </Space>
        </div>

        {savedManifest && (
          <SavedManifestCallout
            saved={savedManifest}
            copiedPath={copiedManifestPath}
            onCopy={onCopySavedPath}
          />
        )}

        <AdmissionGuide />
      </div>
    </Card>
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
      <Space wrap size="middle">
        <Typography.Text type="secondary">一键送往 L4 工具：</Typography.Text>
        {L4_MANIFEST_TOOL_LINKS.map((entry) => (
          <Link
            key={entry.mode}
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
