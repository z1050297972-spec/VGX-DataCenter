// 两个创建路由的流程装配；参数只留内存，确认永远引用保存的同一份预览。
import { useCallback, useState, type ReactElement } from "react";
import { Alert, Breadcrumb, Button, Card, Flex, Progress, Result, Typography } from "antd";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useRouter } from "@tanstack/react-router";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import {
  DATASET_GC_TIME_MS,
  DATASET_STALE_TIME_MS,
  listDatasets,
  type DatasetList,
} from "../api/datasets";
import { CreateDatasetForm, CreateLinkForm, FormatEntryPicker } from "./CreationForms";
import { CreationReview, CreationConflict } from "./CreationReview";
import { DiagnosticCard, JobDiagnosticCard } from "../DiagnosticCard";
import { useCreationFlow, type CreationSearch, type CreationFlow } from "./creationState";
import { getRememberedDatasetSearch } from "./search";
import { formatJobWaitReason, isJobSucceeded } from "../jobs/InlineJobProgressBanner";
import { isJobTerminal, jobStatusLabel } from "../jobs/progress";
import type {
  CreationPreview,
  DatasetPreviewInput,
  LinkPreviewInput,
  FormatSelection,
} from "../api/datasetCreation";
import type { Job } from "../api/jobs";
import "./creation.css";

const EMPTY_DATASETS: DatasetList = {
  items: [],
  total: 0,
  offset: 0,
  limit: 50,
  indexed_at: null,
};

/** 创建页面的受控路由上下文。 */
export interface CreationScreenProps {
  /** 当前操作固定为建链或新增数据集。 */
  operation: CreationPreview["operation"];
  /** 经真实 Router 校验的文本编号。 */
  search: CreationSearch;
}

export function CreationScreen(props: CreationScreenProps): ReactElement {
  const navigate = useNavigate();
  const router = useRouter();
  const client = useAccountClient();
  const account = useCurrentAccount();
  const [link, setLink] = useState<LinkPreviewInput>({
    dataset_id: props.search.dataset_id ?? "",
    link: { name: "原始数据", target_path: "", fallback_format: null },
    format_entries: [],
    complete_planned_collection: true,
    auto_apply: true,
  });
  const [dataset, setDataset] = useState<DatasetPreviewInput>({
    collection: initialCollection(props.search.mode),
    dataset_name: "",
    data_origin: "",
    link: { name: "", target_path: "", fallback_format: null },
    format_entries: [],
    auto_apply: true,
  });
  const [datasetKeyword, setDatasetKeyword] = useState("");
  const datasetsQuery = useQuery({
    queryKey: ["creation", account.data?.account_id, "datasets", datasetKeyword],
    queryFn: ({ signal }) =>
      listDatasets({
        client,
        payload: { q: datasetKeyword || undefined, offset: 0, limit: 50 },
        signal,
      }),
    enabled: props.operation === "create_link",
    placeholderData: (previous) => previous,
    retry: false,
    staleTime: DATASET_STALE_TIME_MS,
    gcTime: DATASET_GC_TIME_MS,
    refetchOnWindowFocus: false,
  });
  const onPreviewed = useCallback(
    (preview: CreationPreview) => {
      void navigate({
        to: props.operation === "create_link" ? "/datasets/links/new" : "/datasets/new",
        search: {
          dataset_id: preview.operation === "create_link" ? preview.dataset_id : undefined,
          preview_job_id: preview.preview_job_id,
          mode: props.search.mode,
        },
        replace: true,
      });
    },
    [navigate, props.operation, props.search.mode],
  );
  const flow = useCreationFlow({
    operation: props.operation,
    previewJobId: props.search.preview_job_id,
    onPreviewed,
  });
  const busy = flow.stage === "previewing" || flow.stage === "submitting";
  const baseLink =
    flow.preview && "dataset_id" in flow.preview.parameters ? flow.preview.parameters : link;
  const baseDataset =
    flow.preview && "dataset_name" in flow.preview.parameters ? flow.preview.parameters : dataset;
  function clearPreview(): void {
    flow.edit();
    void navigate({
      to: props.operation === "create_link" ? "/datasets/links/new" : "/datasets/new",
      search: {
        mode: props.search.mode,
        dataset_id: props.operation === "create_link" ? baseLink.dataset_id : undefined,
      },
      replace: true,
    });
  }
  function changeFormats(values: FormatSelection[]): void {
    if (props.operation === "create_link") setLink({ ...baseLink, format_entries: values });
    else setDataset({ ...baseDataset, format_entries: values });
    clearPreview();
  }
  function returnToDatasets(): void {
    const saved = getRememberedDatasetSearch(router);
    void navigate({ to: "/datasets", search: saved ?? {} });
  }
  function openCreatedDataset(entryPath?: string): void {
    const saved = getRememberedDatasetSearch(router);
    void navigate({
      to: "/datasets",
      search: entryPath
        ? { ...(saved ?? {}), selected: entryPath, tree_view: "task" }
        : (saved ?? {}),
    });
  }
  return (
    <section className="creation-page">
      <header className="app-page-header creation-header">
        <div className="creation-header-main">
          <Breadcrumb
            items={[
              { title: "数据集" },
              { title: props.operation === "create_link" ? "建链" : "新增" },
            ]}
          />
          <Typography.Title level={2} className="app-page-title">
            {creationTitle(props.operation, props.search.mode)}
          </Typography.Title>
        </div>
        <Button aria-label="返回数据集" onClick={returnToDatasets}>
          返回数据集
        </Button>
      </header>
      <FlowFeedback flow={flow} onEdit={clearPreview} />
      <CreationBody
        flow={flow}
        operation={props.operation}
        link={link}
        collectionMode={props.search.mode === "collection"}
        dataset={dataset}
        list={datasetsQuery.data}
        listLoading={datasetsQuery.isFetching}
        busy={busy}
        onLink={(value) => {
          setLink(value);
          clearPreview();
        }}
        onDataset={(value) => {
          setDataset(value);
          clearPreview();
        }}
        onDatasetSearch={setDatasetKeyword}
        onFormats={changeFormats}
        onEdit={() => {
          setLink(baseLink);
          setDataset(baseDataset);
          clearPreview();
        }}
        onOpenDataset={openCreatedDataset}
      />
    </section>
  );
}

function formatPreviewStatusText(flow: CreationFlow): string {
  if (flow.previewJob?.state === "queued") {
    const waitReason = formatJobWaitReason(flow.previewJob);
    return `预览作业 #${flow.previewJob.job_id} 排队中${waitReason ? `（${waitReason}）` : ""}…`;
  }
  return flow.autoApplied ? "正在校验并自动提交写入…" : "正在生成预览…";
}

function FlowFeedback({ flow, onEdit }: { flow: CreationFlow; onEdit: () => void }): ReactElement {
  return (
    <>
      <FlowFailure flow={flow} onEdit={onEdit} />
      <PreviewFailure job={flow.previewJob} />
      {flow.stage === "previewing" && <p role="status">{formatPreviewStatusText(flow)}</p>}
    </>
  );
}
function FlowFailure({
  flow,
  onEdit,
}: {
  flow: CreationFlow;
  onEdit: () => void;
}): ReactElement | null {
  if (!flow.failure) return null;
  if (flow.failure.kind === "problem" && flow.failure.problem.status === 409)
    return <CreationConflict failure={flow.failure} onPreviewAgain={onEdit} />;
  return <DiagnosticCard failure={flow.failure} />;
}
function PreviewFailure({ job }: { job: Job | undefined }): ReactElement | null {
  if (job?.state !== "completed" || job.summary?.outcome !== "failed") return null;
  return (
    <>
      <Alert type="error" title="预览未成功，请修改参数后重新预览" />
      <JobDiagnosticCard job={job} />
    </>
  );
}
interface BodyProps {
  flow: CreationFlow;
  operation: CreationPreview["operation"];
  link: LinkPreviewInput;
  collectionMode: boolean;
  dataset: DatasetPreviewInput;
  list: DatasetList | undefined;
  listLoading: boolean;
  busy: boolean;
  onLink: (value: LinkPreviewInput) => void;
  onDataset: (value: DatasetPreviewInput) => void;
  onDatasetSearch: (keyword: string) => void;
  onFormats: (values: FormatSelection[]) => void;
  onEdit: () => void;
  onOpenDataset: (entryPath?: string) => void;
}
function CreationBody(props: BodyProps): ReactElement {
  const { flow } = props;
  if (!flow.options) return <p role="status">正在读取创建选项…</p>;
  if (flow.autoApplyActive)
    return (
      <AutoApplyBody
        flow={flow}
        operation={props.operation}
        onEdit={props.onEdit}
        onOpenDataset={props.onOpenDataset}
      />
    );
  if (flow.preview)
    return (
      <PreviewBody
        flow={flow}
        busy={props.busy}
        onFormats={props.onFormats}
        onEdit={props.onEdit}
      />
    );
  if (props.operation === "create_link")
    return (
      <CreateLinkForm
        value={props.link}
        options={flow.options}
        entryOptions={flow.formatEntryOptions}
        datasets={props.list ?? EMPTY_DATASETS}
        datasetsLoading={props.listLoading}
        pending={props.busy}
        onChange={props.onLink}
        onPreview={flow.previewParameters}
        onDatasetSearch={props.onDatasetSearch}
      />
    );
  return (
    <CreateDatasetForm
      collectionMode={props.collectionMode}
      value={props.dataset}
      options={flow.options}
      entryOptions={flow.formatEntryOptions}
      pending={props.busy}
      onChange={props.onDataset}
      onPreview={flow.previewParameters}
    />
  );
}

function AutoApplyBody({
  flow,
  operation,
  onEdit,
  onOpenDataset,
}: {
  flow: CreationFlow;
  operation: CreationPreview["operation"];
  onEdit: () => void;
  onOpenDataset: (entryPath?: string) => void;
}): ReactElement {
  const writeJob = flow.autoWriteJob;
  const entryPath = flow.preview?.report.creation?.canonical_entry_path;
  const label = flow.preview
    ? `${flow.preview.dataset_name}（${flow.preview.dataset_id}）`
    : undefined;
  const actionName = operation === "create_link" ? "添加链接" : "创建数据集";
  if (writeJob && isJobTerminal(writeJob)) {
    return (
      <AutoApplyTerminal
        writeJob={writeJob}
        operation={operation}
        actionName={actionName}
        label={label}
        entryPath={entryPath}
        onEdit={onEdit}
        onOpenDataset={onOpenDataset}
      />
    );
  }
  return (
    <AutoApplyPendingCard
      flow={flow}
      actionName={actionName}
      label={label}
      entryPath={entryPath}
      onEdit={onEdit}
      onOpenDataset={onOpenDataset}
    />
  );
}

function AutoApplyTerminal({
  writeJob,
  operation,
  actionName,
  label,
  entryPath,
  onEdit,
  onOpenDataset,
}: {
  writeJob: Job;
  operation: CreationPreview["operation"];
  actionName: string;
  label: string | undefined;
  entryPath: string | undefined;
  onEdit: () => void;
  onOpenDataset: (entryPath?: string) => void;
}): ReactElement {
  const succeeded = isJobSucceeded(writeJob);
  if (!succeeded) {
    return (
      <section aria-label="自动写入状态">
        <Alert type="error" title={`${actionName}自动写入失败`} />
        <JobDiagnosticCard job={writeJob} />
        <div className="creation-actions">
          <Button onClick={onEdit}>修改参数</Button>
          <Link to="/jobs/$jobId" params={{ jobId: writeJob.job_id }}>
            查看作业 #{writeJob.job_id}
          </Link>
        </div>
      </section>
    );
  }
  return (
    <section aria-label="自动写入状态">
      <Result
        status="success"
        title={operation === "create_link" ? "链接已添加" : "数据集已创建"}
        subTitle={
          label
            ? `${label} 已完成写入（作业 #${writeJob.job_id}）。`
            : `已完成写入（作业 #${writeJob.job_id}）。`
        }
        extra={
          <Flex gap="small" justify="center" wrap>
            <Button
              type="primary"
              onClick={() => {
                onOpenDataset(entryPath);
              }}
            >
              查看数据集
            </Button>
            <Button onClick={onEdit}>继续修改参数</Button>
            <Link to="/jobs/$jobId" params={{ jobId: writeJob.job_id }}>
              查看写入作业
            </Link>
          </Flex>
        }
      />
    </section>
  );
}

function resolveAutoApplyPendingTexts(
  actionName: string,
  writeJob: Job | undefined,
): { readonly cardTitle: string; readonly alertTitle: string } {
  if (!writeJob) {
    return {
      cardTitle: `已提交自动${actionName}`,
      alertTitle: "预览无冲突，正在查询自动写入作业…",
    };
  }
  if (writeJob.state === "queued") {
    const waitReason = formatJobWaitReason(writeJob);
    return {
      cardTitle: `自动${actionName}排队中`,
      alertTitle: `预览无冲突，自动写入作业 #${writeJob.job_id} 排队中${waitReason ? `（${waitReason}）` : ""}`,
    };
  }
  return {
    cardTitle: `正在自动${actionName}`,
    alertTitle: `预览无冲突，正在自动写入（作业 #${writeJob.job_id}：${jobStatusLabel(writeJob)}）`,
  };
}

function AutoApplyPendingCard({
  flow,
  actionName,
  label,
  entryPath,
  onEdit,
  onOpenDataset,
}: {
  flow: CreationFlow;
  actionName: string;
  label: string | undefined;
  entryPath: string | undefined;
  onEdit: () => void;
  onOpenDataset: (entryPath?: string) => void;
}): ReactElement {
  const writeJob = flow.autoWriteJob;
  const progress = writeJob?.progress;
  const detailJobId = writeJob?.job_id ?? flow.previewJob?.job_id;
  const detailLinkLabel = writeJob
    ? `查看写入作业 #${writeJob.job_id}`
    : `查看预览作业 #${detailJobId ?? ""}`;
  const { cardTitle, alertTitle } = resolveAutoApplyPendingTexts(actionName, writeJob);
  const canViewDataset = Boolean(writeJob && isJobSucceeded(writeJob));
  return (
    <Card title={cardTitle}>
      <Flex vertical gap="small" role="region" aria-label="自动写入状态">
        {writeJob || flow.autoWriteLoading ? (
          <Alert
            type="info"
            showIcon
            title={alertTitle}
            description={label ? `目标数据集：${label}` : undefined}
          />
        ) : (
          <Alert
            type="error"
            showIcon
            title="预览已完成，但未找到自动派发的导航写入作业，请前往作业列表核查或手动确认写入"
            action={<Link to="/jobs">前往作业列表</Link>}
          />
        )}
        {progress && (
          <>
            <Typography.Text type="secondary">
              {progress.total !== null
                ? `${progress.stage_name}：${String(progress.done)}/${String(progress.total)} ${progress.unit}`
                : `${progress.stage_name}：${String(progress.done)} ${progress.unit}`}
            </Typography.Text>
            {progress.total !== null && (
              <Progress
                percent={
                  progress.total === 0 ? 0 : Math.round((100 * progress.done) / progress.total)
                }
                size="small"
              />
            )}
          </>
        )}
        <Flex gap="small" align="center" wrap>
          <Button
            type="primary"
            disabled={!canViewDataset}
            onClick={() => {
              if (canViewDataset) onOpenDataset(entryPath);
            }}
          >
            查看数据集
          </Button>
          {detailJobId && (
            <Link to="/jobs/$jobId" params={{ jobId: detailJobId }}>
              {detailLinkLabel}
            </Link>
          )}
          <Button onClick={onEdit}>继续修改参数</Button>
        </Flex>
      </Flex>
    </Card>
  );
}
function PreviewBody({
  flow,
  busy,
  onFormats,
  onEdit,
}: {
  flow: CreationFlow;
  busy: boolean;
  onFormats: (values: FormatSelection[]) => void;
  onEdit: () => void;
}): ReactElement | null {
  const preview = flow.preview;
  if (!preview || !flow.options) return null;
  return (
    <>
      <FormatEntryPicker
        options={flow.options.formats}
        choices={flow.formatEntryOptions}
        value={preview.parameters.format_entries}
        disabled={busy}
        onChange={onFormats}
      />
      <CreationReview
        preview={preview}
        pending={busy}
        submitted={flow.stage === "submitted"}
        onEdit={onEdit}
        onConfirm={() => {
          flow.confirm({
            preview_job_id: preview.preview_job_id,
            acknowledged_queue_job_ids: preview.queued_jobs.map((item) => item.job_id),
          });
        }}
      />
    </>
  );
}

// 模式只决定初始草稿；恢复时采用服务端预览保存的参数。
function initialCollection(mode: CreationSearch["mode"]): DatasetPreviewInput["collection"] {
  return mode === "collection"
    ? { status: "planned", method_id: null, purpose_id: null, robot_ids: [] }
    : null;
}
// 标题区分采集模式，底层作业仍沿用新增数据集。
function creationTitle(
  operation: CreationPreview["operation"],
  mode: CreationSearch["mode"],
): string {
  if (operation === "create_link") return "建链";
  return mode === "collection" ? "新建采集任务" : "新增数据集";
}
