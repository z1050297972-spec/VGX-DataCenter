// Tab 3 · 权重仓库：按架构/类型/磁盘状态/生命周期筛选、一级目录扫描入账、手动占位复制路径与非删盘状态流转。
import { useState, type ReactElement } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import {
  Alert,
  Button,
  Card,
  Flex,
  Input,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import {
  WEIGHT_DISK_STATUS_LABELS,
  WEIGHT_KIND_LABELS,
  WEIGHT_STATUS_LABELS,
  type ModelWeight,
  type WeightDiskStatus,
  type WeightKind,
  type WeightStatus,
} from "../api/models";
import { toFailureView } from "../api/problems";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { formatBytes } from "../datasets/formatBytes";
import { InlineJobProgressBanner } from "../jobs/InlineJobProgressBanner";
import { formatDateTime } from "../time";
import { useStorageRoots } from "../storage/queries";
import {
  useModelArchitectures,
  useModelJobFeedback,
  useModelSettings,
  useModelWeights,
  useScanModelWeights,
  useSetModelWeightStatus,
} from "./queries";
import { copyTextToClipboard, WeightDiskStatusTag, WeightKindTag, WeightStatusTag } from "./badges";
import { WeightFormModal, type WeightCreatePrefill } from "./WeightFormModal";
import { WeightsScanModal } from "./WeightsScanModal";

const KIND_OPTIONS = (Object.keys(WEIGHT_KIND_LABELS) as WeightKind[]).map((value) => ({
  value,
  label: WEIGHT_KIND_LABELS[value],
}));

const DISK_STATUS_OPTIONS = (Object.keys(WEIGHT_DISK_STATUS_LABELS) as WeightDiskStatus[]).map(
  (value) => ({
    value,
    label: WEIGHT_DISK_STATUS_LABELS[value],
  }),
);

const STATUS_OPTIONS = (Object.keys(WEIGHT_STATUS_LABELS) as WeightStatus[]).map((value) => ({
  value,
  label: WEIGHT_STATUS_LABELS[value],
}));

interface WeightModalState {
  readonly open: boolean;
  readonly sessionId: number;
  readonly mode: "create" | "edit";
  readonly weight: ModelWeight | null;
  readonly prefill: WeightCreatePrefill | null;
}

const INITIAL_MODAL: WeightModalState = {
  open: false,
  sessionId: 0,
  mode: "create",
  weight: null,
  prefill: null,
};

/** 单条权重默认展示的关联数据集标签上限，超出折叠以保持列表紧凑。 */
const MAX_VISIBLE_DATASET_TAGS = 3;

function buildWeightColumns(handlers: {
  readonly copiedId: number | null;
  readonly expandedWeightIds: ReadonlySet<number>;
  readonly onToggleDatasets: (weightId: number) => void;
  readonly onCopyPath: (weight: ModelWeight) => void;
  readonly onEdit: (weight: ModelWeight) => void;
  readonly onStatusChange: (weight: ModelWeight, status: WeightStatus) => void;
}): ColumnsType<ModelWeight> {
  return [
    {
      title: "权重名称与说明",
      key: "name",
      render: (_, row) => (
        <div className="models-cell-stack">
          <Typography.Text strong>{row.name}</Typography.Text>
          {row.description && (
            <Typography.Text type="secondary" className="models-sub-caption">
              {row.description}
            </Typography.Text>
          )}
        </div>
      ),
    },
    {
      title: "所属架构",
      key: "arch",
      render: (_, row) =>
        row.arch_id == null ? (
          <Flex vertical gap={2}>
            <Tag>独立模型（不绑定架构）</Tag>
            <span className="models-sub-caption models-mono">
              {row.base_rel_dir
                ? `${row.storage_root_name}:${row.base_rel_dir}`
                : row.storage_root_name}
            </span>
          </Flex>
        ) : (
          <Flex vertical gap={2}>
            <span>{row.arch_name}</span>
            <span className="models-sub-caption models-mono">{row.arch_slug}</span>
          </Flex>
        ),
    },
    {
      title: "类型",
      key: "kind",
      render: (_, row) => <WeightKindTag kind={row.weight_kind} />,
    },
    {
      title: "路径（可一键复制）",
      key: "path",
      render: (_, row) => (
        <div className="models-cell-stack">
          <Flex align="center" gap="small" wrap>
            <Tooltip title={row.full_disk_path ?? undefined}>
              <span className="models-mono">{row.storage_rel_path}</span>
            </Tooltip>
            <Button
              size="small"
              aria-label={`复制路径 ${row.name}`}
              onClick={() => {
                handlers.onCopyPath(row);
              }}
            >
              {handlers.copiedId === row.weight_id ? "已复制" : "复制路径"}
            </Button>
          </Flex>
          {row.full_disk_path && (
            <span className="models-sub-caption models-mono">{row.full_disk_path}</span>
          )}
        </div>
      ),
    },
    {
      title: "磁盘状态与大小",
      key: "disk",
      render: (_, row) => (
        <Flex vertical gap={2}>
          <Space size="small" wrap>
            <WeightDiskStatusTag status={row.disk_status} />
            <span className="models-mono">{formatBytes(row.size_bytes)}</span>
          </Space>
          <span className="models-sub-caption">
            {row.file_count !== null ? `${String(row.file_count)} 文件` : "未统计文件数"}
            {row.size_checked_at ? ` · ${formatDateTime(row.size_checked_at)}` : ""}
          </span>
        </Flex>
      ),
    },
    {
      title: "关联训练数据集",
      key: "datasets",
      render: (_, row) => {
        if (row.dataset_ids.length === 0) {
          return <Typography.Text type="secondary">未关联</Typography.Text>;
        }
        const expanded = handlers.expandedWeightIds.has(row.weight_id);
        const hiddenCount = row.dataset_ids.length - MAX_VISIBLE_DATASET_TAGS;
        const visibleIds =
          expanded || hiddenCount <= 0
            ? row.dataset_ids
            : row.dataset_ids.slice(0, MAX_VISIBLE_DATASET_TAGS);
        return (
          <Flex wrap gap={4} align="center">
            {visibleIds.map((dsId) => {
              const dsName = row.dataset_names?.[dsId];
              return (
                <Link key={dsId} aria-label={dsId} to="/datasets" search={{ q: dsId }}>
                  <Tag color="geekblue" className="models-mono">
                    {dsName ? `${dsName} (${dsId})` : dsId}
                  </Tag>
                </Link>
              );
            })}
            {hiddenCount > 0 && (
              <Button
                type="link"
                size="small"
                aria-label={
                  expanded
                    ? `收起关联数据集 ${row.name}`
                    : `展开其余 ${String(hiddenCount)} 个关联数据集 ${row.name}`
                }
                onClick={() => {
                  handlers.onToggleDatasets(row.weight_id);
                }}
              >
                {expanded ? "收起" : `+${String(hiddenCount)} 展开`}
              </Button>
            )}
          </Flex>
        );
      },
    },
    {
      title: "台账状态",
      key: "status",
      render: (_, row) => <WeightStatusTag status={row.status} />,
    },
    {
      title: "操作",
      key: "actions",
      render: (_, row) => (
        <Space size="small" wrap>
          <Button
            aria-label="编辑"
            size="small"
            onClick={() => {
              handlers.onEdit(row);
            }}
          >
            编辑
          </Button>
          {row.status === "active" ? (
            <>
              <Popconfirm
                title={`将权重「${row.name}」归档？`}
                description="仅修改平台台账状态为已归档，绝不删除任何磁盘权重文件。"
                okText="确认归档"
                cancelText="取消"
                onConfirm={() => {
                  handlers.onStatusChange(row, "archived");
                }}
              >
                <Button aria-label="归档" size="small">
                  归档
                </Button>
              </Popconfirm>
              <Popconfirm
                title={`将权重「${row.name}」停用？`}
                description="仅修改平台台账状态为已停用，绝不删除任何磁盘权重文件。"
                okText="确认停用"
                cancelText="取消"
                onConfirm={() => {
                  handlers.onStatusChange(row, "retired");
                }}
              >
                <Button aria-label="停用" size="small" danger>
                  停用
                </Button>
              </Popconfirm>
            </>
          ) : (
            <Button
              aria-label="恢复"
              size="small"
              onClick={() => {
                handlers.onStatusChange(row, "active");
              }}
            >
              恢复
            </Button>
          )}
        </Space>
      ),
    },
  ];
}

export type WeightArchFilterValue = number | "standalone";

function buildWeightFilterQuery(state: {
  readonly archFilter: WeightArchFilterValue | undefined;
  readonly kindFilter: WeightKind | undefined;
  readonly diskStatusFilter: WeightDiskStatus | undefined;
  readonly statusFilter: WeightStatus | undefined;
  readonly searchText: string;
}) {
  return {
    arch_id: typeof state.archFilter === "number" ? state.archFilter : null,
    standalone_only: state.archFilter === "standalone" ? true : undefined,
    weight_kind: state.kindFilter ?? null,
    disk_status: state.diskStatusFilter ?? null,
    status: state.statusFilter ?? null,
    search: state.searchText.trim() || null,
  };
}

function WeightsSummaryStrip({
  totalCount,
  totalSizeBytes,
  items,
}: {
  readonly totalCount: number;
  readonly totalSizeBytes: number;
  readonly items: readonly ModelWeight[];
}): ReactElement {
  const transferringCount = items.filter((item) => item.disk_status === "transferring").length;
  const missingCount = items.filter((item) => item.disk_status === "missing").length;
  const hasAlert = transferringCount > 0 || missingCount > 0;
  return (
    <div className="models-stats-grid">
      <div className="models-stat-card models-stat-card-tinted">
        <span className="models-stat-label">当前筛选权重总数</span>
        <span className="models-stat-value">{String(totalCount)}</span>
      </div>
      <div className="models-stat-card models-stat-card-tinted">
        <span className="models-stat-label">权重总占用空间</span>
        <span className="models-stat-value">{formatBytes(totalSizeBytes)}</span>
      </div>
      <div
        className={
          hasAlert
            ? "models-stat-card models-stat-card-warn"
            : "models-stat-card models-stat-card-tinted"
        }
      >
        <span className="models-stat-label">传输中 / 缺失预警</span>
        <span className="models-stat-value">
          {String(transferringCount)} / {String(missingCount)}
        </span>
      </div>
    </div>
  );
}

export interface WeightsTabProps {
  readonly initialArchId?: number;
  readonly onArchIdChange?: (archId: number | undefined) => void;
}

function useSyncedArchFilter(
  initialArchId: number | undefined,
): [WeightArchFilterValue | undefined, (next: WeightArchFilterValue | undefined) => void] {
  const [syncedPropArchId, setSyncedPropArchId] = useState<number | undefined>(initialArchId);
  const [archFilter, setArchFilter] = useState<WeightArchFilterValue | undefined>(initialArchId);
  if (syncedPropArchId !== initialArchId) {
    setSyncedPropArchId(initialArchId);
    setArchFilter(initialArchId);
  }
  return [archFilter, setArchFilter];
}

function resolveRefreshScanArchId(
  architectures: readonly {
    arch_id: number;
    storage_root_name: string | null;
    base_rel_dir: string | null;
  }[],
  archFilter: WeightArchFilterValue | undefined,
): number | undefined {
  if (archFilter === "standalone") return undefined;
  if (typeof archFilter === "number") return archFilter;
  const scannable = architectures.filter((item) =>
    Boolean(item.storage_root_name && item.base_rel_dir),
  );
  return scannable.length === 1 ? scannable[0]?.arch_id : undefined;
}

function WeightsJobFeedback({
  scanOpen,
  feedback,
}: {
  readonly scanOpen: boolean;
  readonly feedback: ReturnType<typeof useModelJobFeedback>;
}): ReactElement | null {
  if (scanOpen || !feedback.bannerJob) return null;
  return (
    <>
      <InlineJobProgressBanner
        job={feedback.bannerJob}
        labelPrefix="权重目录扫描"
        onClose={feedback.failedSettledJob ? feedback.clearJobFeedback : undefined}
      />
      {feedback.failedSettledJob && feedback.failedSettledJob.diagnostics.length > 0 && (
        <JobDiagnosticCard job={feedback.failedSettledJob} />
      )}
    </>
  );
}

/** Tab 3：模型权重仓库台账页签（严格禁止任何物理删除磁盘文件按钮）。 */
export function WeightsTab({ initialArchId, onArchIdChange }: WeightsTabProps): ReactElement {
  const queryClient = useQueryClient();
  const [archFilter, setArchFilter] = useSyncedArchFilter(initialArchId);
  const [kindFilter, setKindFilter] = useState<WeightKind | undefined>(undefined);
  const [diskStatusFilter, setDiskStatusFilter] = useState<WeightDiskStatus | undefined>(undefined);
  const [statusFilter, setStatusFilter] = useState<WeightStatus | undefined>(undefined);
  const [searchText, setSearchText] = useState("");

  const [modalState, setModalState] = useState<WeightModalState>(INITIAL_MODAL);
  const [scanOpen, setScanOpen] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<number | null>(null);
  const [expandedWeightIds, setExpandedWeightIds] = useState<ReadonlySet<number>>(() => new Set());

  const archQuery = useModelArchitectures(true);
  const settingsQuery = useModelSettings();
  const rootsQuery = useStorageRoots();
  const architectures = archQuery.data?.items ?? [];
  const storageRoots = rootsQuery.data?.items ?? [];

  const weightsQuery = useModelWeights(
    buildWeightFilterQuery({
      archFilter,
      kindFilter,
      diskStatusFilter,
      statusFilter,
      searchText,
    }),
  );
  const items = weightsQuery.data?.items ?? [];

  const setStatusMutation = useSetModelWeightStatus();
  const scanMutation = useScanModelWeights();
  const jobFeedback = useModelJobFeedback((_settled, succeeded) => {
    void queryClient.invalidateQueries({ queryKey: ["models"] });
    if (succeeded) {
      setNotice("权重大小与磁盘状态扫描已完成，已刷新权重台账。");
    } else {
      setNotice(null);
    }
  });

  function openCreate(prefill: WeightCreatePrefill | null): void {
    setNotice(null);
    setModalState((prev) => ({
      open: true,
      sessionId: prev.sessionId + 1,
      mode: "create",
      weight: null,
      prefill,
    }));
  }

  function openEdit(weight: ModelWeight): void {
    setNotice(null);
    setModalState((prev) => ({
      open: true,
      sessionId: prev.sessionId + 1,
      mode: "edit",
      weight,
      prefill: null,
    }));
  }

  function handleRefreshSizes(): void {
    setNotice(null);
    const targetArchId = resolveRefreshScanArchId(architectures, archFilter);
    if (targetArchId !== undefined) {
      scanMutation.mutate(
        {
          archId: targetArchId,
          payload: { auto_register: false, default_weight_kind: "other" },
        },
        {
          onSuccess: (job) => {
            jobFeedback.trackSubmittedJob(job);
            setNotice(
              `已触发权重大小与磁盘状态扫描作业（#${job.job_id}），可打开扫描窗口查看进度。`,
            );
          },
        },
      );
      return;
    }
    setScanOpen(true);
  }

  function handleStatusChange(weight: ModelWeight, nextStatus: WeightStatus): void {
    setNotice(null);
    setStatusMutation.mutate(
      { weightId: weight.weight_id, payload: { status: nextStatus } },
      {
        onSuccess: () => {
          setNotice(
            `已将权重「${weight.name}」台账状态更新为「${WEIGHT_STATUS_LABELS[nextStatus]}」（未删除磁盘文件）。`,
          );
        },
      },
    );
  }

  async function handleCopyWeightPath(weight: ModelWeight): Promise<void> {
    const rel = weight.base_rel_dir
      ? `${weight.base_rel_dir}/${weight.storage_rel_path}`
      : weight.storage_rel_path;
    const target = weight.full_disk_path ?? rel;
    await copyTextToClipboard(target);
    setCopiedId(weight.weight_id);
  }

  function handleToggleDatasets(weightId: number): void {
    setExpandedWeightIds((prev) => {
      const next = new Set(prev);
      if (next.has(weightId)) next.delete(weightId);
      else next.add(weightId);
      return next;
    });
  }

  const columns = buildWeightColumns({
    copiedId,
    expandedWeightIds,
    onToggleDatasets: handleToggleDatasets,
    onCopyPath: (weight) => {
      void handleCopyWeightPath(weight);
    },
    onEdit: openEdit,
    onStatusChange: handleStatusChange,
  });

  const activeError =
    archQuery.error ?? weightsQuery.error ?? setStatusMutation.error ?? scanMutation.error;

  return (
    <div className="models-tab-body">
      {activeError && <DiagnosticCard failure={toFailureView(activeError)} />}
      {notice && <Alert type="success" showIcon title={notice} />}
      <WeightsJobFeedback scanOpen={scanOpen} feedback={jobFeedback} />

      <Card size="small">
        <div className="models-stack">
          <div className="models-weights-filters">
            <div className="models-field">
              <label htmlFor="weights-arch-filter" className="models-field-label">
                架构 / 归属
              </label>
              <Select<WeightArchFilterValue>
                id="weights-arch-filter"
                aria-label="按架构筛选权重"
                className="models-full-width"
                virtual={false}
                allowClear
                placeholder="全部架构与独立模型"
                value={archFilter}
                options={[
                  {
                    value: "standalone",
                    label: "独立模型（不绑定架构，如 Qwen / FLUX / SAM）",
                  },
                  ...architectures.map((arch) => ({
                    value: arch.arch_id,
                    label: `${arch.name} (${arch.slug})`,
                  })),
                ]}
                onChange={(next: WeightArchFilterValue | undefined) => {
                  setArchFilter(next);
                  onArchIdChange?.(typeof next === "number" ? next : undefined);
                }}
              />
            </div>
            <div className="models-field">
              <label htmlFor="weights-kind-filter" className="models-field-label">
                权重类型
              </label>
              <Select<WeightKind>
                id="weights-kind-filter"
                aria-label="按权重类型筛选"
                className="models-full-width"
                allowClear
                placeholder="全部类型"
                value={kindFilter}
                options={KIND_OPTIONS}
                onChange={(next) => {
                  setKindFilter(next);
                }}
              />
            </div>
            <div className="models-field">
              <label htmlFor="weights-disk-filter" className="models-field-label">
                磁盘状态
              </label>
              <Select<WeightDiskStatus>
                id="weights-disk-filter"
                aria-label="按磁盘状态筛选"
                className="models-full-width"
                allowClear
                placeholder="全部状态"
                value={diskStatusFilter}
                options={DISK_STATUS_OPTIONS}
                onChange={(next) => {
                  setDiskStatusFilter(next);
                }}
              />
            </div>
            <div className="models-field">
              <label htmlFor="weights-status-filter" className="models-field-label">
                台账状态
              </label>
              <Select<WeightStatus>
                id="weights-status-filter"
                aria-label="按台账状态筛选"
                className="models-full-width"
                allowClear
                placeholder="全部状态"
                value={statusFilter}
                options={STATUS_OPTIONS}
                onChange={(next) => {
                  setStatusFilter(next);
                }}
              />
            </div>
            <div className="models-field">
              <label htmlFor="weights-search-input" className="models-field-label">
                关键词搜索
              </label>
              <Input
                id="weights-search-input"
                aria-label="搜索权重"
                className="models-full-width"
                allowClear
                placeholder="名称 / 相对路径 / 说明"
                value={searchText}
                onChange={(event) => {
                  setSearchText(event.target.value);
                }}
              />
            </div>
          </div>

          <WeightsSummaryStrip
            totalCount={weightsQuery.data?.total_count ?? 0}
            totalSizeBytes={weightsQuery.data?.total_size_bytes ?? 0}
            items={items}
          />

          <div className="models-toolbar-footer">
            <Space wrap size="small">
              <Tooltip title="手动登记已有权重（含 Qwen/FLUX/SAM 等独立模型），或提前占位生成目标路径方便同步文件">
                <Button
                  type="primary"
                  onClick={() => {
                    if (archFilter === "standalone") {
                      openCreate({ standalone: true });
                    } else if (typeof archFilter === "number") {
                      openCreate({ archId: archFilter });
                    } else {
                      openCreate(null);
                    }
                  }}
                >
                  手动登记 / 占位
                </Button>
              </Tooltip>
              <Tooltip title="扫描架构权重目录的第一层子目录，发现未登记的新权重并一键预填">
                <Button
                  onClick={() => {
                    setScanOpen(true);
                  }}
                >
                  扫描新权重并入账
                </Button>
              </Tooltip>
              <Tooltip title="只读重新统计权重体积、文件数与磁盘在线状态">
                <Button loading={scanMutation.isPending} onClick={handleRefreshSizes}>
                  刷新大小与磁盘状态
                </Button>
              </Tooltip>
            </Space>
            <span className="models-step-pill-note">
              仅管理权重台账与只读体积观测，不提供任何物理删盘操作
            </span>
          </div>
        </div>
      </Card>

      <Card>
        <Table<ModelWeight>
          rowKey="weight_id"
          loading={weightsQuery.isPending}
          dataSource={items}
          columns={columns}
          pagination={{ pageSize: 20, showSizeChanger: false }}
          scroll={{ x: "max-content" }}
        />
      </Card>

      {modalState.open && (
        <WeightFormModal
          open={modalState.open}
          sessionId={modalState.sessionId}
          mode={modalState.mode}
          weight={modalState.weight}
          prefill={modalState.prefill}
          architectures={architectures}
          storageRoots={storageRoots}
          settings={settingsQuery.data}
          onClose={() => {
            setModalState((prev) => ({ ...prev, open: false }));
          }}
          onSaved={(saved, action) => {
            setNotice(
              action === "create"
                ? `已登记权重「${saved.name}」。`
                : `已更新权重「${saved.name}」元信息。`,
            );
          }}
        />
      )}

      {scanOpen && (
        <WeightsScanModal
          open={scanOpen}
          initialArchId={typeof archFilter === "number" ? archFilter : null}
          initialStandalone={archFilter === "standalone"}
          architectures={architectures}
          storageRoots={storageRoots}
          settings={settingsQuery.data}
          knownStandaloneDirs={Array.from(
            new Set(
              items
                .filter((w) => w.arch_id == null && Boolean(w.base_rel_dir))
                .map((w) => w.base_rel_dir),
            ),
          )}
          onClose={() => {
            setScanOpen(false);
          }}
          onPrefillRegister={(prefill) => {
            openCreate(prefill);
          }}
        />
      )}
    </div>
  );
}
