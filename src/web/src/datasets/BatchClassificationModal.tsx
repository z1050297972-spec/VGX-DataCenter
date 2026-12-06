// 数据集列表多选批量分类标注弹窗：复用受控 editable-fields + auto_apply 导航写入流水线，不绕过写锁与前像校验。
import { useState, type ReactElement } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Flex, Modal, Progress, Radio, Select, Typography } from "antd";
import { useAccountClient } from "../accounts/runtime";
import type { DatasetFilters } from "../api/datasets";
import { getEditableFields, previewFieldEdits, type FieldEdits } from "../api/fieldEditing";
import { getJob } from "../api/jobs";
import { isJobTerminal } from "../jobs/progress";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";

const BATCH_DATA_ORIGINS = [
  "真机采集",
  "UMI 采集",
  "ego 采集",
  "仿真生成",
  "开源下载",
  "未知",
] as const;

type MergeStrategy = "append" | "replace";

export interface BatchDatasetTarget {
  readonly datasetId: string;
  readonly name: string;
}

export interface BatchClassificationModalProps {
  readonly open: boolean;
  readonly targets: readonly BatchDatasetTarget[];
  readonly vocabulary: DatasetFilters | undefined;
  readonly onClose: () => void;
  readonly onCompleted: () => void;
}

function buildTagOptions(
  terms: DatasetFilters["scene_vocabulary"] | undefined,
  candidates: DatasetFilters["scenes"] | undefined,
): { value: string; label: string }[] {
  const map = new Map<string, { value: string; label: string }>();
  for (const term of terms ?? []) {
    map.set(term.code, { value: term.code, label: `${term.name}（${term.code}）` });
  }
  for (const item of candidates ?? []) {
    if (item.value !== "unlabeled" && !map.has(item.value)) {
      map.set(item.value, { value: item.value, label: item.label });
    }
  }
  return [...map.values()];
}

function extractStringList(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter((item): item is string => typeof item === "string" && item.trim().length > 0);
}

function mergeTags(existing: string[], incoming: string[], strategy: MergeStrategy): string[] {
  const cleanIncoming = incoming.map((v) => v.trim()).filter(Boolean);
  if (strategy === "replace") return [...new Set(cleanIncoming)];
  return [...new Set([...existing, ...cleanIncoming])];
}

/** 批量为多个已入库数据集设置场景标签、任务标签或数据来源。 */
export function BatchClassificationModal({
  open,
  targets,
  vocabulary,
  onClose,
  onCompleted,
}: BatchClassificationModalProps): ReactElement {
  const client = useAccountClient();
  const queryClient = useQueryClient();

  const [strategy, setStrategy] = useState<MergeStrategy>("append");
  const [scenes, setScenes] = useState<string[]>([]);
  const [tasks, setTasks] = useState<string[]>([]);
  const [sceneDropdownOpen, setSceneDropdownOpen] = useState(false);
  const [taskDropdownOpen, setTaskDropdownOpen] = useState(false);
  const [dataOrigin, setDataOrigin] = useState<string | undefined>(undefined);
  const [running, setRunning] = useState(false);
  const [doneCount, setDoneCount] = useState(0);
  const [skippedCount, setSkippedCount] = useState(0);
  const [failureError, setFailureError] = useState<unknown>(null);
  const [finishedSummary, setFinishedSummary] = useState<string | null>(null);
  const [hasApplied, setHasApplied] = useState(false);

  const sceneOptions = buildTagOptions(vocabulary?.scene_vocabulary, vocabulary?.scenes);
  const taskOptions = buildTagOptions(vocabulary?.task_vocabulary, vocabulary?.tasks);
  const hasAnySelection = scenes.length > 0 || tasks.length > 0 || Boolean(dataOrigin);

  function handleCloseModal(): void {
    if (running) return;
    if (hasApplied) {
      setHasApplied(false);
      onCompleted();
    }
    onClose();
  }

  async function waitBrieflyForJobs(jobIds: string[]): Promise<void> {
    if (jobIds.length === 0) return;
    const deadline = Date.now() + 4000;
    while (Date.now() < deadline) {
      const checks = await Promise.all(
        jobIds.map((jobId) =>
          getJob({ client, jobId, payload: undefined, signal: new AbortController().signal }).catch(
            () => null,
          ),
        ),
      );
      if (checks.every((job) => job === null || isJobTerminal(job))) return;
      await new Promise((resolve) => {
        setTimeout(resolve, 250);
      });
    }
  }

  async function handleRunBatch(): Promise<void> {
    if (!hasAnySelection || targets.length === 0 || running) return;
    setRunning(true);
    setDoneCount(0);
    setSkippedCount(0);
    setFailureError(null);
    setFinishedSummary(null);

    let submitted = 0;
    let unchanged = 0;
    const submittedJobIds: string[] = [];
    try {
      for (const target of targets) {
        const signal = new AbortController().signal;
        const page = await getEditableFields({
          client,
          payload: { datasetId: target.datasetId, document: "数据集信息.json", offset: 0 },
          signal,
        });
        const changes: FieldEdits["changes"][number][] = [];
        if (scenes.length > 0) {
          const current = extractStringList(page.fields.find((f) => f.path[0] === "scene")?.value);
          const next = mergeTags(current, scenes, strategy);
          if (JSON.stringify(next) !== JSON.stringify(current)) {
            changes.push({
              document: page.document,
              expected_sha256: page.sha256,
              path: ["scene"],
              value: next,
            });
          }
        }
        if (tasks.length > 0) {
          const current = extractStringList(page.fields.find((f) => f.path[0] === "tasks")?.value);
          const next = mergeTags(current, tasks, strategy);
          if (JSON.stringify(next) !== JSON.stringify(current)) {
            changes.push({
              document: page.document,
              expected_sha256: page.sha256,
              path: ["tasks"],
              value: next,
            });
          }
        }
        if (dataOrigin) {
          const current = page.fields.find((f) => f.path[0] === "data_origin")?.value;
          if (current !== dataOrigin) {
            changes.push({
              document: page.document,
              expected_sha256: page.sha256,
              path: ["data_origin"],
              value: dataOrigin,
            });
          }
        }
        if (changes.length === 0) {
          unchanged += 1;
          setSkippedCount(unchanged);
        } else {
          const job = await previewFieldEdits({
            client,
            payload: { dataset_id: target.datasetId, changes, auto_apply: true },
            signal,
          });
          submittedJobIds.push(job.job_id);
          submitted += 1;
        }
        setDoneCount(submitted + unchanged);
      }
      await waitBrieflyForJobs(submittedJobIds);
      await new Promise((resolve) => {
        setTimeout(resolve, 350);
      });
      await queryClient.invalidateQueries({ queryKey: ["datasets"] });
      void queryClient.invalidateQueries({ queryKey: ["jobs", "list"] });
      setHasApplied(true);
      setFinishedSummary(
        `已完成 ${String(submitted)} 个数据集的分类标注更新${unchanged > 0 ? `（${String(unchanged)} 个数据集原值已一致，自动跳过）` : ""}。`,
      );
    } catch (err: unknown) {
      setFailureError(err);
    } finally {
      setRunning(false);
    }
  }

  const percent =
    targets.length > 0 ? Math.round(((doneCount + skippedCount * 0) / targets.length) * 100) : 0;

  return (
    <Modal
      open={open}
      title={`批量分类标注（已选 ${String(targets.length)} 个数据集）`}
      footer={null}
      width={620}
      destroyOnHidden
      onCancel={handleCloseModal}
    >
      <Flex vertical gap="middle">
        <Typography.Text type="secondary">
          逐条经受控导航写锁更新数据集的场景、任务或数据来源，绝不触碰存储根上的原始数据文件。
        </Typography.Text>

        {failureError !== null && <DiagnosticCard failure={toFailureView(failureError)} />}
        {finishedSummary && <Alert type="success" showIcon title={finishedSummary} />}

        <div>
          <Typography.Text strong>多值标签合并方式（场景 / 任务）</Typography.Text>
          <div>
            <Radio.Group
              value={strategy}
              disabled={running}
              onChange={(e) => {
                setStrategy(e.target.value as MergeStrategy);
              }}
              options={[
                { value: "append", label: "追加合并（保留原有标签）" },
                { value: "replace", label: "覆盖替换（替换为所选标签）" },
              ]}
            />
          </div>
        </div>

        <label>
          <Typography.Text strong>批量场景标签（可选，支持选择或输入新编码）</Typography.Text>
          <Select<string[]>
            mode="tags"
            maxTagCount="responsive"
            open={sceneDropdownOpen}
            onOpenChange={setSceneDropdownOpen}
            onInputKeyDown={(event) => {
              if (event.key === "Enter") setSceneDropdownOpen(false);
            }}
            allowClear
            virtual={false}
            aria-label="批量场景标签"
            style={{ width: "100%" }}
            disabled={running}
            placeholder="留空表示不修改场景标签"
            value={scenes}
            options={sceneOptions}
            onChange={setScenes}
          />
        </label>

        <label>
          <Typography.Text strong>批量任务标签（可选，支持选择或输入新编码）</Typography.Text>
          <Select<string[]>
            mode="tags"
            maxTagCount="responsive"
            open={taskDropdownOpen}
            onOpenChange={setTaskDropdownOpen}
            onInputKeyDown={(event) => {
              if (event.key === "Enter") setTaskDropdownOpen(false);
            }}
            allowClear
            virtual={false}
            aria-label="批量任务标签"
            style={{ width: "100%" }}
            disabled={running}
            placeholder="留空表示不修改任务标签"
            value={tasks}
            options={taskOptions}
            onChange={setTasks}
          />
        </label>

        <label>
          <Typography.Text strong>批量设置数据来源（可选）</Typography.Text>
          <Select<string | undefined>
            allowClear
            virtual={false}
            aria-label="批量数据来源"
            style={{ width: "100%" }}
            disabled={running}
            placeholder="留空表示不修改数据来源"
            value={dataOrigin}
            options={BATCH_DATA_ORIGINS.map((origin) => ({ value: origin, label: origin }))}
            onChange={(val) => {
              setDataOrigin(val);
            }}
          />
        </label>

        {(running || doneCount > 0) && (
          <Progress
            percent={percent}
            status={failureError !== null ? "exception" : running ? "active" : "success"}
          />
        )}

        <Flex justify="end" gap="small">
          <Button disabled={running} onClick={handleCloseModal}>
            {finishedSummary ? "关闭" : "取消"}
          </Button>
          <Button
            type="primary"
            loading={running}
            disabled={!hasAnySelection || targets.length === 0}
            onClick={() => {
              void handleRunBatch();
            }}
          >
            提交批量标注
          </Button>
        </Flex>
      </Flex>
    </Modal>
  );
}
