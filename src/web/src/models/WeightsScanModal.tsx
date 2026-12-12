// 权重一级目录扫描与未登记候选入账弹窗（严格落实 transferring 防呆提示与一键预填登记）。
import { useState, type ReactElement } from "react";
import {
  Alert,
  Button,
  Empty,
  Flex,
  Input,
  Modal,
  Pagination,
  Select,
  Space,
  Tag,
  Typography,
} from "antd";
import type { Job } from "../api/jobs";
import type {
  ModelArchitecture,
  ModelSettings,
  WeightsScanCandidate,
  WeightsScanSnapshot,
} from "../api/models";
import type { StorageRoot } from "../api/storage";
import { toFailureView } from "../api/problems";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { formatBytes } from "../datasets/formatBytes";
import { InlineJobProgressBanner, isJobSucceeded } from "../jobs/InlineJobProgressBanner";
import { formatDateTime } from "../time";
import { isJobTerminal, jobStatusLabel } from "../jobs/progress";
import {
  useLatestStandaloneWeightsScan,
  useLatestWeightsScan,
  useScanModelWeights,
  useScanStandaloneModelWeights,
  useTrackedModelJob,
} from "./queries";
import { WeightDiskStatusTag } from "./badges";
import type { WeightCreatePrefill } from "./WeightFormModal";

const STANDALONE_SCAN_TARGET = "standalone" as const;
type ScanTargetValue = number | typeof STANDALONE_SCAN_TARGET;

export interface WeightsScanModalProps {
  readonly open: boolean;
  readonly initialArchId: number | null;
  readonly initialStandalone?: boolean;
  readonly architectures: readonly ModelArchitecture[];
  readonly storageRoots?: readonly StorageRoot[];
  readonly settings?: ModelSettings;
  readonly knownStandaloneDirs?: readonly string[];
  readonly onClose: () => void;
  readonly onPrefillRegister: (prefill: WeightCreatePrefill) => void;
}

function resolveScanJobStatus(latestJob: Job | null): {
  readonly jobRunning: boolean;
  readonly jobLabel: string | null;
} {
  if (!latestJob) return { jobRunning: false, jobLabel: null };
  try {
    return { jobRunning: !isJobTerminal(latestJob), jobLabel: jobStatusLabel(latestJob) };
  } catch {
    const running =
      latestJob.state === "queued" ||
      latestJob.state === "running" ||
      latestJob.state === "cancelling";
    return { jobRunning: running, jobLabel: latestJob.state };
  }
}

function pickScannableArchId(
  scannableArchs: readonly ModelArchitecture[],
  selectedArchId: number | null,
  initialArchId: number | null,
): number | null {
  return (
    scannableArchs.find((item) => item.arch_id === selectedArchId)?.arch_id ??
    scannableArchs.find((item) => item.arch_id === initialArchId)?.arch_id ??
    scannableArchs[0]?.arch_id ??
    null
  );
}

const CANDIDATE_PAGE_SIZE = 50;

function useLiveScanJob(
  open: boolean,
  rawLatestJob: Job | null,
  onSettled: () => void,
): Job | null {
  const initialStatus = resolveScanJobStatus(rawLatestJob);
  const trackedQuery = useTrackedModelJob(
    open && initialStatus.jobRunning && rawLatestJob ? rawLatestJob.job_id : null,
    onSettled,
  );
  return (initialStatus.jobRunning ? trackedQuery.data : undefined) ?? rawLatestJob;
}

function ScanJobStatusSection({
  latestJob,
  jobRunning,
  jobLabel,
}: {
  readonly latestJob: Job | null;
  readonly jobRunning: boolean;
  readonly jobLabel: string | null;
}): ReactElement | null {
  if (!latestJob) return null;
  const showJobBanner = jobRunning || !isJobSucceeded(latestJob);
  if (!showJobBanner) {
    return (
      <Flex align="center" gap="small" wrap>
        <Typography.Text type="secondary">最近扫描作业 #{latestJob.job_id}：</Typography.Text>
        <Tag color="success">{jobLabel}</Tag>
      </Flex>
    );
  }
  return (
    <>
      <InlineJobProgressBanner job={latestJob} labelPrefix="权重目录扫描" />
      {!jobRunning && !isJobSucceeded(latestJob) && latestJob.diagnostics.length > 0 && (
        <JobDiagnosticCard job={latestJob} />
      )}
    </>
  );
}

function resolveEffectiveScanTarget(params: {
  readonly scannableArchs: readonly ModelArchitecture[];
  readonly weightRoots: readonly StorageRoot[];
  readonly selectedTarget: ScanTargetValue | null;
  readonly initialArchId: number | null;
  readonly initialStandalone: boolean;
}): ScanTargetValue | null {
  if (params.selectedTarget === STANDALONE_SCAN_TARGET) return STANDALONE_SCAN_TARGET;
  if (typeof params.selectedTarget === "number") {
    const found = params.scannableArchs.find((item) => item.arch_id === params.selectedTarget);
    if (found) return found.arch_id;
  }
  if (params.initialStandalone) return STANDALONE_SCAN_TARGET;
  const fallbackArch = pickScannableArchId(params.scannableArchs, null, params.initialArchId);
  if (fallbackArch !== null) return fallbackArch;
  return params.weightRoots.length > 0 ? STANDALONE_SCAN_TARGET : null;
}

function useStandaloneTargetDefaults(
  storageRoots: readonly StorageRoot[],
  settings: ModelSettings | undefined,
  knownStandaloneDirs: readonly string[],
) {
  const weightRoots = storageRoots.filter(
    (root) => root.usage_kind === "model_weights" || root.usage_kind === "mixed",
  );
  const defaultRoot = settings?.default_storage_root_name ?? weightRoots[0]?.name ?? null;
  const defaultRelDir = knownStandaloneDirs[0] ?? settings?.default_base_rel_dir ?? "";
  return { weightRoots, defaultRoot, defaultRelDir };
}

function useScanModalQueries(params: {
  readonly open: boolean;
  readonly isStandalone: boolean;
  readonly effectiveArchId: number | null;
  readonly effectiveRootName: string | null;
  readonly standaloneRelDir: string;
}) {
  const archLatestQuery = useLatestWeightsScan(
    params.effectiveArchId,
    params.open && !params.isStandalone,
  );
  const standaloneLatestQuery = useLatestStandaloneWeightsScan(
    {
      storage_root_name: params.effectiveRootName ?? undefined,
      base_rel_dir: params.standaloneRelDir.trim(),
    },
    params.open && params.isStandalone && Boolean(params.effectiveRootName),
  );
  const latestQuery = params.isStandalone ? standaloneLatestQuery : archLatestQuery;
  const scanArchMutation = useScanModelWeights();
  const scanStandaloneMutation = useScanStandaloneModelWeights();
  const starting = scanArchMutation.isPending || scanStandaloneMutation.isPending;
  const activeError = scanArchMutation.error ?? scanStandaloneMutation.error ?? latestQuery.error;
  return { latestQuery, scanArchMutation, scanStandaloneMutation, starting, activeError };
}

/** 发起架构或独立模型权重一级目录扫描，自动轮询结果快照，并对干净候选提供一键预填登记。 */
export function WeightsScanModal({
  open,
  initialArchId,
  initialStandalone = false,
  architectures,
  storageRoots = [],
  settings,
  knownStandaloneDirs = [],
  onClose,
  onPrefillRegister,
}: WeightsScanModalProps): ReactElement {
  const scannableArchs = architectures.filter((item) =>
    Boolean(item.storage_root_name && item.base_rel_dir),
  );
  const { weightRoots, defaultRoot, defaultRelDir } = useStandaloneTargetDefaults(
    storageRoots,
    settings,
    knownStandaloneDirs,
  );
  const [selectedTarget, setSelectedTarget] = useState<ScanTargetValue | null>(
    initialStandalone ? STANDALONE_SCAN_TARGET : initialArchId,
  );
  const [standaloneRoot, setStandaloneRoot] = useState<string | null>(defaultRoot);
  const [standaloneRelDir, setStandaloneRelDir] = useState<string>(defaultRelDir);

  const effectiveTarget = resolveEffectiveScanTarget({
    scannableArchs,
    weightRoots,
    selectedTarget,
    initialArchId,
    initialStandalone,
  });
  const isStandalone = effectiveTarget === STANDALONE_SCAN_TARGET;
  const effectiveArchId = typeof effectiveTarget === "number" ? effectiveTarget : null;
  const effectiveRootName = standaloneRoot ?? weightRoots[0]?.name ?? null;

  const { latestQuery, scanArchMutation, scanStandaloneMutation, starting, activeError } =
    useScanModalQueries({
      open,
      isStandalone,
      effectiveArchId,
      effectiveRootName,
      standaloneRelDir,
    });

  const latestJob = useLiveScanJob(open, latestQuery.data?.job ?? null, () => {
    void latestQuery.refetch();
  });
  const snapshot = latestQuery.data?.snapshot ?? null;
  const { jobRunning, jobLabel } = resolveScanJobStatus(latestJob);
  const canStartScan = isStandalone ? Boolean(effectiveRootName) : effectiveArchId !== null;

  function handleStartScan(): void {
    if (isStandalone && effectiveRootName) {
      scanStandaloneMutation.mutate({
        storage_root_name: effectiveRootName,
        base_rel_dir: standaloneRelDir.trim() || null,
        auto_register: false,
        default_weight_kind: "other",
      });
    } else if (effectiveArchId !== null) {
      scanArchMutation.mutate({
        archId: effectiveArchId,
        payload: { auto_register: false, default_weight_kind: "other" },
      });
    }
  }

  return (
    <Modal
      open={open}
      title="扫描新权重并入账（一级目录只读扫描）"
      width={780}
      footer={null}
      destroyOnHidden
      onCancel={onClose}
    >
      <div className="models-stack">
        <Alert
          type="info"
          showIcon
          title="仅扫描目标权重目录的第 1 层直接子目录"
          description="系统会自动刷新 NFS 目录缓存并统计每个一级子目录体积与文件数，绝不拆分内部 checkpoint 子目录；若发现 *.tmp/*.part/.rsync-partial 或近 60 秒写入活动，将标为「传输中」防呆拦截。"
        />

        {activeError && <DiagnosticCard failure={toFailureView(activeError)} />}

        <ScanControlsBar
          scannableArchs={scannableArchs}
          weightRoots={weightRoots}
          knownStandaloneDirs={knownStandaloneDirs}
          effectiveTarget={effectiveTarget}
          standaloneRoot={effectiveRootName}
          standaloneRelDir={standaloneRelDir}
          canStartScan={canStartScan}
          starting={starting}
          jobRunning={jobRunning}
          refreshing={latestQuery.isFetching}
          onTargetChange={setSelectedTarget}
          onStandaloneRootChange={setStandaloneRoot}
          onStandaloneRelDirChange={setStandaloneRelDir}
          onStartScan={handleStartScan}
          onRefresh={() => {
            void latestQuery.refetch();
          }}
        />

        <ScanJobStatusSection latestJob={latestJob} jobRunning={jobRunning} jobLabel={jobLabel} />

        {snapshot ? (
          <ScanSnapshotSection
            key={`${String(snapshot.arch_id ?? "standalone")}-${String(snapshot.job_id)}`}
            snapshot={snapshot}
            onRegister={(prefill) => {
              onClose();
              onPrefillRegister(prefill);
            }}
          />
        ) : (
          !latestQuery.isPending &&
          !latestJob && (
            <Empty description="当前目标目录尚未执行过权重扫描，请点击“发起一级目录扫描”。" />
          )
        )}
      </div>
    </Modal>
  );
}

function ScanControlsBar({
  scannableArchs,
  weightRoots,
  knownStandaloneDirs,
  effectiveTarget,
  standaloneRoot,
  standaloneRelDir,
  canStartScan,
  starting,
  jobRunning,
  refreshing,
  onTargetChange,
  onStandaloneRootChange,
  onStandaloneRelDirChange,
  onStartScan,
  onRefresh,
}: {
  readonly scannableArchs: readonly ModelArchitecture[];
  readonly weightRoots: readonly StorageRoot[];
  readonly knownStandaloneDirs: readonly string[];
  readonly effectiveTarget: ScanTargetValue | null;
  readonly standaloneRoot: string | null;
  readonly standaloneRelDir: string;
  readonly canStartScan: boolean;
  readonly starting: boolean;
  readonly jobRunning: boolean;
  readonly refreshing: boolean;
  readonly onTargetChange: (target: ScanTargetValue) => void;
  readonly onStandaloneRootChange: (rootName: string | null) => void;
  readonly onStandaloneRelDirChange: (relDir: string) => void;
  readonly onStartScan: () => void;
  readonly onRefresh: () => void;
}): ReactElement {
  return (
    <div className="models-soft-panel">
      <div className="models-stack">
        <div className="models-scan-controls">
          <div className="models-field">
            <label htmlFor="scan-arch-select" className="models-field-label">
              选择扫描目标
            </label>
            <Select<ScanTargetValue>
              id="scan-arch-select"
              aria-label="扫描目标模型架构"
              className="models-full-width"
              virtual={false}
              value={effectiveTarget ?? undefined}
              placeholder="选择模型架构或独立模型目录"
              options={[
                {
                  value: STANDALONE_SCAN_TARGET,
                  label: "独立模型目录（不绑定架构，如 qwen / flux / sam）",
                },
                ...scannableArchs.map((arch) => ({
                  value: arch.arch_id,
                  label: `${arch.name} (${arch.storage_root_name ?? ""}:${arch.effective_weights_rel_dir ?? ""})`,
                })),
              ]}
              onChange={onTargetChange}
            />
          </div>
          <Space wrap size="small">
            <Button
              type="primary"
              disabled={!canStartScan || starting || jobRunning}
              loading={starting || jobRunning}
              onClick={onStartScan}
            >
              {jobRunning ? "正在扫描中…" : "发起一级目录扫描"}
            </Button>
            <Button loading={refreshing} disabled={!canStartScan} onClick={onRefresh}>
              刷新扫描结果
            </Button>
          </Space>
        </div>

        {effectiveTarget === STANDALONE_SCAN_TARGET && (
          <div className="models-form-grid">
            <div className="models-field">
              <label htmlFor="scan-standalone-root" className="models-field-label">
                权重存储盘
              </label>
              <Select<string>
                id="scan-standalone-root"
                aria-label="独立模型扫描存储盘"
                className="models-full-width"
                virtual={false}
                value={standaloneRoot ?? undefined}
                placeholder="选择模型权重存储盘"
                options={weightRoots.map((root) => ({
                  value: root.name,
                  label: `${root.name} (${root.path})`,
                }))}
                onChange={(next) => {
                  onStandaloneRootChange(next);
                }}
              />
            </div>
            <div className="models-field">
              <label htmlFor="scan-standalone-subdir" className="models-field-label">
                分类子目录（如 qwen、flux、sam）
              </label>
              <Input
                id="scan-standalone-subdir"
                aria-label="独立模型扫描子目录"
                value={standaloneRelDir}
                placeholder="例如 qwen（留空则扫描存储盘顶层）"
                onChange={(event) => {
                  onStandaloneRelDirChange(event.target.value);
                }}
              />
              {knownStandaloneDirs.length > 0 && (
                <Space size={4} wrap>
                  <span className="models-sub-caption">快捷目录：</span>
                  {knownStandaloneDirs.map((dir) => (
                    <Tag
                      key={dir}
                      className="models-mono"
                      style={{ cursor: "pointer" }}
                      onClick={() => {
                        onStandaloneRelDirChange(dir);
                      }}
                    >
                      {dir}
                    </Tag>
                  ))}
                </Space>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

function ScanSnapshotSection({
  snapshot,
  onRegister,
}: {
  readonly snapshot: WeightsScanSnapshot;
  readonly onRegister: (prefill: WeightCreatePrefill) => void;
}): ReactElement {
  const [page, setPage] = useState(1);
  const candidates = snapshot.unregistered_candidates;
  const totalPages = Math.max(1, Math.ceil(candidates.length / CANDIDATE_PAGE_SIZE));
  const safePage = Math.min(page, totalPages);
  const startIdx = (safePage - 1) * CANDIDATE_PAGE_SIZE;
  const visibleCandidates =
    candidates.length > CANDIDATE_PAGE_SIZE
      ? candidates.slice(startIdx, startIdx + CANDIDATE_PAGE_SIZE)
      : candidates;

  return (
    <div className="models-stack">
      <div className="models-soft-panel">
        <div className="models-panel-head">
          <span className="models-sub-caption">
            扫描时间：{formatDateTime(snapshot.scanned_at)}
          </span>
          <Space wrap size="small">
            <Tag color={snapshot.root_online ? "success" : "error"}>
              {snapshot.root_online ? "存储盘在线" : "存储盘离线"}
            </Tag>
            <Tag color={snapshot.dir_exists ? "success" : "warning"}>
              {snapshot.dir_exists ? "权重目录存在" : "权重目录缺失"}
            </Tag>
            {snapshot.bare_file_count > 0 && (
              <Tag>顶层散落文件（已跳过）：{String(snapshot.bare_file_count)}</Tag>
            )}
          </Space>
        </div>
        <div className="models-kv-strip">
          <div className="models-kv-tile">
            <span className="models-kv-label">已更新已有权重</span>
            <span className="models-kv-value">{String(snapshot.existing_updated)}</span>
          </div>
          <div className="models-kv-tile">
            <span className="models-kv-label">标为缺失</span>
            <span className="models-kv-value">{String(snapshot.missing_marked)}</span>
          </div>
          <div className="models-kv-tile">
            <span className="models-kv-label">传输中拦截</span>
            <span className="models-kv-value">{String(snapshot.transferring_count)}</span>
          </div>
          <div className="models-kv-tile">
            <span className="models-kv-label">未登记候选</span>
            <span className="models-kv-value">{String(candidates.length)}</span>
          </div>
        </div>
      </div>

      {!snapshot.root_online && (
        <Alert
          type="warning"
          showIcon
          title="存储盘当前离线，已保留既有权重体积与文件数，未误判为缺失。"
        />
      )}

      <div className="models-soft-panel">
        <div className="models-panel-head">
          <Typography.Text strong>
            未登记一级目录候选（{String(candidates.length)} 项）
          </Typography.Text>
          <span className="models-sub-caption">仅干净目录支持一键预填登记</span>
        </div>

        {candidates.length === 0 ? (
          <Empty description="当前未发现新的未登记一级权重目录。" />
        ) : (
          <div className="models-stack">
            {visibleCandidates.map((candidate) => (
              <ScanCandidateRow
                key={candidate.storage_rel_path}
                snapshot={snapshot}
                candidate={candidate}
                onRegister={onRegister}
              />
            ))}
            {candidates.length > CANDIDATE_PAGE_SIZE && (
              <Flex justify="end">
                <Pagination
                  size="small"
                  current={safePage}
                  defaultPageSize={CANDIDATE_PAGE_SIZE}
                  pageSize={CANDIDATE_PAGE_SIZE}
                  total={candidates.length}
                  showSizeChanger={false}
                  onChange={(nextPage) => {
                    setPage(nextPage);
                  }}
                />
              </Flex>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

function ScanCandidateRow({
  snapshot,
  candidate,
  onRegister,
}: {
  readonly snapshot: WeightsScanSnapshot;
  readonly candidate: WeightsScanCandidate;
  readonly onRegister: (prefill: WeightCreatePrefill) => void;
}): ReactElement {
  const isTransferring = candidate.disk_status === "transferring";
  return (
    <div
      className={
        isTransferring
          ? "models-candidate-card models-candidate-transferring"
          : "models-candidate-card"
      }
    >
      <Flex justify="space-between" align="center" gap="small" wrap>
        <Space wrap size="small">
          <Typography.Text strong className="models-mono">
            {candidate.storage_rel_path}
          </Typography.Text>
          <WeightDiskStatusTag status={candidate.disk_status} />
          <Tag className="models-mono">{formatBytes(candidate.size_bytes)}</Tag>
          <Tag>{String(candidate.file_count)} 个文件</Tag>
        </Space>
        <Button
          size="small"
          type="primary"
          disabled={isTransferring}
          onClick={() => {
            if (snapshot.arch_id == null) {
              onRegister({
                standalone: true,
                storageRootName: snapshot.storage_root_name,
                baseRelDir: snapshot.weights_base_rel_dir,
                storageRelPath: candidate.storage_rel_path,
                name: candidate.storage_rel_path,
              });
              return;
            }
            onRegister({
              archId: snapshot.arch_id,
              storageRelPath: candidate.storage_rel_path,
              name: candidate.storage_rel_path,
            });
          }}
        >
          {isTransferring ? "传输中暂禁入账" : "一键预填登记"}
        </Button>
      </Flex>
      <div className="models-sub-caption models-mono">{candidate.full_disk_path}</div>
      {candidate.latest_mtime && (
        <div className="models-sub-caption">
          最近修改时间：{formatDateTime(candidate.latest_mtime)}
        </div>
      )}
      {isTransferring && (
        <Alert
          type="warning"
          showIcon
          title="检测到文件可能仍在传输中（防呆保护）"
          description={
            candidate.transferring_reason ??
            "目录下存在临时传输后缀或近 60 秒内有写入活动，请待 rsync 彻底完成后重新扫描再登记入账。"
          }
        />
      )}
    </div>
  );
}
