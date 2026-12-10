// 权重一级目录扫描与未登记候选入账弹窗（严格落实 transferring 防呆提示与一键预填登记）。
import { useState, type ReactElement } from "react";
import {
  Alert,
  Button,
  Empty,
  Flex,
  Modal,
  Pagination,
  Select,
  Space,
  Tag,
  Typography,
} from "antd";
import type { Job } from "../api/jobs";
import type { ModelArchitecture, WeightsScanCandidate, WeightsScanSnapshot } from "../api/models";
import { toFailureView } from "../api/problems";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { formatBytes } from "../datasets/formatBytes";
import { InlineJobProgressBanner, isJobSucceeded } from "../jobs/InlineJobProgressBanner";
import { formatDateTime } from "../time";
import { isJobTerminal, jobStatusLabel } from "../jobs/progress";
import { useLatestWeightsScan, useScanModelWeights, useTrackedModelJob } from "./queries";
import { WeightDiskStatusTag } from "./badges";
import type { WeightCreatePrefill } from "./WeightFormModal";

export interface WeightsScanModalProps {
  readonly open: boolean;
  readonly initialArchId: number | null;
  readonly architectures: readonly ModelArchitecture[];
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

/** 发起架构权重一级目录扫描，自动轮询结果快照，并对干净候选提供一键预填登记。 */
export function WeightsScanModal({
  open,
  initialArchId,
  architectures,
  onClose,
  onPrefillRegister,
}: WeightsScanModalProps): ReactElement {
  const scannableArchs = architectures.filter((item) =>
    Boolean(item.storage_root_name && item.base_rel_dir),
  );
  const [selectedArchId, setSelectedArchId] = useState<number | null>(initialArchId);
  const effectiveArchId = pickScannableArchId(scannableArchs, selectedArchId, initialArchId);

  const latestQuery = useLatestWeightsScan(effectiveArchId, open);
  const scanMutation = useScanModelWeights();

  const latestJob = useLiveScanJob(open, latestQuery.data?.job ?? null, () => {
    void latestQuery.refetch();
  });
  const snapshot = latestQuery.data?.snapshot ?? null;
  const { jobRunning, jobLabel } = resolveScanJobStatus(latestJob);
  const activeError = scanMutation.error ?? latestQuery.error;

  function handleStartScan(): void {
    if (effectiveArchId === null) return;
    scanMutation.mutate({
      archId: effectiveArchId,
      payload: { auto_register: false, default_weight_kind: "other" },
    });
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
          title="仅扫描架构权重目录的第 1 层直接子目录"
          description="系统会自动刷新 NFS 目录缓存并统计每个一级子目录体积与文件数，绝不拆分内部 checkpoint 子目录；若发现 *.tmp/*.part/.rsync-partial 或近 60 秒写入活动，将标为「传输中」防呆拦截。"
        />

        {activeError && <DiagnosticCard failure={toFailureView(activeError)} />}

        <ScanControlsBar
          scannableArchs={scannableArchs}
          effectiveArchId={effectiveArchId}
          starting={scanMutation.isPending}
          jobRunning={jobRunning}
          refreshing={latestQuery.isFetching}
          onArchChange={setSelectedArchId}
          onStartScan={handleStartScan}
          onRefresh={() => {
            void latestQuery.refetch();
          }}
        />

        <ScanJobStatusSection latestJob={latestJob} jobRunning={jobRunning} jobLabel={jobLabel} />

        {snapshot ? (
          <ScanSnapshotSection
            key={`${String(snapshot.arch_id)}-${String(snapshot.job_id)}`}
            snapshot={snapshot}
            onRegister={(prefill) => {
              onClose();
              onPrefillRegister(prefill);
            }}
          />
        ) : (
          !latestQuery.isPending &&
          !latestJob && <Empty description="该架构尚未执行过权重扫描，请点击“发起一级目录扫描”。" />
        )}
      </div>
    </Modal>
  );
}

function ScanControlsBar({
  scannableArchs,
  effectiveArchId,
  starting,
  jobRunning,
  refreshing,
  onArchChange,
  onStartScan,
  onRefresh,
}: {
  readonly scannableArchs: readonly ModelArchitecture[];
  readonly effectiveArchId: number | null;
  readonly starting: boolean;
  readonly jobRunning: boolean;
  readonly refreshing: boolean;
  readonly onArchChange: (id: number) => void;
  readonly onStartScan: () => void;
  readonly onRefresh: () => void;
}): ReactElement {
  return (
    <div className="models-soft-panel">
      <div className="models-scan-controls">
        <div className="models-field">
          <label htmlFor="scan-arch-select" className="models-field-label">
            选择目标模型架构
          </label>
          <Select<number>
            id="scan-arch-select"
            aria-label="扫描目标模型架构"
            className="models-full-width"
            value={effectiveArchId ?? undefined}
            placeholder="选择已绑定权重存储根的架构"
            options={scannableArchs.map((arch) => ({
              value: arch.arch_id,
              label: `${arch.name} (${arch.storage_root_name ?? ""}:${arch.effective_weights_rel_dir ?? ""})`,
            }))}
            onChange={onArchChange}
          />
        </div>
        <Space wrap size="small">
          <Button
            type="primary"
            disabled={effectiveArchId === null || starting || jobRunning}
            loading={starting || jobRunning}
            onClick={onStartScan}
          >
            {jobRunning ? "正在扫描中…" : "发起一级目录扫描"}
          </Button>
          <Button loading={refreshing} disabled={effectiveArchId === null} onClick={onRefresh}>
            刷新扫描结果
          </Button>
        </Space>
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
              {snapshot.root_online ? "存储根在线" : "存储根离线"}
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
          title="存储根当前离线，已保留既有权重体积与文件数，未误判为缺失。"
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
                archId={snapshot.arch_id}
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
  archId,
  candidate,
  onRegister,
}: {
  readonly archId: number;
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
            onRegister({
              archId,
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
