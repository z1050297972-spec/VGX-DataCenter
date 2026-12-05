// Tab 2 · 数据准入矩阵：架构筛选、批量/过期重检、ACL 过滤清单导出与审核抽屉。
import { useCallback, useState, type Key, type ReactElement } from "react";
import { useQueryClient } from "@tanstack/react-query";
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
} from "../api/models";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import {
  useExportModelPassedManifest,
  useModelAdmissionMatrix,
  useModelArchitectures,
  useSubmitDatasetArchChecks,
  useTrackedModelJob,
} from "./queries";
import { AutoVerdictTag, FreshnessTag, PipelineDecisionTag, isStaleFreshness } from "./badges";
import { ReviewDrawer } from "./ReviewDrawer";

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

function downloadManifestJson(manifest: PassedManifestExport): void {
  const safeTimestamp = manifest.exported_at.replace(/[:.]/gu, "-");
  const filename = `${manifest.arch_slug}-v${String(manifest.spec_version)}-manifest-${safeTimestamp}.json`;
  const payload = JSON.stringify(manifest, null, 2);
  const blob = new Blob([payload], { type: "application/json;charset=utf-8" });
  if (typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return;
  const href = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = href;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  if (typeof URL.revokeObjectURL === "function") {
    URL.revokeObjectURL(href);
  }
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

export interface AdmissionTabProps {
  readonly initialArchId?: number;
}

/** Tab 2：模型架构数据准入矩阵与审核工作台。 */
export function AdmissionTab({ initialArchId }: AdmissionTabProps): ReactElement {
  const queryClient = useQueryClient();
  const archQuery = useModelArchitectures(true);
  const architectures = archQuery.data?.items ?? [];

  const [chosenArchId, setChosenArchId] = useState<number | null>(initialArchId ?? null);
  const activeArch = resolveEffectiveArch(architectures, chosenArchId);
  const effectiveArchId = activeArch?.arch_id ?? null;

  const [onlyStale, setOnlyStale] = useState(false);
  const [autoVerdict, setAutoVerdict] = useState<AutoVerdict | undefined>(undefined);
  const [pipelineDecision, setPipelineDecision] = useState<PipelineDecision | undefined>(undefined);
  const [searchText, setSearchText] = useState("");
  const [includeRemoved, setIncludeRemoved] = useState(false);

  const [selectedRowKeys, setSelectedRowKeys] = useState<Key[]>([]);
  const [manifestOnlyReady, setManifestOnlyReady] = useState(false);
  const [manifestOnlyFresh, setManifestOnlyFresh] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [trackedJobId, setTrackedJobId] = useState<string | null>(null);
  const [reviewDatasetId, setReviewDatasetId] = useState<string | null>(null);

  const handleCheckSettled = useCallback(() => {
    setTrackedJobId(null);
    setNotice("准入检测作业已完成，已刷新矩阵结果。");
    void queryClient.invalidateQueries({ queryKey: ["models"] });
  }, [queryClient]);

  const trackedJob = useTrackedModelJob(trackedJobId, handleCheckSettled);
  const isJobRunning = Boolean(trackedJobId) && !trackedJob.data?.summary;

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
    isJobRunning,
  );

  const submitChecks = useSubmitDatasetArchChecks();
  const exportManifest = useExportModelPassedManifest();

  const items = matrixQuery.data?.items ?? [];
  const staleDatasetIds = collectStaleDatasetIds(items);
  const selectedDatasetIds = selectedRowKeys.map(String);

  function triggerChecks(datasetIds: readonly string[], deep: boolean, label: string): void {
    if (effectiveArchId === null || datasetIds.length === 0) return;
    setNotice(null);
    submitChecks.mutate(
      { archId: effectiveArchId, payload: { dataset_ids: [...datasetIds], deep } },
      {
        onSuccess: (job) => {
          setTrackedJobId(job.job_id);
          setSelectedRowKeys([]);
          setNotice(
            `已提交「${label}」作业（#${job.job_id}，共 ${String(datasetIds.length)} 个数据集），结果将自动刷新。`,
          );
        },
      },
    );
  }

  function handleExportManifest(): void {
    if (effectiveArchId === null) return;
    setNotice(null);
    exportManifest.mutate(
      {
        archId: effectiveArchId,
        query: {
          only_ready_decision: manifestOnlyReady,
          include_warn: true,
          only_fresh: manifestOnlyFresh,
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

  const columns = buildMatrixColumns({
    busy: submitChecks.isPending,
    onReview: setReviewDatasetId,
    onQuickCheck: (row) => {
      triggerChecks([row.dataset_id], false, `快速检查 ${row.dataset_name}`);
    },
  });

  const activeError =
    archQuery.error ?? matrixQuery.error ?? submitChecks.error ?? exportManifest.error;
  const isEmptyArchs = architectures.length === 0 && !archQuery.isPending;

  return (
    <div className="models-tab-body">
      {activeError && <DiagnosticCard failure={toFailureView(activeError)} />}
      {notice && <Alert type="success" showIcon title={notice} />}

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
              setSelectedRowKeys([]);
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
            submitting={submitChecks.isPending}
            exporting={exportManifest.isPending}
            hasArch={effectiveArchId !== null}
            manifestOnlyReady={manifestOnlyReady}
            manifestOnlyFresh={manifestOnlyFresh}
            onQuickBatch={() => {
              triggerChecks(selectedDatasetIds, false, "批量快速抽样检查");
            }}
            onDeepBatch={() => {
              triggerChecks(selectedDatasetIds, true, "批量深度全检");
            }}
            onRecheckStale={() => {
              triggerChecks(staleDatasetIds, false, "一键重检过期数据集");
            }}
            onManifestOnlyReadyChange={setManifestOnlyReady}
            onManifestOnlyFreshChange={setManifestOnlyFresh}
            onExportManifest={handleExportManifest}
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

function AdmissionBatchCard({
  selectedCount,
  staleCount,
  submitting,
  exporting,
  hasArch,
  manifestOnlyReady,
  manifestOnlyFresh,
  onQuickBatch,
  onDeepBatch,
  onRecheckStale,
  onManifestOnlyReadyChange,
  onManifestOnlyFreshChange,
  onExportManifest,
}: {
  readonly selectedCount: number;
  readonly staleCount: number;
  readonly submitting: boolean;
  readonly exporting: boolean;
  readonly hasArch: boolean;
  readonly manifestOnlyReady: boolean;
  readonly manifestOnlyFresh: boolean;
  readonly onQuickBatch: () => void;
  readonly onDeepBatch: () => void;
  readonly onRecheckStale: () => void;
  readonly onManifestOnlyReadyChange: (val: boolean) => void;
  readonly onManifestOnlyFreshChange: (val: boolean) => void;
  readonly onExportManifest: () => void;
}): ReactElement {
  return (
    <Card
      size="small"
      title="批量检查与清单导出"
      extra={<Tag color="blue">清单已按当前账号存储根权限自动过滤</Tag>}
    >
      <Flex justify="space-between" align="center" gap="middle" wrap>
        <Space wrap size="small">
          <Button
            type="primary"
            disabled={selectedCount === 0 || submitting}
            loading={submitting}
            onClick={onQuickBatch}
          >
            快速抽样检查（默认）
            {selectedCount > 0 ? ` (${String(selectedCount)})` : ""}
          </Button>
          <Button disabled={selectedCount === 0 || submitting} onClick={onDeepBatch}>
            深度全检
          </Button>
          <Button disabled={staleCount === 0 || submitting} onClick={onRecheckStale}>
            一键重检过期数据集
            {staleCount > 0 ? ` (${String(staleCount)})` : ""}
          </Button>
        </Space>

        <Space wrap size="small">
          <Checkbox
            checked={manifestOnlyReady}
            onChange={(event) => {
              onManifestOnlyReadyChange(event.target.checked);
            }}
          >
            仅人工放行
          </Checkbox>
          <Checkbox
            checked={manifestOnlyFresh}
            onChange={(event) => {
              onManifestOnlyFreshChange(event.target.checked);
            }}
          >
            仅最新核验
          </Checkbox>
          <Button loading={exporting} disabled={!hasArch} onClick={onExportManifest}>
            导出通过子集清单
          </Button>
        </Space>
      </Flex>
    </Card>
  );
}
