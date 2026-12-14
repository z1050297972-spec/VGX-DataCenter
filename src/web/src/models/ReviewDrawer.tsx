// 数据集模型准入审核抽屉（左栏：逐子集 L1/L2 诊断与离线跳过提示；右栏：L3 证据卡片 + 人工清单 + 放行结论保存）。
import { useState, type ReactElement } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Collapse,
  Drawer,
  Empty,
  Flex,
  Input,
  Pagination,
  Select,
  Space,
  Spin,
  Table,
  Tag,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import type { Job } from "../api/jobs";
import {
  MANUAL_CHECK_STATUS_LABELS,
  PIPELINE_DECISION_LABELS,
  type CheckSpec,
  type DatasetArchCheck,
  type ManualCheckStatus,
  type ManualChecklistAnswer,
  type ManualChecklistItemDef,
  type PipelineDecision,
} from "../api/models";
import { toFailureView } from "../api/problems";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { InlineJobProgressBanner } from "../jobs/InlineJobProgressBanner";
import { formatDateTime } from "../time";
import type { ToolsSearch } from "../tools/search";
import {
  parseAutoReport,
  parseManualChecklist,
  resolveCheckRepairTarget,
  type ParsedCheckItem,
  type ParsedDimRange,
  type ParsedEvidence,
  type ParsedSubsetReport,
  type ParsedVideoKey,
} from "./reportParser";
import {
  useDatasetArchCheck,
  useExportModelPassedManifest,
  useModelArchitecture,
  useModelJobFeedback,
  useSaveDatasetArchReview,
  useSaveModelPassedManifest,
  useSubmitDatasetArchChecks,
} from "./queries";
import { AutoVerdictTag, FreshnessTag, PipelineDecisionTag } from "./badges";
import {
  downloadManifestJson,
  downloadReleaseInputTsv,
  downloadValidationReport,
} from "./manifestExport";

const DECISION_OPTIONS = (Object.keys(PIPELINE_DECISION_LABELS) as PipelineDecision[]).map(
  (value) => ({
    value,
    label: PIPELINE_DECISION_LABELS[value],
  }),
);

const CHECK_STATUS_OPTIONS = (Object.keys(MANUAL_CHECK_STATUS_LABELS) as ManualCheckStatus[]).map(
  (value) => ({
    value,
    label: MANUAL_CHECK_STATUS_LABELS[value],
  }),
);

export interface ReviewDrawerProps {
  readonly open: boolean;
  readonly archId: number | null;
  readonly datasetId: string | null;
  /** 可选传入当前架构 CheckSpec；若省略则由抽屉按 archId 自动加载以展示完整 L3 清单。 */
  readonly checkSpec?: CheckSpec;
  /** 从数据集详情页打开时可传入规范入口路径以精确定位。 */
  readonly entryPath?: string;
  /** 从数据集详情页打开时可直接触发页内原文件查看器。 */
  readonly onOpenFileViewer?: () => void;
  readonly onClose: () => void;
}

/** 准入审核抽屉，供「数据准入矩阵」与「数据集详情页」共同复用。 */
const SUBSET_PAGE_SIZE = 50;

export function ReviewDrawer({
  open,
  archId,
  datasetId,
  checkSpec,
  entryPath,
  onOpenFileViewer,
  onClose,
}: ReviewDrawerProps): ReactElement {
  const queryClient = useQueryClient();
  const checkQuery = useDatasetArchCheck(archId, datasetId, open);
  const archQuery = useModelArchitecture(archId, open && !checkSpec);
  const effectiveSpec = checkSpec ?? archQuery.data?.check_spec;
  const [autoRefreshNotice, setAutoRefreshNotice] = useState<string | null>(null);
  const jobFeedback = useModelJobFeedback((_settled, succeeded) => {
    void queryClient.invalidateQueries({ queryKey: ["models"] });
    void checkQuery.refetch();
    if (succeeded) {
      setAutoRefreshNotice("准入检测作业已完成，已自动刷新最新检测报告。");
    } else {
      setAutoRefreshNotice(null);
    }
  });

  const title = checkQuery.data
    ? `准入审核：${checkQuery.data.dataset_name ?? checkQuery.data.dataset_id} · ${checkQuery.data.arch_name}`
    : "数据集准入审核";

  return (
    <Drawer
      open={open}
      title={title}
      size={1120}
      destroyOnHidden
      onClose={() => {
        jobFeedback.clearJobFeedback();
        setAutoRefreshNotice(null);
        onClose();
      }}
    >
      {checkQuery.isPending && (
        <Flex justify="center" align="center">
          <Spin description="正在加载准入检测报告与人工复核状态…" />
        </Flex>
      )}
      {checkQuery.error && <DiagnosticCard failure={toFailureView(checkQuery.error)} />}
      {jobFeedback.bannerJob && (
        <InlineJobProgressBanner
          job={jobFeedback.bannerJob}
          labelPrefix="准入检测"
          onClose={jobFeedback.failedSettledJob ? jobFeedback.clearJobFeedback : undefined}
        />
      )}
      {jobFeedback.failedSettledJob && jobFeedback.failedSettledJob.diagnostics.length > 0 && (
        <JobDiagnosticCard job={jobFeedback.failedSettledJob} />
      )}
      {autoRefreshNotice && <Alert type="success" showIcon title={autoRefreshNotice} />}
      {checkQuery.data && (
        <ReviewDrawerContent
          key={`${String(checkQuery.data.arch_id)}-${checkQuery.data.dataset_id}-${checkQuery.data.reviewed_at ?? "none"}-${checkQuery.data.checked_at ?? "none"}`}
          check={checkQuery.data}
          checklistDefs={effectiveSpec?.manual_checklist ?? []}
          entryPath={entryPath}
          refreshing={checkQuery.isFetching}
          onRefreshReport={() => {
            setAutoRefreshNotice(null);
            void checkQuery.refetch();
          }}
          onJobSubmitted={(job) => {
            setAutoRefreshNotice(null);
            jobFeedback.trackSubmittedJob(job);
          }}
          onOpenFileViewer={onOpenFileViewer}
          onClose={onClose}
        />
      )}
    </Drawer>
  );
}

interface ReviewDrawerContentProps {
  readonly check: DatasetArchCheck;
  readonly checklistDefs: readonly ManualChecklistItemDef[];
  readonly entryPath?: string;
  readonly refreshing: boolean;
  readonly onRefreshReport: () => void;
  readonly onJobSubmitted: (job: Job) => void;
  readonly onOpenFileViewer?: () => void;
  readonly onClose: () => void;
}

function buildInitialAnswers(
  defs: readonly ManualChecklistItemDef[],
  saved: readonly ManualChecklistAnswer[],
): Record<string, ManualChecklistAnswer> {
  const byKey: Record<string, ManualChecklistAnswer> = {};
  for (const def of defs) {
    byKey[def.key] = { key: def.key, status: "pending", note: "" };
  }
  for (const item of saved) {
    byKey[item.key] = { ...item };
  }
  return byKey;
}

function SampledSubsetsBanner({
  autoReport,
  subsetTotal,
}: {
  readonly autoReport: unknown;
  readonly subsetTotal: number;
}): ReactElement | null {
  if (!autoReport || typeof autoReport !== "object") return null;
  const raw = autoReport as Record<string, unknown>;
  if (raw["discovery_capped"] === true && raw["sampled_subsets"] !== true)
    return (
      <Alert
        type="warning"
        showIcon
        title="子集发现未完成"
        description="本次只覆盖已发现的子集，无法确认整库通过。"
      />
    );
  if (raw["sampled_subsets"] !== true) return null;
  const discovered = typeof raw["discovered_total"] === "number" ? raw["discovered_total"] : null;
  const suffix = discovered !== null ? ` / 已发现至少 ${String(discovered)} 个` : "";
  return (
    <Alert
      type="warning"
      showIcon
      title={`当前为快速抽样检测（仅抽检 ${String(subsetTotal)} 个子集${suffix}）`}
      description="导出训练清单仅包含已检测子集；正式导出全量子集清单前，请点击右上方「深度全检」覆盖全部子集。"
    />
  );
}

function reportTitle(version: number | undefined): string {
  if (version === undefined) return "逐子集校验明细";
  return version === 2 ? "逐子集校验明细 · 统一 11 项" : "历史检测报告 · 复检后使用统一 11 项";
}

function ReviewDrawerContent({
  check,
  checklistDefs,
  entryPath,
  refreshing,
  onRefreshReport,
  onJobSubmitted,
  onOpenFileViewer,
  onClose,
}: ReviewDrawerContentProps): ReactElement {
  const report = parseAutoReport(check.auto_report);
  const savedAnswers = parseManualChecklist(check.manual_checklist);

  const [answers, setAnswers] = useState<Record<string, ManualChecklistAnswer>>(() =>
    buildInitialAnswers(checklistDefs, savedAnswers),
  );
  const [decision, setDecision] = useState<PipelineDecision>(check.pipeline_decision);
  const [decisionNote, setDecisionNote] = useState<string>(check.decision_note ?? "");
  const [notice, setNotice] = useState<string | null>(null);

  const saveReview = useSaveDatasetArchReview();
  const submitCheck = useSubmitDatasetArchChecks();
  const exportSubsetManifest = useExportModelPassedManifest();
  const saveSubsetManifest = useSaveModelPassedManifest();
  const [selectedSubsetPaths, setSelectedSubsetPaths] = useState<string[]>([]);
  const [savedSubsetPath, setSavedSubsetPath] = useState<string | null>(null);

  const subsetsWithEvidence = (report?.subsets ?? []).filter((item) => item.evidence !== null);
  const [selectedEvidenceIdx, setSelectedEvidenceIdx] = useState<number>(0);
  const activeEvidenceSubset =
    subsetsWithEvidence[selectedEvidenceIdx] ?? subsetsWithEvidence[0] ?? null;

  // 合并架构定义项与历史已作答的自定义项，防止规则升级后丢失既有审核痕迹。
  const extraKeys = Object.keys(answers).filter(
    (key) => !checklistDefs.some((def) => def.key === key),
  );
  const displayChecklist: ManualChecklistItemDef[] = [
    ...checklistDefs,
    ...extraKeys.map((key) => ({
      key,
      title: `${key}（历史规则项）`,
      description: "",
      required: false,
    })),
  ];

  function updateAnswer(key: string, partial: Partial<ManualChecklistAnswer>): void {
    setAnswers((prev) => {
      const current = prev[key] ?? { key, status: "pending" as const, note: "" };
      return { ...prev, [key]: { ...current, ...partial } };
    });
  }

  function markAllChecklistPass(): void {
    setAnswers((prev) => {
      const next = { ...prev };
      for (const item of displayChecklist) {
        const current = next[item.key] ?? { key: item.key, status: "pending" as const, note: "" };
        next[item.key] = { ...current, status: "pass" };
      }
      return next;
    });
  }

  function handleSaveReview(): void {
    setNotice(null);
    const ordered: ManualChecklistAnswer[] = displayChecklist.map((item) => {
      const ans = answers[item.key];
      return {
        key: item.key,
        status: ans?.status ?? "pending",
        note: ans?.note ?? "",
      };
    });
    saveReview.mutate(
      {
        archId: check.arch_id,
        datasetId: check.dataset_id,
        payload: {
          manual_checklist: ordered,
          pipeline_decision: decision,
          decision_note: decisionNote.trim() || null,
        },
      },
      {
        onSuccess: () => {
          setNotice("人工复核清单与准入结论已保存。");
        },
      },
    );
  }

  function handleRunCheck(deep: boolean): void {
    setNotice(null);
    submitCheck.mutate(
      {
        archId: check.arch_id,
        payload: { dataset_ids: [check.dataset_id], deep },
      },
      {
        onSuccess: (job) => {
          onJobSubmitted(job);
        },
      },
    );
  }

  function handleToggleSubsetPath(subsetPath: string, checked: boolean): void {
    setSelectedSubsetPaths((prev) => {
      if (checked) return prev.includes(subsetPath) ? prev : [...prev, subsetPath];
      return prev.filter((item) => item !== subsetPath);
    });
  }

  function handleExportSelectedSubsets(format: "json" | "tsv"): void {
    if (selectedSubsetPaths.length === 0) return;
    setNotice(null);
    exportSubsetManifest.mutate(
      {
        archId: check.arch_id,
        query: {
          include_warn: true,
          dataset_ids: [check.dataset_id],
          subset_paths: selectedSubsetPaths,
        },
      },
      {
        onSuccess: (manifest) => {
          if (format === "json") {
            downloadManifestJson(manifest);
            setNotice(`已导出所选 ${String(manifest.subset_count)} 个通过子集 JSON 清单。`);
          } else {
            const result = downloadReleaseInputTsv(manifest);
            setNotice(
              `已导出所选 ${String(result.rowCount)} 个通过子集的 5 列 release-input.tsv（robot_config 列留空待补填）。`,
            );
          }
        },
      },
    );
  }

  function handleSaveSelectedSubsets(): void {
    if (selectedSubsetPaths.length === 0) return;
    setNotice(null);
    saveSubsetManifest.mutate(
      {
        archId: check.arch_id,
        payload: {
          include_warn: true,
          only_ready: false,
          exclude_stale: false,
          dataset_ids: [check.dataset_id],
          subset_paths: selectedSubsetPaths,
        },
      },
      {
        onSuccess: (saved) => {
          setSavedSubsetPath(saved.file_path);
          setNotice(
            `已保存所选 ${String(saved.manifest.subset_count)} 个子集清单至服务器：${saved.file_path}`,
          );
        },
      },
    );
  }

  const actionError =
    saveReview.error ?? submitCheck.error ?? exportSubsetManifest.error ?? saveSubsetManifest.error;

  return (
    <div className="models-stack">
      <ReviewHeaderCard
        check={check}
        entryPath={entryPath}
        submitting={submitCheck.isPending}
        refreshing={refreshing}
        onRefreshReport={onRefreshReport}
        onOpenFileViewer={onOpenFileViewer}
        onClose={onClose}
        onRunCheck={handleRunCheck}
      />

      <SampledSubsetsBanner autoReport={check.auto_report} subsetTotal={check.subset_total} />

      {notice && <Alert type="success" showIcon title={notice} />}
      {actionError && <DiagnosticCard failure={toFailureView(actionError)} />}

      <div className="models-review-grid">
        <div className="models-review-column">
          <Card size="small" title={reportTitle(report?.version)}>
            <SubsetDiagnosticsPanel
              datasetId={check.dataset_id}
              datasetLinks={check.dataset_links}
              subsets={report?.subsets ?? []}
              reportError={report?.error ?? null}
              selectedSubsetPaths={selectedSubsetPaths}
              exportBusy={exportSubsetManifest.isPending || saveSubsetManifest.isPending}
              savedSubsetPath={savedSubsetPath}
              onToggleSubset={handleToggleSubsetPath}
              onClearSelection={() => {
                setSelectedSubsetPaths([]);
              }}
              onExportJson={() => {
                handleExportSelectedSubsets("json");
              }}
              onExportTsv={() => {
                handleExportSelectedSubsets("tsv");
              }}
              onSaveL4={handleSaveSelectedSubsets}
              onClose={onClose}
            />
          </Card>
        </div>

        <div className="models-review-column">
          {activeEvidenceSubset?.evidence && (
            <Card
              size="small"
              title="历史检测证据"
              extra={
                subsetsWithEvidence.length > 1 ? (
                  <Select<number>
                    size="small"
                    aria-label="切换 L3 证据子集"
                    value={Math.min(selectedEvidenceIdx, subsetsWithEvidence.length - 1)}
                    options={subsetsWithEvidence.map((sub, idx) => ({
                      value: idx,
                      label: sub.subsetPath || `子集 ${String(idx + 1)}`,
                    }))}
                    onChange={setSelectedEvidenceIdx}
                  />
                ) : null
              }
            >
              <EvidenceCard evidence={activeEvidenceSubset.evidence} />
            </Card>
          )}

          <ManualChecklistCard
            displayChecklist={displayChecklist}
            answers={answers}
            decision={decision}
            decisionNote={decisionNote}
            saving={saveReview.isPending}
            onUpdateAnswer={updateAnswer}
            onMarkAllPass={markAllChecklistPass}
            onDecisionChange={setDecision}
            onNoteChange={setDecisionNote}
            onSave={handleSaveReview}
          />
        </div>
      </div>
    </div>
  );
}

function ReviewHeaderCard({
  check,
  entryPath,
  submitting,
  refreshing,
  onRefreshReport,
  onOpenFileViewer,
  onClose,
  onRunCheck,
}: {
  readonly check: DatasetArchCheck;
  readonly entryPath?: string;
  readonly submitting: boolean;
  readonly refreshing: boolean;
  readonly onRefreshReport: () => void;
  readonly onOpenFileViewer?: () => void;
  readonly onClose: () => void;
  readonly onRunCheck: (deep: boolean) => void;
}): ReactElement {
  return (
    <div className="models-drawer-banner">
      <Flex justify="space-between" align="center" gap="middle" wrap>
        <Space wrap size="small">
          <Typography.Text strong>{check.dataset_name ?? check.dataset_id}</Typography.Text>
          <Tag className="models-mono">{check.dataset_id}</Tag>
          <Tag className="models-mono">
            {check.arch_slug} · v{String(check.current_spec_version)}
          </Tag>
          <AutoVerdictTag verdict={check.auto_verdict} />
          <FreshnessTag freshness={check.freshness} />
          <PipelineDecisionTag decision={check.pipeline_decision} />
        </Space>
        <Space wrap size="small">
          <Link
            className="models-action-link"
            to="/datasets"
            search={entryPath ? { selected: entryPath } : { q: check.dataset_id }}
            onClick={onClose}
          >
            前往数据集详情 / 原文件查看器
          </Link>
          {onOpenFileViewer && (
            <Button
              size="small"
              onClick={() => {
                onClose();
                onOpenFileViewer();
              }}
            >
              打开原文件查看器
            </Button>
          )}
          <Button
            size="small"
            type="primary"
            loading={submitting}
            onClick={() => {
              onRunCheck(false);
            }}
          >
            快速抽样检查
          </Button>
          <Button
            size="small"
            loading={submitting}
            onClick={() => {
              onRunCheck(true);
            }}
          >
            深度全检
          </Button>
          <Button size="small" loading={refreshing} onClick={onRefreshReport}>
            刷新报告
          </Button>
          <Button
            size="small"
            disabled={!check.auto_report || refreshing}
            onClick={() => {
              downloadValidationReport(check);
            }}
          >
            下载校验报告 JSON
          </Button>
        </Space>
      </Flex>
      <div className="models-drawer-metrics">
        <span className="models-scope-pill">子集共 {String(check.subset_total)}</span>
        <span className="models-scope-pill">通过 {String(check.subset_passed)}</span>
        <span className="models-scope-pill">告警 {String(check.subset_warned)}</span>
        <span className="models-scope-pill">不通过 {String(check.subset_failed)}</span>
        {check.subset_skipped_offline > 0 && (
          <span className="models-scope-pill">离线跳过 {String(check.subset_skipped_offline)}</span>
        )}
        <span>
          {check.checked_at ? `检测时间：${formatDateTime(check.checked_at)}` : "尚未执行自动检测"}
        </span>
        {check.reviewed_by_name && check.reviewed_at && (
          <span>
            最近审核：{check.reviewed_by_name}（{formatDateTime(check.reviewed_at)}）
          </span>
        )}
      </div>
    </div>
  );
}

function ManualChecklistCard({
  displayChecklist,
  answers,
  decision,
  decisionNote,
  saving,
  onUpdateAnswer,
  onMarkAllPass,
  onDecisionChange,
  onNoteChange,
  onSave,
}: {
  readonly displayChecklist: readonly ManualChecklistItemDef[];
  readonly answers: Readonly<Record<string, ManualChecklistAnswer>>;
  readonly decision: PipelineDecision;
  readonly decisionNote: string;
  readonly saving: boolean;
  readonly onUpdateAnswer: (key: string, partial: Partial<ManualChecklistAnswer>) => void;
  readonly onMarkAllPass: () => void;
  readonly onDecisionChange: (value: PipelineDecision) => void;
  readonly onNoteChange: (value: string) => void;
  readonly onSave: () => void;
}): ReactElement {
  const hasPendingRequired = displayChecklist.some(
    (item) => item.required && (answers[item.key]?.status ?? "pending") === "pending",
  );
  return (
    <Card
      size="small"
      title="人工核对清单与放行结论"
      extra={
        displayChecklist.length > 0 ? (
          <Button size="small" onClick={onMarkAllPass}>
            一键全部设为通过
          </Button>
        ) : null
      }
    >
      <div className="models-stack">
        {displayChecklist.length === 0 ? (
          <div className="models-soft-panel">
            <Typography.Text type="secondary">
              当前架构未配置人工清单项，可直接给出放行结论。
            </Typography.Text>
          </div>
        ) : (
          <div className="models-soft-panel">
            {displayChecklist.map((item) => {
              const ans = answers[item.key] ?? {
                key: item.key,
                status: "pending" as const,
                note: "",
              };
              return (
                <div key={item.key} className="models-checklist-item">
                  <Flex justify="space-between" align="center" gap="small" wrap>
                    <Checkbox
                      checked={ans.status === "pass"}
                      onChange={(event) => {
                        onUpdateAnswer(item.key, {
                          status: event.target.checked ? "pass" : "pending",
                        });
                      }}
                    >
                      <Typography.Text strong>{item.title}</Typography.Text>
                      {item.required && <Tag color="orange">必核</Tag>}
                    </Checkbox>
                    <Select<ManualCheckStatus>
                      size="small"
                      aria-label={`${item.title} 复核状态`}
                      value={ans.status}
                      options={CHECK_STATUS_OPTIONS}
                      onChange={(next) => {
                        onUpdateAnswer(item.key, { status: next });
                      }}
                    />
                  </Flex>
                  {item.description && <div className="models-sub-caption">{item.description}</div>}
                  <Input
                    size="small"
                    aria-label={`${item.title} 备注`}
                    placeholder="填写逐项核对备注（可选）"
                    value={ans.note}
                    maxLength={1000}
                    onChange={(event) => {
                      onUpdateAnswer(item.key, { note: event.target.value });
                    }}
                  />
                </div>
              );
            })}
          </div>
        )}

        <div className="models-decision-zone">
          <div className="models-field">
            <label htmlFor="review-pipeline-decision" className="models-field-label">
              人工准入放行结论
            </label>
            <Select<PipelineDecision>
              id="review-pipeline-decision"
              aria-label="人工准入放行结论"
              value={decision}
              options={DECISION_OPTIONS}
              onChange={onDecisionChange}
            />
          </div>

          <div className="models-field">
            <label htmlFor="review-decision-note" className="models-field-label">
              审核总备注
            </label>
            <Input.TextArea
              id="review-decision-note"
              aria-label="审核总备注"
              rows={3}
              value={decisionNote}
              maxLength={4000}
              placeholder="记录需要适配的字段、维度映射说明或拒收原因…"
              onChange={(event) => {
                onNoteChange(event.target.value);
              }}
            />
          </div>

          {decision === "ready" && hasPendingRequired && (
            <Alert
              type="warning"
              showIcon
              title="仍有「必核」清单项处于待核对状态，建议逐项确认后再放行进管线。"
            />
          )}

          <div className="models-modal-footer">
            <Button type="primary" loading={saving} onClick={onSave}>
              保存人工审核
            </Button>
          </div>
        </div>
      </div>
    </Card>
  );
}

function SubsetDiagnosticsPanel({
  datasetId,
  datasetLinks,
  subsets,
  reportError,
  selectedSubsetPaths,
  exportBusy,
  savedSubsetPath,
  onToggleSubset,
  onClearSelection,
  onExportJson,
  onExportTsv,
  onSaveL4,
  onClose,
}: {
  readonly datasetId: string;
  readonly datasetLinks: DatasetArchCheck["dataset_links"];
  readonly subsets: readonly ParsedSubsetReport[];
  readonly reportError: string | null;
  readonly selectedSubsetPaths: readonly string[];
  readonly exportBusy: boolean;
  readonly savedSubsetPath: string | null;
  readonly onToggleSubset: (subsetPath: string, checked: boolean) => void;
  readonly onClearSelection: () => void;
  readonly onExportJson: () => void;
  readonly onExportTsv: () => void;
  readonly onSaveL4: () => void;
  readonly onClose: () => void;
}): ReactElement {
  const [page, setPage] = useState(1);
  if (reportError) {
    return <Alert type="error" showIcon title="自动检测异常" description={reportError} />;
  }
  if (subsets.length === 0) {
    return <Empty description="暂无子集自动检测结果，请先点击“快速抽样检查”或“深度全检”。" />;
  }
  const selectedSet = new Set(selectedSubsetPaths);
  const totalPages = Math.max(1, Math.ceil(subsets.length / SUBSET_PAGE_SIZE));
  const safePage = Math.min(page, totalPages);
  const startIdx = (safePage - 1) * SUBSET_PAGE_SIZE;
  const visibleSubsets =
    subsets.length > SUBSET_PAGE_SIZE
      ? subsets.slice(startIdx, startIdx + SUBSET_PAGE_SIZE)
      : subsets;
  const items = visibleSubsets.map((subset, offset) => {
    const idx = startIdx + offset;
    const selectable =
      Boolean(subset.subsetPath) && (subset.verdict === "pass" || subset.verdict === "warn");
    return {
      key: String(idx),
      label: (
        <Flex justify="space-between" align="center" gap="small" wrap>
          <Space size="small">
            {selectable && (
              <span
                onClick={(event) => {
                  event.stopPropagation();
                }}
              >
                <Checkbox
                  aria-label={`选择导出子集 ${subset.subsetPath}`}
                  checked={selectedSet.has(subset.subsetPath)}
                  onChange={(event) => {
                    onToggleSubset(subset.subsetPath, event.target.checked);
                  }}
                />
              </span>
            )}
            <span className="models-mono">{subset.subsetPath || `子集 ${String(idx + 1)}`}</span>
          </Space>
          <Space size="small" wrap>
            {subset.storageRootName && <Tag>{subset.storageRootName}</Tag>}
            <SubsetVerdictBadge verdict={subset.verdict} />
          </Space>
        </Flex>
      ),
      children: (
        <SubsetDetailBody
          datasetId={datasetId}
          datasetLinks={datasetLinks}
          subset={subset}
          onClose={onClose}
        />
      ),
    };
  });
  return (
    <div className="models-stack">
      {selectedSubsetPaths.length > 0 && (
        <div className="models-path-callout">
          <Flex justify="space-between" align="center" gap="small" wrap>
            <Typography.Text strong>
              已勾选 {String(selectedSubsetPaths.length)} 个通过子集
            </Typography.Text>
            <Space wrap size="small">
              <Button size="small" loading={exportBusy} onClick={onExportJson}>
                导出子集 JSON
              </Button>
              <Button size="small" loading={exportBusy} onClick={onExportTsv}>
                导出子集 TSV
              </Button>
              <Button size="small" type="primary" ghost loading={exportBusy} onClick={onSaveL4}>
                保存子集至 L4
              </Button>
              <Button size="small" type="text" onClick={onClearSelection}>
                清空勾选
              </Button>
            </Space>
          </Flex>
          {savedSubsetPath && <pre className="models-path-code">{savedSubsetPath}</pre>}
        </div>
      )}
      <Collapse key={String(safePage)} defaultActiveKey={[String(startIdx)]} items={items} />
      {subsets.length > SUBSET_PAGE_SIZE && (
        <Flex justify="end">
          <Pagination
            size="small"
            current={safePage}
            defaultPageSize={SUBSET_PAGE_SIZE}
            pageSize={SUBSET_PAGE_SIZE}
            total={subsets.length}
            showSizeChanger={false}
            onChange={(nextPage) => {
              setPage(nextPage);
            }}
          />
        </Flex>
      )}
    </div>
  );
}

function SubsetVerdictBadge({
  verdict,
}: {
  readonly verdict: ParsedSubsetReport["verdict"];
}): ReactElement {
  if (verdict === "pass") return <Tag color="success">通过</Tag>;
  if (verdict === "warn") return <Tag color="warning">告警</Tag>;
  if (verdict === "fail") return <Tag color="error">不通过</Tag>;
  if (verdict === "skipped_offline") return <Tag color="orange">离线跳过</Tag>;
  return <Tag color="error">异常</Tag>;
}

function SubsetDetailBody({
  datasetId,
  datasetLinks,
  subset,
  onClose,
}: {
  readonly datasetId: string;
  readonly datasetLinks: DatasetArchCheck["dataset_links"];
  readonly subset: ParsedSubsetReport;
  readonly onClose: () => void;
}): ReactElement {
  return (
    <div className="models-stack">
      {subset.verdict === "skipped_offline" && (
        <Alert
          type="warning"
          showIcon
          title="存储盘离线已跳过（未计为不通过）"
          description={
            subset.offlineDetail ??
            subset.offlineReason ??
            "目标存储盘当前离线，请恢复挂载后重新检查。"
          }
        />
      )}
      {subset.error && (
        <Alert type="error" showIcon title="子集校验执行异常" description={subset.error} />
      )}
      {subset.shallow && (
        <Space wrap size="small">
          {subset.shallow.codebaseVersion && <Tag>版本：{subset.shallow.codebaseVersion}</Tag>}
          {subset.shallow.robotType && <Tag>机型：{subset.shallow.robotType}</Tag>}
          {subset.shallow.fps !== null && <Tag>FPS：{String(subset.shallow.fps)}</Tag>}
          {subset.shallow.totalEpisodes !== null && (
            <Tag>集数：{String(subset.shallow.totalEpisodes)}</Tag>
          )}
          {subset.shallow.totalFrames !== null && (
            <Tag>总帧数：{String(subset.shallow.totalFrames)}</Tag>
          )}
        </Space>
      )}
      <CheckListBlock
        title="检查结果与证据"
        items={subset.l1Checks}
        datasetId={datasetId}
        datasetLinks={datasetLinks}
        subsetPath={subset.subsetPath}
        onClose={onClose}
      />
      <CheckListBlock
        title="质量预警项（L2）明细"
        items={subset.l2Checks}
        datasetId={datasetId}
        datasetLinks={datasetLinks}
        subsetPath={subset.subsetPath}
        onClose={onClose}
      />
    </div>
  );
}

function CheckItemStatusTag({
  status,
}: {
  readonly status: ParsedCheckItem["status"];
}): ReactElement {
  if (status === "pass") return <Tag color="success">通过</Tag>;
  if (status === "incomplete") return <Tag color="warning">未完成</Tag>;
  if (status === "warn") return <Tag color="warning">告警</Tag>;
  if (status === "fail") return <Tag color="error">不通过</Tag>;
  return <Tag color="default">跳过</Tag>;
}

function checkRowClassName(status: ParsedCheckItem["status"]): string {
  if (status === "pass") return "models-check-row models-check-pass";
  if (status === "warn") return "models-check-row models-check-warn";
  if (status === "fail") return "models-check-row models-check-fail";
  return "models-check-row";
}

function normalizePosixPath(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "";
  const stripped = trimmed.replace(/\/+$/u, "");
  return stripped || "/";
}

function buildRepairToolsSearch(params: {
  readonly toolId: string;
  readonly mode: string;
  readonly datasetId: string;
  readonly datasetLinks: DatasetArchCheck["dataset_links"];
  readonly subsetPath: string;
}): ToolsSearch {
  const normalizedSubset = normalizePosixPath(params.subsetPath);
  if (normalizedSubset) {
    // 子集路径精确匹配数据集的唯一导航链接时，使用 datasetId + linkName 精准定位并直接关联刷新签名；
    // 子集位于容器链接内部子路径（或未唯一匹配）时，保留精确 inputPath，绝不误修同容器其他子集。
    const exactMatches = params.datasetLinks.filter(
      (link) => normalizePosixPath(link.source_path) === normalizedSubset,
    );
    if (exactMatches.length === 1 && exactMatches[0]?.name) {
      return {
        toolId: params.toolId,
        mode: params.mode,
        datasetId: params.datasetId,
        linkName: exactMatches[0].name,
      };
    }
  }
  return {
    toolId: params.toolId,
    mode: params.mode,
    inputPath: params.subsetPath || undefined,
  };
}

function CheckListBlock({
  title,
  items,
  datasetId,
  datasetLinks,
  subsetPath,
  onClose,
}: {
  readonly title: string;
  readonly items: readonly ParsedCheckItem[];
  readonly datasetId: string;
  readonly datasetLinks: DatasetArchCheck["dataset_links"];
  readonly subsetPath: string;
  readonly onClose: () => void;
}): ReactElement {
  if (items.length === 0) return <></>;
  return (
    <div className="models-stack">
      <Typography.Text strong>{title}</Typography.Text>
      {items.map((item, idx) => {
        const repairTarget = resolveCheckRepairTarget(item);
        const repairSearch = repairTarget
          ? buildRepairToolsSearch({
              toolId: repairTarget.toolId,
              mode: repairTarget.mode,
              datasetId,
              datasetLinks,
              subsetPath,
            })
          : null;
        return (
          <div key={`${item.code}-${String(idx)}`} className={checkRowClassName(item.status)}>
            <Flex justify="space-between" align="center" gap="small" wrap>
              <Typography.Text strong>{item.title}</Typography.Text>
              <Space size="small" wrap>
                {item.code && <span className="models-mono">{item.code}</span>}
                <CheckItemStatusTag status={item.status} />
                {/* L1 失败项命中已知修复映射时直跳 /tools：直连子集传 datasetId+linkName，容器子路径保留精确 inputPath。 */}
                {repairTarget && repairSearch && (
                  <Link
                    className="models-action-link"
                    to="/tools"
                    search={repairSearch}
                    onClick={onClose}
                  >
                    {`前往工具库修复（${repairTarget.mode}）`}
                  </Link>
                )}
              </Space>
            </Flex>
            {item.detail && <div className="models-sub-caption">{item.detail}</div>}
          </div>
        );
      })}
    </div>
  );
}

function formatFloat(value: number): string {
  return Number.isInteger(value) ? String(value) : value.toFixed(3);
}

function dimColumns(): ColumnsType<ParsedDimRange> {
  return [
    {
      title: "维",
      dataIndex: "index",
      width: 52,
      render: (idx: number) => <span className="models-mono">{String(idx)}</span>,
    },
    {
      title: "维度名称",
      dataIndex: "name",
      render: (name: string | null) => <span className="models-mono">{name ?? "未命名"}</span>,
    },
    {
      title: "min",
      dataIndex: "minValue",
      render: (v: number) => <span className="models-mono">{formatFloat(v)}</span>,
    },
    {
      title: "p50",
      dataIndex: "p50Value",
      render: (v: number) => <span className="models-mono">{formatFloat(v)}</span>,
    },
    {
      title: "max",
      dataIndex: "maxValue",
      render: (v: number) => <span className="models-mono">{formatFloat(v)}</span>,
    },
    {
      title: "std",
      dataIndex: "stdValue",
      render: (v: number) => <span className="models-mono">{formatFloat(v)}</span>,
    },
  ];
}

function videoColumns(): ColumnsType<ParsedVideoKey> {
  return [
    {
      title: "相机键",
      dataIndex: "key",
      render: (key: string, row) => (
        <Space size="small" wrap>
          <span className="models-mono">{key}</span>
          {row.isDepthMap && <Tag>深度图</Tag>}
        </Space>
      ),
    },
    {
      title: "分辨率",
      key: "res",
      render: (_, row) => {
        const w = row.probedWidth ?? row.declaredWidth;
        const h = row.probedHeight ?? row.declaredHeight;
        return (
          <span className="models-mono">
            {w !== null && h !== null ? `${String(w)}×${String(h)}` : "未知"}
          </span>
        );
      },
    },
    {
      title: "编码",
      key: "codec",
      render: (_, row) => (
        <span className="models-mono">{row.probedCodec ?? row.declaredCodec ?? "未知"}</span>
      ),
    },
    {
      title: "画幅比",
      key: "aspect",
      render: (_, row) => (
        <span className="models-mono">
          {row.aspectRatio !== null ? row.aspectRatio.toFixed(2) : "-"}
        </span>
      ),
    },
    {
      title: "B 帧",
      key: "bframes",
      render: (_, row) => {
        if (row.hasBFrames === false) return <Tag color="success">0 B 帧</Tag>;
        if (row.hasBFrames === true) return <Tag color="error">含 B 帧</Tag>;
        return <Tag>未探测</Tag>;
      },
    },
  ];
}

function EvidenceCard({ evidence }: { readonly evidence: ParsedEvidence }): ReactElement {
  return (
    <div className="models-stack">
      <div className="models-scope-row">
        <span className="models-scope-pill">
          已抽样 {String(evidence.sampledEpisodeIndices.length)} 集
        </span>
        <span className="models-scope-pill">共 {String(evidence.sampledFrameCount)} 帧</span>
      </div>

      <div className="models-evidence-block">
        <div className="models-panel-head">
          <Typography.Text strong>状态维度 state_names 与量程</Typography.Text>
          <span className="models-step-pill-note">{String(evidence.stateNames.length)} 维</span>
        </div>
        {evidence.stateNames.length > 0 && (
          <div className="models-sub-caption models-mono">{evidence.stateNames.join(", ")}</div>
        )}
        {evidence.stateDimRanges.length > 0 && (
          <Table<ParsedDimRange>
            size="small"
            rowKey="index"
            pagination={false}
            dataSource={[...evidence.stateDimRanges]}
            columns={dimColumns()}
            scroll={{ x: "max-content" }}
          />
        )}
      </div>

      <div className="models-evidence-block">
        <div className="models-panel-head">
          <Typography.Text strong>动作维度 action_names 与量程</Typography.Text>
          <span className="models-step-pill-note">{String(evidence.actionNames.length)} 维</span>
        </div>
        {evidence.actionNames.length > 0 && (
          <div className="models-sub-caption models-mono">{evidence.actionNames.join(", ")}</div>
        )}
        {evidence.actionDimRanges.length > 0 && (
          <Table<ParsedDimRange>
            size="small"
            rowKey="index"
            pagination={false}
            dataSource={[...evidence.actionDimRanges]}
            columns={dimColumns()}
            scroll={{ x: "max-content" }}
          />
        )}
      </div>

      <div className="models-evidence-block">
        <div className="models-panel-head">
          <Typography.Text strong>相机与视频流 video_keys</Typography.Text>
          <span className="models-step-pill-note">{String(evidence.videoKeys.length)} 路</span>
        </div>
        {evidence.videoKeys.length > 0 ? (
          <Table<ParsedVideoKey>
            size="small"
            rowKey="key"
            pagination={false}
            dataSource={[...evidence.videoKeys]}
            columns={videoColumns()}
            scroll={{ x: "max-content" }}
          />
        ) : (
          <div className="models-sub-caption">未探测到视频流特征。</div>
        )}
      </div>

      <div className="models-evidence-block">
        <div className="models-panel-head">
          <Typography.Text strong>代表性任务指令 sample_tasks</Typography.Text>
          <span className="models-step-pill-note">{String(evidence.sampleTasks.length)} 条</span>
        </div>
        {evidence.sampleTasks.length > 0 ? (
          <Flex wrap gap="small">
            {evidence.sampleTasks.map((task, idx) => (
              <Tag key={`${task}-${String(idx)}`}>{task}</Tag>
            ))}
          </Flex>
        ) : (
          <div className="models-sub-caption">未抽样到任务指令文本。</div>
        )}
      </div>
    </div>
  );
}
