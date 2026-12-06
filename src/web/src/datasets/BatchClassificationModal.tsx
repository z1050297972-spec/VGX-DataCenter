// 数据集列表多选批量分类标注弹窗：复用受控 editable-fields + auto_apply 导航写入流水线，不绕过写锁与前像校验。
import { useRef, useState, type ReactElement } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Flex, Modal, Progress, Radio, Select, Typography } from "antd";
import { useAccountClient } from "../accounts/runtime";
import type { DatasetFilters } from "../api/datasets";
import {
  getEditableFields,
  previewFieldEdits,
  type EditablePage,
  type FieldEdits,
} from "../api/fieldEditing";
import { getJob, listJobs, type Job, type JobList } from "../api/jobs";
import { isJobSucceeded } from "../jobs/InlineJobProgressBanner";
import { isJobTerminal } from "../jobs/progress";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { invalidateDatasetWriteCaches } from "./useDatasetWriteRefresh";

type AccountClient = ReturnType<typeof useAccountClient>;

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

function buildPageFieldChanges(
  page: EditablePage,
  scenes: readonly string[],
  tasks: readonly string[],
  dataOrigin: string | undefined,
  strategy: MergeStrategy,
): FieldEdits["changes"] {
  const changes: FieldEdits["changes"][number][] = [];
  if (scenes.length > 0) {
    const current = extractStringList(page.fields.find((f) => f.path[0] === "scene")?.value);
    const next = mergeTags(current, [...scenes], strategy);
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
    const next = mergeTags(current, [...tasks], strategy);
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
  return changes;
}

function delayMs(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

async function waitForJobsUntilTerminal(
  client: AccountClient,
  jobIds: readonly string[],
  deadlineMs: number,
): Promise<(Job | null)[]> {
  if (jobIds.length === 0) return [];
  let latest: (Job | null)[] = [];
  while (Date.now() < deadlineMs) {
    latest = await Promise.all(
      jobIds.map((jobId) =>
        getJob({ client, jobId, payload: undefined, signal: new AbortController().signal }).catch(
          () => null,
        ),
      ),
    );
    if (latest.every((item) => item === null || isJobTerminal(item))) return latest;
    await delayMs(250);
  }
  return latest;
}

async function lookupFollowupWriteJobIds(
  client: AccountClient,
  previewIds: ReadonlySet<string>,
): Promise<string[]> {
  if (previewIds.size === 0) return [];
  const found = new Map<string, string>();
  for (let attempt = 0; attempt < 3; attempt += 1) {
    let cursor: string | undefined = undefined;
    for (let pageIdx = 0; pageIdx < 3; pageIdx += 1) {
      const page: JobList | null = await listJobs({
        client,
        payload: { type_name: "nav_write_apply", limit: 50, ...(cursor ? { cursor } : {}) },
        signal: new AbortController().signal,
      }).catch(() => null);
      if (!page) break;
      for (const item of page.items) {
        const rawPreviewId = item.parameters.preview_job_id;
        const previewId =
          typeof rawPreviewId === "number" || typeof rawPreviewId === "string"
            ? String(rawPreviewId)
            : "";
        if (item.type_name === "nav_write_apply" && previewIds.has(previewId)) {
          found.set(previewId, item.job_id);
        }
      }
      if (found.size >= previewIds.size || !page.next_cursor) break;
      cursor = page.next_cursor;
    }
    if (found.size >= previewIds.size || attempt === 2) break;
    await delayMs(250);
  }
  return Array.from(found.values());
}

async function waitForPreviewAndFollowupWrites(
  client: AccountClient,
  previewJobIds: readonly string[],
): Promise<{ readonly failedCount: number }> {
  if (previewJobIds.length === 0) return { failedCount: 0 };
  const deadlineMs = Date.now() + 12_000;
  const previewJobs = await waitForJobsUntilTerminal(client, previewJobIds, deadlineMs);
  const succeededPreviewIds = new Set<string>();
  let failedCount = 0;
  for (const item of previewJobs) {
    if (!item) continue;
    if (isJobSucceeded(item)) succeededPreviewIds.add(item.job_id);
    else if (isJobTerminal(item)) failedCount += 1;
  }
  const writeJobIds = await lookupFollowupWriteJobIds(client, succeededPreviewIds);
  const writeJobs = await waitForJobsUntilTerminal(client, writeJobIds, deadlineMs);
  for (const item of writeJobs) {
    if (item && isJobTerminal(item) && !isJobSucceeded(item)) {
      failedCount += 1;
    }
  }
  return { failedCount };
}

/** 批量为多个已入库数据集设置场景标签、任务标签或数据来源；每次打开挂载全新表单子组件，杜绝残留上次进度或提示。 */
export function BatchClassificationModal({
  open,
  targets,
  vocabulary,
  onClose,
  onCompleted,
}: BatchClassificationModalProps): ReactElement {
  const [prevOpen, setPrevOpen] = useState(open);
  const [sessionKey, setSessionKey] = useState(0);
  if (open !== prevOpen) {
    setPrevOpen(open);
    if (open) {
      setSessionKey((current) => current + 1);
    }
  }
  const busyRef = useRef(false);
  const appliedRef = useRef(false);

  function handleCloseModal(): void {
    if (busyRef.current) return;
    if (appliedRef.current) {
      appliedRef.current = false;
      onCompleted();
    }
    onClose();
  }

  return (
    <Modal
      open={open}
      title={`批量分类标注（已选 ${String(targets.length)} 个数据集）`}
      footer={null}
      width={620}
      destroyOnHidden
      onCancel={handleCloseModal}
    >
      {open && (
        <BatchClassificationFormBody
          key={sessionKey}
          targets={targets}
          vocabulary={vocabulary}
          onRunningChange={(nextRunning) => {
            busyRef.current = nextRunning;
          }}
          onMarkApplied={() => {
            appliedRef.current = true;
          }}
          onRequestClose={handleCloseModal}
        />
      )}
    </Modal>
  );
}

function BatchClassificationFormBody({
  targets,
  vocabulary,
  onRunningChange,
  onMarkApplied,
  onRequestClose,
}: {
  readonly targets: readonly BatchDatasetTarget[];
  readonly vocabulary: DatasetFilters | undefined;
  readonly onRunningChange: (running: boolean) => void;
  readonly onMarkApplied: () => void;
  readonly onRequestClose: () => void;
}): ReactElement {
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
  const [failureError, setFailureError] = useState<unknown>(null);
  const [finishedSummary, setFinishedSummary] = useState<string | null>(null);
  const [finishedWithFailure, setFinishedWithFailure] = useState(false);

  const sceneOptions = buildTagOptions(vocabulary?.scene_vocabulary, vocabulary?.scenes);
  const taskOptions = buildTagOptions(vocabulary?.task_vocabulary, vocabulary?.tasks);
  const hasAnySelection = scenes.length > 0 || tasks.length > 0 || Boolean(dataOrigin);

  async function handleRunBatch(): Promise<void> {
    if (!hasAnySelection || targets.length === 0 || running) return;
    setRunning(true);
    onRunningChange(true);
    setDoneCount(0);
    setFailureError(null);
    setFinishedSummary(null);
    setFinishedWithFailure(false);

    let submitted = 0;
    let unchanged = 0;
    const submittedPreviewJobIds: string[] = [];
    try {
      for (const target of targets) {
        const signal = new AbortController().signal;
        const page = await getEditableFields({
          client,
          payload: { datasetId: target.datasetId, document: "数据集信息.json", offset: 0 },
          signal,
        });
        const changes = buildPageFieldChanges(page, scenes, tasks, dataOrigin, strategy);
        if (changes.length === 0) {
          unchanged += 1;
        } else {
          const previewJob = await previewFieldEdits({
            client,
            payload: { dataset_id: target.datasetId, changes, auto_apply: true },
            signal,
          });
          submittedPreviewJobIds.push(previewJob.job_id);
          submitted += 1;
        }
        setDoneCount(submitted + unchanged);
      }
      const { failedCount } = await waitForPreviewAndFollowupWrites(client, submittedPreviewJobIds);
      invalidateDatasetWriteCaches(queryClient, { client, followSizing: false });
      const succeededCount = Math.max(0, submitted - failedCount);
      if (succeededCount > 0 || (submitted === 0 && unchanged > 0)) {
        onMarkApplied();
      }
      setFinishedWithFailure(failedCount > 0);
      const skipSuffix =
        unchanged > 0 ? `（${String(unchanged)} 个数据集原值已一致，自动跳过）` : "";
      const failSuffix =
        failedCount > 0 ? `；另有 ${String(failedCount)} 个写入未成功，请前往作业列表核查` : "";
      setFinishedSummary(
        `已完成 ${String(succeededCount)} 个数据集的分类标注更新${skipSuffix}${failSuffix}。`,
      );
    } catch (err: unknown) {
      setFailureError(err);
    } finally {
      onRunningChange(false);
      setRunning(false);
    }
  }

  const percent = targets.length > 0 ? Math.round((doneCount / targets.length) * 100) : 0;

  return (
    <Flex vertical gap="middle">
      <Typography.Text type="secondary">
        逐条经受控导航写锁更新数据集的场景、任务或数据来源，绝不触碰存储根上的原始数据文件。
      </Typography.Text>

      {failureError !== null && <DiagnosticCard failure={toFailureView(failureError)} />}
      {finishedSummary && (
        <Alert
          type={finishedWithFailure ? "warning" : "success"}
          showIcon
          title={finishedSummary}
        />
      )}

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
          status={
            failureError !== null || finishedWithFailure
              ? "exception"
              : running
                ? "active"
                : "success"
          }
        />
      )}

      <Flex justify="end" gap="small">
        <Button disabled={running} onClick={onRequestClose}>
          {finishedSummary ? "关闭" : "取消"}
        </Button>
        <Button
          type="primary"
          aria-label="提交批量标注"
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
  );
}
