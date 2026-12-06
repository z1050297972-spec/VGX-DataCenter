// M1.5-10 详情就地编辑会话与底部操作；不提供独立编辑器或文档选择。
import { useEffect, useRef, type ReactElement, type ReactNode } from "react";
import { Alert, Button, Flex, Typography } from "antd";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { FieldReview } from "./FieldReview";
import { useFieldEditing, type FieldEditingState } from "./fieldEditingState";
import { useDatasetFilterOptions } from "./queries";
import { useJob } from "../jobs/queries";
import { AutoApplyStatus, useAutoApplyTracker } from "../navwrites/Preview";
import { navigationJobSucceeded } from "./fieldEditingPolicy";
import "./fieldEditing.css";

interface SessionProps {
  /** 永久数据集编号；父组件按账号和入口隔离挂载。 */ datasetId: string;
  /** 将同一会话投影到详情各处。 */ children: (state: FieldEditingState) => ReactNode;
  /** 作业成功后退出编辑并刷新详情。 */ onFinish: () => void;
}
/**
 * 为整页提供数据集信息草稿，写入成功后结束会话。
 */
export function InlineEditSession(props: SessionProps): ReactElement {
  const state = useFieldEditing(props.datasetId);
  const confirmJobId = state.confirm.data?.job_id;
  const autoPreviewId = !confirmJobId && state.autoApplied ? state.preview.data?.job_id : undefined;
  const autoTracker = useAutoApplyTracker({
    previewJobId: autoPreviewId,
    cardTitle: "修改字段",
    onSuccess: props.onFinish,
  });
  return (
    <>
      {props.children(state)}
      {confirmJobId && <WriteCompletion jobId={confirmJobId} onFinish={props.onFinish} />}
      {autoPreviewId && <AutoApplyStatus tracker={autoTracker} />}
    </>
  );
}
function WriteCompletion({
  jobId,
  onFinish,
}: {
  jobId: string;
  onFinish: () => void;
}): ReactElement {
  const job = useJob(jobId);
  const succeeded = navigationJobSucceeded(job.data);
  useEffect(() => {
    if (succeeded) onFinish();
  }, [succeeded, onFinish]);
  return (
    <>
      {job.error && <DiagnosticCard failure={toFailureView(job.error)} />}
      {job.data && <JobDiagnosticCard job={job.data} />}
    </>
  );
}
/**
 * 汇总整页改动并提供一次预览、确认与取消。
 * @param props - 会话与取消回调。
 * @param props.state - 数据集信息的草稿和提交门禁。
 * @param props.onCancel - 退出编辑，丢弃草稿并刷新详情。
 * @returns 操作按钮、诊断与已保存的预览差异。
 * @throws 无。
 * @sideEffects 预览与确认沿用现有接口，取消不写导航。
 * @timeSemantics 确认后等待写入终态，期间不允许修改或重复提交。
 */
export function InlineEditActions({
  state,
  onCancel,
}: {
  state: FieldEditingState;
  onCancel: () => void;
}): ReactElement {
  const vocabulary = useDatasetFilterOptions();
  const count = Object.keys(state.changes).length;
  const disabled = !state.allowed || state.busy || state.stale || count === 0;
  const cancelDisabled = state.preview.isPending || state.confirm.isPending;
  const errors = [
    state.information.error,
    state.preview.error,
    state.confirm.error,
    state.block.error,
    vocabulary.error,
  ].filter(Boolean);
  const hasFeedback =
    !state.allowed || errors.length > 0 || state.stale || Boolean(state.preview.data);
  const feedbackRef = useRef<HTMLDivElement | null>(null);
  const manualPreviewJobId = !state.autoApplied ? state.preview.data?.job_id : undefined;

  // 点击“预览改动”生成差异卡片后自动滚动至反馈区，避免长详情页下用户误以为点击无响应。
  useEffect(() => {
    if (!manualPreviewJobId) return;
    const node = feedbackRef.current;
    if (node && typeof node.scrollIntoView === "function") {
      node.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }, [manualPreviewJobId]);

  useEffect(() => {
    function handleKeyDown(event: KeyboardEvent): void {
      if (event.key !== "Escape" || event.defaultPrevented || cancelDisabled) return;
      // 下拉选项或弹层展开时优先由弹层消费 Escape，避免误退出整页编辑态。
      if (event.target instanceof Element && event.target.closest('[aria-expanded="true"]')) return;
      if (
        document.querySelector(
          ".ant-select-dropdown:not(.ant-select-dropdown-hidden), .ant-modal-wrap:not([style*='display: none'])",
        )
      ) {
        return;
      }
      onCancel();
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [cancelDisabled, onCancel]);

  return (
    <>
      {hasFeedback && (
        <div ref={feedbackRef} className="browser-detail-section field-edit-feedback">
          <RecoveryStatus state={state} />
          {errors.map((error, i) => (
            <DiagnosticCard key={i} failure={toFailureView(error)} />
          ))}
          {state.stale && <Alert type="error" title="文件已变化，请取消编辑后重新加载" />}
          <EditPreviewSection state={state} />
        </div>
      )}
      <div className="field-edit-sticky-bar" role="region" aria-label="编辑操作栏">
        <Flex justify="space-between" align="center" gap="middle" wrap>
          <Typography.Text type="secondary">
            已修改 {count} 项；场景和任务可多选（按 Esc 取消）
          </Typography.Text>
          <Flex gap="small" wrap>
            <Button
              type="primary"
              loading={state.preview.isPending}
              disabled={disabled}
              onClick={state.submitDirect}
            >
              保存并立即生效
            </Button>
            <Button
              loading={state.preview.isPending}
              disabled={disabled}
              onClick={state.submitPreview}
            >
              预览改动
            </Button>
            <Button aria-label="取消" disabled={cancelDisabled} onClick={onCancel}>
              取消
            </Button>
          </Flex>
        </Flex>
      </div>
    </>
  );
}

function EditPreviewSection({ state }: { state: FieldEditingState }): ReactElement | null {
  if (!state.preview.data) return null;
  if (state.autoApplied) {
    return <Alert type="info" title="已提交修改，预览通过后将自动写入生效" />;
  }
  const canConfirm =
    state.allowed && !state.confirm.isError && !state.confirm.isSuccess && !state.stale;
  return (
    <FieldReview
      key={state.preview.data.job_id}
      jobId={state.preview.data.job_id}
      allowed={canConfirm}
      pending={state.confirm.isPending}
      onConfirm={state.submitWrite}
    />
  );
}

function RecoveryStatus({ state }: { state: FieldEditingState }): ReactElement {
  if (state.allowed) return <></>;
  const message = state.block.isError
    ? "无法核对导航层恢复状态，暂不能提交"
    : state.block.data?.blocked
      ? "导航层恢复失败，写操作被挡住"
      : "正在核对导航层恢复状态";
  return <Alert type="warning" title={message} />;
}
