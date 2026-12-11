// 数据集详情共享部件（11、16、M1-04）；索引时间和现场 JSON 时间不混为一份快照。
import { lazy, Suspense, useState, type ReactElement } from "react";
import { useNavigate } from "@tanstack/react-router";
import { Alert, Button, Flex, Space, Typography } from "antd";
import {
  enrichDatasetMetadata,
  rescanDataset,
  sizeDataset,
  type DatasetDetail,
} from "../api/datasets";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { useJobAction } from "../jobs/_actions";
import { DiagnosticCard, DiagnosticEntries } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { DatasetLineage } from "./Lineage";
import { CollectionInformation } from "./CollectionInformation";
import { SubtaskNotes } from "./SubtaskNotes";
import { DatasetSizeSummary } from "./Sizes";
import { RepointEditor } from "./Repoint";
import { DatasetInformation } from "./Information";
import { DatasetLinks } from "./Entries";
import { CreateLinkEntry } from "./CreationEntries";
import { useDatasetDetail } from "./queries";
import { formatDateTime } from "../time";
import { InlineEditSession, InlineEditActions } from "./FieldEditing";
import type { FieldEditingState } from "./fieldEditingState";
import { DatasetModelsCard } from "../models/DatasetModelsCard";

const LazyFileViewer = lazy(() =>
  import("./FileViewer").then((module) => ({ default: module.FileViewer })),
);

interface DetailProps {
  /** 当前相对入口路径。 */
  entryPath: string;
  /** 跨视图时给出完整入口，布局负责更新 URL。 */
  onJump: (entry: DatasetDetail["entry"]) => void;
  /** 返回列表，不清除筛选。 */
  onClose: () => void;
}

/**
 * 显示当前入口详情及全部关联入口的位置。
 */
export function DatasetDetails(props: DetailProps): ReactElement {
  const query = useDatasetDetail(props.entryPath);
  const account = useCurrentAccount();
  return (
    <>
      {query.isPending && <p role="status">正在加载详情</p>}
      {query.error && <DiagnosticCard failure={toFailureView(query.error)} />}
      {query.data && (
        <DetailSession
          key={JSON.stringify([
            account.data?.account_id,
            props.entryPath,
            query.data.entry.dataset_id,
          ])}
          detail={query.data}
          onJump={props.onJump}
          onClose={props.onClose}
          refresh={() => {
            void query.refetch();
          }}
        />
      )}
    </>
  );
}

function DetailSession(props: {
  detail: DatasetDetail;
  onJump: DetailProps["onJump"];
  onClose: () => void;
  refresh: () => void;
}): ReactElement {
  const navigate = useNavigate();
  const [editing, setEditing] = useState(false);
  const [rawInfoOpen, setRawInfoOpen] = useState(false);
  const [fileViewerMode, setFileViewerMode] = useState<"closed" | "files" | "episode">("closed");
  const fileViewerOpen = fileViewerMode !== "closed";
  function finish(): void {
    setEditing(false);
    props.refresh();
  }
  function content(state?: FieldEditingState): ReactElement {
    const datasetId = props.detail.entry.dataset_id;
    return (
      <section aria-label="数据集详情">
        <header className="browser-detail-header">
          <div className="browser-detail-header-top">
            <Flex align="center" gap="small" wrap>
              <Button size="small" onClick={props.onClose}>
                返回列表
              </Button>
              <Typography.Title level={3} className="browser-detail-title">
                {props.detail.entry.name}
              </Typography.Title>
            </Flex>
            <Space size="small" wrap>
              <Button
                aria-label="查看原文件"
                type={fileViewerMode === "files" ? "primary" : "default"}
                disabled={!datasetId}
                onClick={() => {
                  setFileViewerMode((prev) => (prev === "files" ? "closed" : "files"));
                }}
              >
                {fileViewerMode === "files" ? "关闭原文件" : "查看原文件"}
              </Button>
              <Button
                aria-label="Episode 同步查看"
                type={fileViewerMode === "episode" ? "primary" : "default"}
                disabled={!datasetId}
                onClick={() => {
                  setFileViewerMode((prev) => (prev === "episode" ? "closed" : "episode"));
                }}
              >
                {fileViewerMode === "episode" ? "关闭同步查看" : "Episode 同步查看"}
              </Button>
            </Space>
          </div>
          <div className="browser-detail-header-actions">
            <Button
              aria-label="编辑"
              disabled={!datasetId || !!state}
              onClick={() => {
                setEditing(true);
              }}
            >
              编辑
            </Button>
            <CreateLinkEntry datasetId={datasetId} />
            <RepointEditor detail={props.detail} />
            <Button
              aria-label="关联作业"
              onClick={() => {
                void navigate({ to: "/jobs", search: { q: props.detail.entry.name } });
              }}
            >
              关联作业
            </Button>
          </div>
        </header>
        {fileViewerOpen && datasetId && (
          <div className="browser-detail-section">
            <Suspense fallback={<p role="status">正在加载原文件查看器</p>}>
              <LazyFileViewer
                key={`${datasetId}:${fileViewerMode}`}
                datasetId={datasetId}
                linkNames={props.detail.links.map((link) => link.name)}
                initialMode={fileViewerMode === "episode" ? "episode" : "files"}
              />
            </Suspense>
          </div>
        )}
        <DetailContent
          detail={props.detail}
          onJump={props.onJump}
          editing={state}
          rawInfoOpen={rawInfoOpen}
          onRawInfoOpenChange={setRawInfoOpen}
          onOpenFileViewer={() => {
            setFileViewerMode("files");
          }}
          onRefresh={props.refresh}
        />
        {state && <InlineEditActions state={state} onCancel={finish} />}
      </section>
    );
  }
  return editing && props.detail.entry.dataset_id ? (
    <InlineEditSession datasetId={props.detail.entry.dataset_id} onFinish={finish}>
      {content}
    </InlineEditSession>
  ) : (
    content()
  );
}

function DetailContent({
  detail,
  onJump,
  editing,
  rawInfoOpen,
  onRawInfoOpenChange,
  onOpenFileViewer,
  onRefresh,
}: {
  detail: DatasetDetail;
  onJump: DetailProps["onJump"];
  editing?: FieldEditingState;
  rawInfoOpen: boolean;
  onRawInfoOpenChange: (open: boolean) => void;
  onOpenFileViewer: () => void;
  onRefresh: () => void;
}): ReactElement {
  const client = useAccountClient();
  const rescan = useJobAction(
    (datasetId: string, signal) => rescanDataset({ client, payload: datasetId, signal }),
    { cardTitle: "重新检查" },
  );
  const sizing = useJobAction(
    (datasetId: string, signal) => sizeDataset({ client, payload: datasetId, signal }),
    { cardTitle: "统计大小" },
  );
  const enrich = useJobAction(
    (datasetId: string, signal) => enrichDatasetMetadata({ client, payload: datasetId, signal }),
    { cardTitle: "自动补全信息" },
  );
  const otherEntries = detail.entries.filter(
    (entry) => entry.entry_path !== detail.entry.entry_path,
  );
  return (
    <>
      {detail.diagnostics.length > 0 && (
        <div className="browser-detail-section browser-detail-diagnostics">
          <Alert
            type={detail.diagnostics.some((item) => item.level === "error") ? "error" : "warning"}
            showIcon
            title={`发现 ${String(detail.diagnostics.length)} 项数据集检查提示`}
            description="请核对以下导航层或存储检查诊断；处理完成后可点击“重新检查”刷新索引。"
          />
          <DiagnosticEntries diagnostics={detail.diagnostics} />
        </div>
      )}
      <div className="browser-detail-section">
        <DatasetInformation
          document={detail.canonical_information}
          size={detail.dataset_size}
          editing={editing}
          rawOpen={rawInfoOpen}
          onRawOpenChange={onRawInfoOpenChange}
        />
      </div>
      <CollectionInformation collection={detail.collection} editing={editing} />
      <DatasetLineage datasetId={detail.entry.dataset_id} lineage={detail.lineage} />
      <DatasetModelsCard
        datasetId={detail.entry.dataset_id}
        entryPath={detail.entry.entry_path}
        onOpenFileViewer={onOpenFileViewer}
      />
      {detail.index_stale && (
        <Alert
          type="warning"
          title="索引过期"
          description="导航文件已变化，链接状态和大小可能过期。"
          action={
            <Button
              disabled={!detail.entry.dataset_id || rescan.isPending}
              onClick={() => {
                if (detail.entry.dataset_id) rescan.mutate(detail.entry.dataset_id);
              }}
            >
              重新扫描
            </Button>
          }
        />
      )}
      <div className="browser-detail-section">
        <div className="browser-detail-summary">
          <div className="browser-meta-tile">
            <span className="browser-meta-label">数据集编号</span>
            <p className="browser-detail-mono">{detail.entry.dataset_id ?? "身份未知"}</p>
          </div>
          <div className="browser-meta-tile">
            <span className="browser-meta-label">当前入口路径</span>
            <p className="browser-detail-mono">{detail.entry.entry_path}</p>
          </div>
          <div className="browser-meta-tile">
            <span className="browser-meta-label">索引时间</span>
            <p>索引时间：{formatDateTime(detail.indexed_at)}</p>
          </div>
          <div className="browser-meta-tile">
            <span className="browser-meta-label">本次读取</span>
            <p>本次读取：{formatDateTime(detail.observed_at)}</p>
          </div>
        </div>
      </div>
      {otherEntries.length > 0 && (
        <section className="browser-detail-section">
          <Typography.Title level={5}>跨视图跳转</Typography.Title>
          <Flex gap="small" wrap>
            {otherEntries.map((entry) => (
              <Button
                key={entry.entry_path}
                aria-label={`跳转到 ${entry.entry_path}`}
                onClick={() => {
                  onJump(entry);
                }}
              >
                {entry.entry_path}
              </Button>
            ))}
          </Flex>
        </section>
      )}
      <div className="browser-detail-section">
        <DatasetSizeSummary
          size={detail.dataset_size}
          actions={
            <>
              <Button
                disabled={!detail.entry.dataset_id || rescan.isPending}
                loading={rescan.isPending}
                onClick={() => {
                  if (detail.entry.dataset_id) rescan.mutate(detail.entry.dataset_id);
                }}
              >
                重新检查
              </Button>
              <Button
                disabled={!detail.entry.dataset_id || sizing.isPending}
                loading={sizing.isPending}
                onClick={() => {
                  if (detail.entry.dataset_id) sizing.mutate(detail.entry.dataset_id);
                }}
              >
                统计大小
              </Button>
              <Button
                disabled={!detail.entry.dataset_id || enrich.isPending}
                loading={enrich.isPending}
                onClick={() => {
                  if (detail.entry.dataset_id) enrich.mutate(detail.entry.dataset_id);
                }}
              >
                自动补全信息
              </Button>
            </>
          }
        />
        {sizing.error && <DiagnosticCard failure={toFailureView(sizing.error)} />}
        {rescan.error && <DiagnosticCard failure={toFailureView(rescan.error)} />}
        {enrich.error && <DiagnosticCard failure={toFailureView(enrich.error)} />}
      </div>
      <div className="browser-detail-section">
        <DatasetLinks links={detail.links} />
      </div>
      <div className="browser-detail-section">
        <SubtaskNotes
          datasetId={detail.entry.dataset_id}
          document={detail.canonical_information}
          globalEditing={Boolean(editing)}
          onSaved={onRefresh}
        />
      </div>
    </>
  );
}
