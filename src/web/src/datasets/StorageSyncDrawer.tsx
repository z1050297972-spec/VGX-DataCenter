// 存储根一键扫描与批量动态同步入口及宽审阅抽屉（Platform v2 F1）：仅管理员可见可用，绝不删磁盘文件。
import "./storageSync.css";
import { useEffect, useId, useState, type ReactElement } from "react";
import { getRouteApi, Link } from "@tanstack/react-router";
import { Alert, Button, Collapse, Drawer, Flex, Select, Space, Tag, Typography } from "antd";
import { useCurrentAccount } from "../accounts/runtime";
import type { Job } from "../api/jobs";
import { toFailureView } from "../api/problems";
import { STORAGE_USAGE_KIND_LABELS } from "../api/storage";
import {
  DATA_ORIGINS,
  type ContainerMode,
  type NewDatasetCandidate,
  type RenameMode,
  type ScanDiagnosticItem,
  type StorageSyncApplyInput,
  type StorageSyncPreviewReport,
  type SyncDataOrigin,
} from "../api/storageSync";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { isJobTerminal, jobStatusLabel } from "../jobs/progress";
import { useAddStorageScanIgnore, useStorageRoots } from "../storage/queries";
import { formatDateTime } from "../time";
import {
  useApplyStorageSync,
  useLatestStorageSyncScan,
  useStartStorageSyncScan,
  useStorageSyncApplyJob,
  useStorageSyncScan,
  useUnignoreScanPath,
} from "./storageSyncQueries";
import {
  buildStorageSyncApplyPayload,
  computeSelectionCounts,
  createInitialSyncDraft,
  findSelectedNameError,
  type SyncReviewDraft,
} from "./storageSyncState";
import {
  DiagnosticsPanel,
  ExistingUpdatesPanel,
  NewDatasetsPanel,
  PathMigrationsPanel,
  RenamesPanel,
  StorageSyncIgnoreManager,
  SuspectedRemovalsPanel,
} from "./_storageSyncPanels";

const DATA_ORIGIN_OPTIONS = DATA_ORIGINS.map((origin) => ({ value: origin, label: origin }));

/** 存储根一键扫描宽审阅抽屉属性。 */
export interface StorageSyncDrawerProps {
  /** 抽屉是否打开；关闭时不发扫描或存储根请求。 */
  readonly open: boolean;
  /** 关闭抽屉回调。 */
  readonly onClose: () => void;
}

/**
 * 管理员专属「一键扫描存储根」按钮入口；普通成员完全不渲染任何 DOM 节点。
 */
const datasetsSyncRoute = getRouteApi("/datasets");

/**
 * 管理员专属「一键扫描存储根」按钮入口；支持通过 `/datasets?sync=true`（兼容 `?sync=1`）自动展开抽屉，普通成员完全不渲染任何 DOM 节点。
 */
export function StorageSyncEntry(props?: {
  readonly autoOpenFromUrl?: boolean;
}): ReactElement | null {
  const account = useCurrentAccount();
  const search = datasetsSyncRoute.useSearch();
  const navigate = datasetsSyncRoute.useNavigate();
  const [open, setOpen] = useState(false);
  const [consumedUrlSync, setConsumedUrlSync] = useState(false);
  const isAdmin = account.data?.role === "administrator";
  const shouldAutoOpen = Boolean(props?.autoOpenFromUrl && isAdmin && search.sync);

  if (shouldAutoOpen && !consumedUrlSync) {
    setConsumedUrlSync(true);
    setOpen(true);
  } else if (!search.sync && consumedUrlSync) {
    setConsumedUrlSync(false);
  }

  useEffect(() => {
    if (!shouldAutoOpen) return;
    // 消费一次 URL 自动打开指令后立即清理参数，避免展示 ?sync=%221%22 或刷新重复弹窗。
    void navigate({ search: { ...search, sync: undefined }, replace: true });
  }, [navigate, search, shouldAutoOpen]);

  if (!isAdmin) return null;
  return (
    <>
      <Button
        aria-label="一键扫描存储根"
        onClick={() => {
          setOpen(true);
        }}
      >
        一键扫描存储根
      </Button>
      <StorageSyncDrawer
        open={open}
        onClose={() => {
          setOpen(false);
        }}
      />
    </>
  );
}

/**
 * 管理员存储根一键扫描与批量动态同步宽审阅抽屉。
 */
export function StorageSyncDrawer(props: StorageSyncDrawerProps): ReactElement {
  // 使用 React 原生唯一 id 关联抽屉标题，避免多控件同页时无障碍标题关联冲突。
  const titleId = useId();
  return (
    <Drawer
      // 宽审阅抽屉包含多列路径与对照表；限制外层溢出，各分组表格内部自行横向滚动。
      rootStyle={{ overflow: "hidden" }}
      push={false}
      open={props.open}
      onClose={props.onClose}
      aria-labelledby={titleId}
      title={<span id={titleId}>存储根一键扫描与动态同步</span>}
      size="min(1160px, 94vw)"
      destroyOnHidden
    >
      {props.open && <StorageSyncDrawerContent onClose={props.onClose} />}
    </Drawer>
  );
}

function renderProgressSummary(job: Job): string {
  const progress = job.progress;
  if (!progress) return jobStatusLabel(job);
  const count =
    progress.total != null
      ? `${String(progress.done)}/${String(progress.total)} ${progress.unit}`
      : `${String(progress.done)} ${progress.unit}`;
  return `${jobStatusLabel(job)} · ${progress.stage_name}（${count}）`;
}

function ScanControlToolbar(props: {
  readonly rootOptions: { readonly value: string; readonly label: string }[];
  readonly rootsFetching: boolean;
  readonly selectedRootNames: string[];
  readonly isScanning: boolean;
  readonly isApplying: boolean;
  readonly manageIgnoresOpen: boolean;
  readonly scanJob: Job | null;
  readonly onChangeRoots: (next: string[]) => void;
  readonly onStartScan: () => void;
  readonly onToggleManageIgnores: () => void;
}): ReactElement {
  return (
    <section className="storage-sync-toolbar" aria-label="扫描控制栏">
      <Flex gap="small" wrap align="center">
        <Select<string[]>
          mode="multiple"
          allowClear
          virtual={false}
          aria-label="筛选扫描存储根"
          className="storage-sync-root-select"
          placeholder="默认扫描全部数据集 / 混合存储根"
          loading={props.rootsFetching}
          disabled={props.isScanning}
          value={props.selectedRootNames}
          options={props.rootOptions}
          onChange={props.onChangeRoots}
        />
        <Button
          type="primary"
          loading={props.isScanning}
          disabled={props.isScanning || props.isApplying}
          onClick={props.onStartScan}
        >
          开始扫描存储根
        </Button>
        <Button aria-expanded={props.manageIgnoresOpen} onClick={props.onToggleManageIgnores}>
          管理忽略路径
        </Button>
      </Flex>
      {props.scanJob && (
        <div className="storage-sync-status-row" role="status">
          <Tag color={isJobTerminal(props.scanJob) ? "default" : "processing"}>
            {renderProgressSummary(props.scanJob)}
          </Tag>
          <Link to="/jobs/$jobId" params={{ jobId: props.scanJob.job_id }}>
            查看扫描作业 #{props.scanJob.job_id}
          </Link>
          <span>提交时间：{formatDateTime(props.scanJob.submitted_at)}</span>
        </div>
      )}
    </section>
  );
}

function ScanStatusAlerts(props: {
  readonly scanLoading: boolean;
  readonly scanError: Error | null;
  readonly scanJob: Job | null;
  readonly report: StorageSyncPreviewReport | null;
  readonly reportError: string | null | undefined;
}): ReactElement | null {
  const { scanLoading, scanError, scanJob, report, reportError } = props;
  if (scanLoading && !scanJob) {
    return (
      <Typography.Text type="secondary" role="status">
        正在读取最近一次扫描记录…
      </Typography.Text>
    );
  }
  if (!scanJob) {
    if (scanError) return null;
    return (
      <Alert
        type="info"
        showIcon
        title="尚未执行过存储根同步扫描"
        description="点击上方「开始扫描存储根」只读检测全部活跃数据集/混合存储根的增量变更；扫描阶段不改动任何导航层文件。"
      />
    );
  }
  if (!isJobTerminal(scanJob)) {
    return (
      <Alert
        type="info"
        showIcon
        title={`存储根扫描作业 #${scanJob.job_id} 正在执行`}
        description={renderProgressSummary(scanJob)}
      />
    );
  }
  if (report) return null;
  return (
    <>
      {reportError != null && reportError.length > 0 && (
        <Alert type="warning" showIcon title="扫描预览报告暂不可用" description={reportError} />
      )}
      {scanJob.diagnostics.length > 0 && <JobDiagnosticCard job={scanJob} />}
    </>
  );
}

function isJobActive(job: Job | null): boolean {
  return job !== null && !isJobTerminal(job);
}

function buildRootOptions(
  rootItems: readonly {
    readonly name: string;
    readonly usage_kind: keyof typeof STORAGE_USAGE_KIND_LABELS;
    readonly online: boolean;
  }[],
): { readonly value: string; readonly label: string }[] {
  return rootItems.map((root) => ({
    value: root.name,
    label: `${root.name}（${STORAGE_USAGE_KIND_LABELS[root.usage_kind]}·${root.online ? "在线" : "离线"}）`,
  }));
}

function collectManageableRoots(
  rootItems: readonly { readonly name: string }[],
  report: StorageSyncPreviewReport | null,
): string[] {
  const names = rootItems.map((root) => root.name);
  if (report) {
    for (const root of report.scanned_roots) names.push(root.name);
  }
  return Array.from(new Set(names));
}

function StorageSyncDrawerContent(props: { readonly onClose: () => void }): ReactElement {
  const [selectedRootNames, setSelectedRootNames] = useState<string[]>([]);
  const [activeScanJobId, setActiveScanJobId] = useState<string | null>(null);
  const [submittedScanJob, setSubmittedScanJob] = useState<Job | null>(null);
  const [activeApplyJobId, setActiveApplyJobId] = useState<string | null>(null);
  const [submittedApplyJob, setSubmittedApplyJob] = useState<Job | null>(null);
  const [manageIgnoresOpen, setManageIgnoresOpen] = useState(false);

  const rootsQuery = useStorageRoots(true);
  const latestQuery = useLatestStorageSyncScan(activeScanJobId === null);
  const activeScanQuery = useStorageSyncScan(activeScanJobId, activeScanJobId !== null);
  const startScan = useStartStorageSyncScan();
  const applySync = useApplyStorageSync();
  const applyJobQuery = useStorageSyncApplyJob(activeApplyJobId, activeApplyJobId !== null);

  const scanQuery = activeScanJobId !== null ? activeScanQuery : latestQuery;
  const scanResult = scanQuery.data;
  const scanJob = scanResult?.job ?? submittedScanJob;
  const report = scanResult?.report_available ? (scanResult.report ?? null) : null;
  const isScanning = startScan.isPending || isJobActive(scanJob);
  const applyJob = applyJobQuery.data ?? submittedApplyJob;
  const isApplying = applySync.isPending || isJobActive(applyJob);

  const rootItems = rootsQuery.data?.items ?? [];
  const rootOptions = buildRootOptions(rootItems);
  const manageableRoots = collectManageableRoots(rootItems, report);

  function handleStartScan(): void {
    applySync.reset();
    setActiveApplyJobId(null);
    setSubmittedApplyJob(null);
    const payload = selectedRootNames.length > 0 ? { root_names: selectedRootNames } : {};
    startScan.mutate(payload, {
      onSuccess: (job) => {
        setSubmittedScanJob(job);
        setActiveScanJobId(job.job_id);
      },
    });
  }

  function handleSubmitApply(payload: StorageSyncApplyInput): void {
    applySync.mutate(payload, {
      onSuccess: (job) => {
        setSubmittedApplyJob(job);
        setActiveApplyJobId(job.job_id);
      },
    });
  }

  return (
    <div className="storage-sync-body">
      <ScanControlToolbar
        rootOptions={rootOptions}
        rootsFetching={rootsQuery.isFetching}
        selectedRootNames={selectedRootNames}
        isScanning={isScanning}
        isApplying={isApplying}
        manageIgnoresOpen={manageIgnoresOpen}
        scanJob={scanJob}
        onChangeRoots={setSelectedRootNames}
        onStartScan={handleStartScan}
        onToggleManageIgnores={() => {
          setManageIgnoresOpen((current) => !current);
        }}
      />

      {manageIgnoresOpen && (
        <StorageSyncIgnoreManager
          rootNames={manageableRoots}
          onClose={() => {
            setManageIgnoresOpen(false);
          }}
        />
      )}

      {startScan.error && <DiagnosticCard failure={toFailureView(startScan.error)} />}
      {scanQuery.error && <DiagnosticCard failure={toFailureView(scanQuery.error)} />}

      <ScanStatusAlerts
        scanLoading={scanQuery.isLoading}
        scanError={scanQuery.error}
        scanJob={scanJob}
        report={report}
        reportError={scanResult?.report_error}
      />

      {report && (
        <StorageSyncReviewEditor
          key={`${String(report.scan_job_id)}:${report.created_at}`}
          scanJobId={scanJob?.job_id ?? String(report.scan_job_id)}
          report={report}
          isScanning={isScanning}
          isApplying={isApplying}
          applyJob={applyJob}
          applyError={applySync.error ?? applyJobQuery.error}
          onSubmitApply={handleSubmitApply}
          onClose={props.onClose}
        />
      )}
    </div>
  );
}

interface ReviewEditorProps {
  readonly scanJobId: string;
  readonly report: StorageSyncPreviewReport;
  readonly isScanning: boolean;
  readonly isApplying: boolean;
  readonly applyJob: Job | null;
  readonly applyError: Error | null;
  readonly onSubmitApply: (payload: StorageSyncApplyInput) => void;
  readonly onClose: () => void;
}

function defaultOpenPanelKeys(report: StorageSyncPreviewReport): string[] {
  const keys: string[] = [];
  if (report.new_datasets.length > 0) keys.push("new_datasets");
  if (report.renames_or_replacements.length > 0) keys.push("renames");
  if (report.existing_updates.length > 0) keys.push("existing_updates");
  if (report.path_migrations.length > 0) keys.push("path_migrations");
  if (report.suspected_removals.length > 0) keys.push("suspected_removals");
  return keys;
}

function StorageSyncReviewEditor(props: ReviewEditorProps): ReactElement {
  const { report } = props;
  const [draft, setDraft] = useState<SyncReviewDraft>(() => createInitialSyncDraft(report));
  const [ignoringItemId, setIgnoringItemId] = useState<string | null>(null);
  const [unignoringKey, setUnignoringKey] = useState<string | null>(null);
  const [inlineNotice, setInlineNotice] = useState<string | null>(null);

  const addIgnore = useAddStorageScanIgnore();
  const unignorePath = useUnignoreScanPath();

  const counts = computeSelectionCounts(report, draft);
  const nameError = findSelectedNameError(report, draft);
  const overrideCount = Object.keys(draft.itemOrigins).length;
  const disabled = props.isScanning || props.isApplying;
  const hasAnyActionable =
    counts.newDatasetsTotal +
      counts.renamesTotal +
      counts.existingUpdatesTotal +
      counts.pathMigrationsTotal +
      counts.suspectedRemovalsTotal >
    0;

  function toggleItem(itemId: string, checked: boolean): void {
    setDraft((prev) => {
      const nextSelected = new Set(prev.selectedIds);
      if (checked) nextSelected.add(itemId);
      else nextSelected.delete(itemId);
      return { ...prev, selectedIds: nextSelected };
    });
  }

  function toggleGroup(itemIds: readonly string[], checked: boolean): void {
    setDraft((prev) => {
      const nextSelected = new Set(prev.selectedIds);
      for (const id of itemIds) {
        if (checked && !prev.ignoredNewIds.has(id)) nextSelected.add(id);
        else nextSelected.delete(id);
      }
      return { ...prev, selectedIds: nextSelected };
    });
  }

  function handleIgnoreNewItem(item: NewDatasetCandidate): void {
    setIgnoringItemId(item.item_id);
    setInlineNotice(null);
    addIgnore.mutate(
      { name: item.storage_root_name, payload: { rel_path: item.rel_path } },
      {
        onSuccess: () => {
          setDraft((prev) => {
            const nextSelected = new Set(prev.selectedIds);
            nextSelected.delete(item.item_id);
            const nextIgnored = new Set(prev.ignoredNewIds);
            nextIgnored.add(item.item_id);
            return { ...prev, selectedIds: nextSelected, ignoredNewIds: nextIgnored };
          });
          setInlineNotice(
            `已将 ${item.storage_root_name}/${item.rel_path} 加入忽略路径并取消勾选。`,
          );
        },
        onSettled: () => {
          setIgnoringItemId(null);
        },
      },
    );
  }

  function handleUnignoreDiagnostic(rowKey: string, item: ScanDiagnosticItem): void {
    if (!item.rel_path) return;
    setUnignoringKey(rowKey);
    setInlineNotice(null);
    unignorePath.mutate(
      { storageRootName: item.storage_root_name, relPath: item.rel_path },
      {
        onSuccess: (result) => {
          setDraft((prev) => {
            const nextKeys = new Set(prev.unignoredDiagKeys);
            nextKeys.add(rowKey);
            return { ...prev, unignoredDiagKeys: nextKeys };
          });
          setInlineNotice(
            result.removedRelPath
              ? `已取消忽略规则 ${item.storage_root_name}/${result.removedRelPath}，重新扫描后将纳入检查。`
              : "对应忽略规则已不存在，重新扫描即可生效。",
          );
        },
        onSettled: () => {
          setUnignoringKey(null);
        },
      },
    );
  }

  function renderSelectAllButton(itemIds: readonly string[], checkedCount: number): ReactElement {
    const allChecked = itemIds.length > 0 && checkedCount === itemIds.length;
    return (
      <Button
        size="small"
        type="link"
        disabled={disabled || itemIds.length === 0}
        onClick={(event) => {
          event.stopPropagation();
          toggleGroup(itemIds, !allChecked);
        }}
      >
        {allChecked ? "取消全选" : "全选本组"}
      </Button>
    );
  }

  const inlineActionError = addIgnore.error ?? unignorePath.error;

  return (
    <>
      {report.offline_roots.length > 0 && (
        <Alert
          type="warning"
          showIcon
          title={`存在 ${String(report.offline_roots.length)} 个离线存储根（${report.offline_roots.join("、")}），本次扫描已自动跳过`}
          description="离线存储根下的既有数据集不会被判为缺失，绝不会产生误删或误移入「已移除」。待存储根恢复在线后重新扫描即可。"
        />
      )}

      <section className="storage-sync-summary-bar" aria-label="影响摘要">
        <Flex justify="space-between" align="center" wrap gap="small">
          <Typography.Text strong>本次勾选影响摘要</Typography.Text>
          <span className="storage-sync-meta-text">
            扫描生成时间：{formatDateTime(report.created_at)} · 在线根{" "}
            {report.summary.online_root_count}/
            {Math.max(
              report.summary.online_root_count,
              report.summary.scanned_root_count - report.summary.skipped_root_count,
            )}
            {report.summary.skipped_root_count > 0
              ? `（跳过权重根 ${String(report.summary.skipped_root_count)}）`
              : ""}
          </span>
        </Flex>
        <div className="storage-sync-summary-metrics">
          <span className="storage-sync-metric-chip">
            待新增 {counts.newDatasets}/{counts.newDatasetsTotal}
          </span>
          <span className="storage-sync-metric-chip">
            改名替换 {counts.renames}/{counts.renamesTotal}
          </span>
          <span className="storage-sync-metric-chip">
            既有变更 {counts.existingUpdates}/{counts.existingUpdatesTotal}
          </span>
          <span className="storage-sync-metric-chip">
            路径迁移 {counts.pathMigrations}/{counts.pathMigrationsTotal}
          </span>
          <span
            className={
              counts.suspectedRemovals > 0
                ? "storage-sync-metric-chip storage-sync-metric-warn"
                : "storage-sync-metric-chip"
            }
          >
            安全移入已移除 {counts.suspectedRemovals}/{counts.suspectedRemovalsTotal}
          </span>
          <span className="storage-sync-metric-chip">诊断跳过 {report.diagnostics.length}</span>
        </div>
      </section>

      {report.new_datasets.length > 0 && (
        <section className="storage-sync-batch-bar" aria-label="批量来源设置">
          <Space wrap size="small">
            <Typography.Text strong>批量设置新增数据来源：</Typography.Text>
            <Select<SyncDataOrigin>
              virtual={false}
              aria-label="批量数据来源"
              className="storage-sync-origin-select"
              value={draft.batchDataOrigin}
              disabled={disabled}
              options={DATA_ORIGIN_OPTIONS}
              onChange={(next) => {
                setDraft((prev) => ({ ...prev, batchDataOrigin: next }));
              }}
            />
            <Typography.Text type="secondary">
              默认作用于所有未单独覆盖的新增数据集，可在下方逐条覆盖。
            </Typography.Text>
          </Space>
          {overrideCount > 0 && (
            <Button
              size="small"
              disabled={disabled}
              onClick={() => {
                setDraft((prev) => ({ ...prev, itemOrigins: {} }));
              }}
            >
              清空 {overrideCount} 条单条覆盖
            </Button>
          )}
        </section>
      )}

      {inlineNotice && (
        <Alert
          type="success"
          showIcon
          closable={{
            onClose: () => {
              setInlineNotice(null);
            },
          }}
          title={inlineNotice}
        />
      )}
      {inlineActionError && <DiagnosticCard failure={toFailureView(inlineActionError)} />}

      {!hasAnyActionable && (
        <Alert
          type="success"
          showIcon
          title="存储根与导航层完全一致"
          description="本次扫描未发现待新增、改名、变更、迁移或疑似移除项。"
        />
      )}

      <Collapse
        defaultActiveKey={defaultOpenPanelKeys(report)}
        items={[
          {
            key: "new_datasets",
            label: (
              <div className="storage-sync-panel-header">
                <span>
                  1. 待新增数据集（已选 {counts.newDatasets} / 共 {counts.newDatasetsTotal}）
                </span>
                {renderSelectAllButton(
                  report.new_datasets
                    .filter((item) => !draft.ignoredNewIds.has(item.item_id))
                    .map((item) => item.item_id),
                  counts.newDatasets,
                )}
              </div>
            ),
            children: (
              <NewDatasetsPanel
                items={report.new_datasets}
                draft={draft}
                disabled={disabled}
                ignoringItemId={ignoringItemId}
                onToggle={toggleItem}
                onChangeName={(itemId, name) => {
                  setDraft((prev) => ({
                    ...prev,
                    itemNames: { ...prev.itemNames, [itemId]: name },
                  }));
                }}
                onChangeOrigin={(itemId, origin) => {
                  setDraft((prev) => ({
                    ...prev,
                    itemOrigins: { ...prev.itemOrigins, [itemId]: origin },
                  }));
                }}
                onChangeContainerMode={(itemId: string, mode: ContainerMode) => {
                  setDraft((prev) => ({
                    ...prev,
                    containerModes: { ...prev.containerModes, [itemId]: mode },
                  }));
                }}
                onIgnoreItem={handleIgnoreNewItem}
              />
            ),
          },
          {
            key: "renames",
            label: (
              <div className="storage-sync-panel-header">
                <span>
                  2. 同根改名 / 替换（已选 {counts.renames} / 共 {counts.renamesTotal}）
                </span>
                {renderSelectAllButton(
                  report.renames_or_replacements.map((item) => item.item_id),
                  counts.renames,
                )}
              </div>
            ),
            children: (
              <RenamesPanel
                items={report.renames_or_replacements}
                draft={draft}
                disabled={disabled}
                onToggle={toggleItem}
                onChangeMode={(itemId: string, mode: RenameMode) => {
                  setDraft((prev) => ({
                    ...prev,
                    renameModes: { ...prev.renameModes, [itemId]: mode },
                  }));
                }}
              />
            ),
          },
          {
            key: "existing_updates",
            label: (
              <div className="storage-sync-panel-header">
                <span>
                  3. 既有数据集变更（已选 {counts.existingUpdates} / 共{" "}
                  {counts.existingUpdatesTotal}）
                </span>
                {renderSelectAllButton(
                  report.existing_updates.map((item) => item.item_id),
                  counts.existingUpdates,
                )}
              </div>
            ),
            children: (
              <ExistingUpdatesPanel
                items={report.existing_updates}
                draft={draft}
                disabled={disabled}
                onToggle={toggleItem}
              />
            ),
          },
          {
            key: "path_migrations",
            label: (
              <div className="storage-sync-panel-header">
                <span>
                  4. 路径迁移折叠（已选 {counts.pathMigrations} / 共 {counts.pathMigrationsTotal}）
                </span>
                {renderSelectAllButton(
                  report.path_migrations.map((item) => item.item_id),
                  counts.pathMigrations,
                )}
              </div>
            ),
            children: (
              <PathMigrationsPanel
                items={report.path_migrations}
                draft={draft}
                disabled={disabled}
                onToggle={toggleItem}
              />
            ),
          },
          {
            key: "suspected_removals",
            label: (
              <div className="storage-sync-panel-header">
                <span>
                  5. 疑似整库移除（已选 {counts.suspectedRemovals} / 共{" "}
                  {counts.suspectedRemovalsTotal}，默认不勾选）
                </span>
              </div>
            ),
            children: (
              <SuspectedRemovalsPanel
                items={report.suspected_removals}
                draft={draft}
                disabled={disabled}
                onToggle={toggleItem}
              />
            ),
          },
          {
            key: "diagnostics",
            label: (
              <div className="storage-sync-panel-header">
                <span>6. 诊断与跳过项（只读 · 共 {report.diagnostics.length} 条）</span>
              </div>
            ),
            children: (
              <DiagnosticsPanel
                items={report.diagnostics}
                unignoredKeys={draft.unignoredDiagKeys}
                unignoringKey={unignoringKey}
                disabled={disabled}
                onUnignore={handleUnignoreDiagnostic}
              />
            ),
          },
        ]}
      />

      <footer className="storage-sync-footer" aria-label="同步应用操作栏">
        {nameError && <Alert type="warning" showIcon title={nameError} />}
        {props.applyError && <DiagnosticCard failure={toFailureView(props.applyError)} />}
        {props.applyJob && <ApplyJobBanner job={props.applyJob} />}
        <div className="storage-sync-footer-bar">
          <Typography.Text>
            已勾选共 <strong>{counts.totalSelected}</strong> 项（新增 {counts.newDatasets} · 改名{" "}
            {counts.renames} · 变更 {counts.existingUpdates} · 迁移 {counts.pathMigrations} ·
            安全移入已移除 {counts.suspectedRemovals}）
          </Typography.Text>
          <Space wrap>
            <Button onClick={props.onClose}>关闭</Button>
            <Button
              type="primary"
              loading={props.isApplying}
              disabled={disabled || counts.totalSelected === 0 || nameError !== null}
              onClick={() => {
                props.onSubmitApply(buildStorageSyncApplyPayload(props.scanJobId, report, draft));
              }}
            >
              应用所选变更
            </Button>
          </Space>
        </div>
      </footer>
    </>
  );
}

function ApplyJobBanner({ job }: { readonly job: Job }): ReactElement {
  const terminal = isJobTerminal(job);
  const outcome = job.summary?.outcome;
  const link = (
    <Link to="/jobs/$jobId" params={{ jobId: job.job_id }}>
      查看应用作业 #{job.job_id}
    </Link>
  );
  if (!terminal) {
    return (
      <Alert
        type="info"
        showIcon
        title={`存储同步应用作业 #${job.job_id} 执行中`}
        description={
          <Space wrap size="small">
            <span>{renderProgressSummary(job)}</span>
            {link}
          </Space>
        }
      />
    );
  }
  const alertType =
    outcome === "succeeded"
      ? "success"
      : outcome === "succeeded_with_warnings" || outcome === "partially_succeeded"
        ? "warning"
        : "error";
  const title =
    outcome === "succeeded"
      ? `存储同步应用完成（#${job.job_id}），数据集浏览与一致性面板已自动刷新`
      : `存储同步应用结束（#${job.job_id}：${jobStatusLabel(job)}）`;
  return (
    <Flex vertical gap="small">
      <Alert type={alertType} showIcon title={title} description={link} />
      {job.diagnostics.length > 0 && <JobDiagnosticCard job={job} />}
    </Flex>
  );
}
