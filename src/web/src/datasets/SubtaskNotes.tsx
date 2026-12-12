// 子任务记事本独立局部编辑：只修改数据集记录顶层 subtask_notes，不将整页切入全局编辑态。
import { useEffect, useRef, useState, type ReactElement } from "react";
import { Alert, Button, Flex, Input, Typography } from "antd";
import { useAccountClient } from "../accounts/runtime";
import type { DatasetDetail } from "../api/datasets";
import { previewFieldEdits, type FieldEdits } from "../api/fieldEditing";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { useJobAction } from "../jobs/_actions";
import { AutoApplyStatus, useAutoApplyTracker } from "../navwrites/Preview";
import "./browser.css";

interface Props {
  /** 数据集永久编号；存在时允许独立编辑子任务。 */
  datasetId: string | null;
  /** 本次详情读取的规范信息文件，不用其他记录替代。 */
  document: DatasetDetail["canonical_information"];
  /** 整页是否正在全局编辑会话中，避免同一文件并发编辑冲突。 */
  globalEditing?: boolean;
  /** 单字段自动写入完成后的详情刷新回调。 */
  onSaved: () => void;
}

/**
 * 展示数据集记录中的子任务纯文本，并支持在卡片内独立编辑保存（auto_apply: true）。
 */
export function SubtaskNotes(props: Props): ReactElement {
  const notes = readNotes(props.document);
  const section = useRef<HTMLElement>(null);
  const client = useAccountClient();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [autoJobId, setAutoJobId] = useState<string | undefined>(undefined);
  const submit = useJobAction<FieldEdits>(
    (payload, signal) => previewFieldEdits({ client, payload, signal }),
    false,
  );
  const autoTracker = useAutoApplyTracker({
    previewJobId: autoJobId,
    cardTitle: "修改子任务",
    onSuccess: () => {
      setAutoJobId(undefined);
      setEditing(false);
      props.onSaved();
    },
  });
  const busy = submit.isPending || autoTracker.running;

  useEffect(() => {
    if (editing) section.current?.querySelector("textarea")?.focus();
  }, [editing]);

  function saveSubtasks(): void {
    if (!props.datasetId || busy || draft === (notes ?? "")) return;
    const sha = props.document?.sha256;
    setAutoJobId(undefined);
    submit.reset();
    submit.mutate(
      {
        dataset_id: props.datasetId,
        auto_apply: true,
        changes: [
          {
            document: "数据集信息.json",
            ...(sha && /^[0-9a-f]{64}$/.test(sha) ? { expected_sha256: sha } : {}),
            path: ["subtask_notes"],
            value: draft,
          },
        ],
      },
      {
        onSuccess: (job) => {
          setAutoJobId(job.job_id);
        },
      },
    );
  }

  return (
    <section aria-label="子任务" id="dataset-subtask-notes" ref={section}>
      <Flex justify="space-between" align="center" gap="small" wrap>
        <Typography.Title level={4}>子任务</Typography.Title>
        {props.datasetId && notes !== null && !editing && (
          <Button
            size="small"
            disabled={Boolean(props.globalEditing)}
            onClick={() => {
              setDraft(notes);
              setAutoJobId(undefined);
              submit.reset();
              setEditing(true);
            }}
          >
            编辑子任务
          </Button>
        )}
      </Flex>
      {editing ? (
        <Flex vertical gap="small">
          {submit.error && <DiagnosticCard failure={toFailureView(submit.error)} />}
          <Input.TextArea
            aria-label="子任务"
            value={draft}
            disabled={busy}
            autoSize={{ minRows: 6 }}
            placeholder="每行一个子任务，例如：抓取杯子"
            onChange={(event) => {
              setDraft(event.target.value);
            }}
          />
          <Flex gap="small" wrap>
            <Button
              type="primary"
              loading={submit.isPending}
              disabled={busy || draft === (notes ?? "")}
              onClick={saveSubtasks}
            >
              保存子任务
            </Button>
            <Button
              disabled={busy}
              onClick={() => {
                setAutoJobId(undefined);
                submit.reset();
                setEditing(false);
              }}
            >
              取消
            </Button>
          </Flex>
          <AutoApplyStatus tracker={autoTracker} />
        </Flex>
      ) : notes === null ? (
        <Alert type="warning" title="数据集记录不可用，无法展示子任务" />
      ) : (
        <Typography.Paragraph className="subtask-notes-content">
          {notes || "未填写"}
        </Typography.Paragraph>
      )}
    </section>
  );
}

// 缺字段是旧文件的合法空值；不可读的数据集记录不能伪装成未填写。
function readNotes(document: Props["document"]): string | null {
  if (!document?.usable || document.content === null) return null;
  try {
    const value: unknown = JSON.parse(document.content);
    if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
    const notes: unknown = "subtask_notes" in value ? value.subtask_notes : "";
    return typeof notes === "string" ? notes : null;
  } catch {
    return null;
  }
}
