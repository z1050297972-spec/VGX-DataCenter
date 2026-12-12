// 两个分类视角共用同一份 URL 和权限范围内的统计。分页只影响下方列表。
import { useEffect, type ReactElement } from "react";
import { Link, useRouter } from "@tanstack/react-router";
import { Alert, Breadcrumb, Button, Card, Drawer, Segmented, Space, Typography } from "antd";
import { DATASET_PAGE_SIZE } from "../api/datasets";
import { useDatasetBrowser } from "./queries";
import { BrowserFilters, BrowserPanel, useBrowserActions } from "./browserState";
import { DatasetListTable } from "./BrowserParts";
import { DatasetDetails } from "./Details";
import { ClassificationGuide } from "./ClassificationGuide";
import { ClassificationManagementEntry } from "./ClassificationManagement";
import { CreateDatasetEntry } from "./CreationEntries";
import { StorageSyncEntry } from "./StorageSyncDrawer";
import { rememberDatasetSearch } from "./search";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { formatBytes } from "./formatBytes";
import { formatDateTime } from "../time";
import "./browser.css";

export function DatasetsPage(): ReactElement {
  const { search, reset } = useBrowserActions();
  if (search.invalidDatasetSearch)
    return (
      <Alert
        type="error"
        showIcon
        title="数据集筛选参数不合法"
        description="请检查链接中的筛选条件和页码，或清空筛选后再试。"
        action={<Button onClick={reset}>清空筛选</Button>}
      />
    );
  return <BrowserContent />;
}

function BrowserContent(): ReactElement {
  const router = useRouter();
  const { search, setMode, togglePanel, select, close, setPage } = useBrowserActions();
  useEffect(() => {
    rememberDatasetSearch(router, search);
  }, [router, search]);
  const query = useDatasetBrowser({
    q: search.q,
    format: search.format,
    robot_model: search.robot_model,
    storage_root: search.storage_root,
    data_origin: search.data_origin,
    scene: search.scene,
    tasks: search.tasks,
    fps: search.fps,
    collection_status: search.collection_status,
    collection_method: search.collection_method,
    collection_purpose: search.collection_purpose,
    collection_robot: search.collection_robot,
    offset: search.offset,
    limit: DATASET_PAGE_SIZE,
  });
  const { filters, list, panel } = query;
  const summary = filters.data;
  const pending =
    panel.data?.findings.reduce(
      (sum, entry) => sum + (entry.severity === "action_required" ? entry.diagnostics.total : 0),
      0,
    ) ?? 0;
  const issues = pending > 0 ? "目录体检（" + String(pending) + "）" : "目录体检";
  const coverage = (options: { value: string; count: number }[]) =>
    options.filter((option) => option.count > 0 && option.value !== "unlabeled").length;
  return (
    <section className="dataset-catalog">
      <div className="browser-header">
        <div>
          <Breadcrumb items={[{ title: "数据管理" }, { title: "数据集" }]} />
          <Typography.Title level={2} className="browser-page-title">
            数据集
          </Typography.Title>
          {summary && (
            <div className="browser-page-subtitle">
              当前共 {summary.total_datasets} 套数据集 · 实测总容量{" "}
              {formatBytes(summary.total_known_bytes)} · 覆盖 {coverage(summary.scenes)} 类场景、
              {coverage(summary.tasks)} 类动作任务
            </div>
          )}
        </div>
        <div className="browser-header-actions">
          <Link className="browser-action-link" to="/downloads">
            开源下载
          </Link>
          <StorageSyncEntry autoOpenFromUrl />
          <ClassificationManagementEntry />
          <CreateDatasetEntry />
        </div>
      </div>
      <div className="catalog-toolbar">
        <Segmented<"guide" | "matrix">
          aria-label="浏览视角"
          value={search.view_mode ?? "guide"}
          onChange={setMode}
          options={[
            { value: "guide", label: "分类导览" },
            { value: "matrix", label: "场景 × 任务分布表" },
          ]}
        />
        <Space>
          <Button
            aria-label="刷新"
            loading={list.isFetching || filters.isFetching || panel.isFetching}
            onClick={() => {
              void list.refetch();
              void panel.refetch();
              void filters.refetch();
            }}
          >
            刷新
          </Button>
          <Button aria-expanded={!!search.panel} onClick={togglePanel}>
            {search.panel ? "返回列表" : issues}
          </Button>
        </Space>
      </div>
      {panel.error && <DiagnosticCard failure={toFailureView(panel.error)} />}
      {panel.data?.storage_roots
        .filter((root) => root.online === false)
        .map((root) => (
          <Alert
            key={root.name}
            type="warning"
            showIcon
            title={"存储盘 " + root.name + " 离线，已跳过磁盘检查"}
            description={
              (root.reason ? OFFLINE_REASONS[root.reason] : "原因未知") +
              " · 检查时间 " +
              (root.checked_at ? formatDateTime(root.checked_at) : "未知")
            }
          />
        ))}
      {search.panel ? (
        <BrowserPanel query={query} />
      ) : (
        <>
          {summary && <ClassificationGuide options={summary} />}
          <BrowserFilters query={query} />
          {list.error && <DiagnosticCard failure={toFailureView(list.error)} />}
          {list.isPending && <p role="status">正在加载数据集</p>}
          {list.data && (
            <Card size="small">
              <DatasetListTable data={list.data} onOpen={select} onPage={setPage} />
            </Card>
          )}
        </>
      )}
      <Drawer
        open={!!search.selected}
        title="数据集详情"
        size="min(920px, 92vw)"
        onClose={close}
        destroyOnHidden
      >
        {search.selected && (
          <DatasetDetails key={search.selected} entryPath={search.selected} onClose={close} />
        )}
      </Drawer>
    </section>
  );
}
const OFFLINE_REASONS = {
  not_mounted: "未挂载",
  source_mismatch: "挂载源不符",
  timeout: "访问超时",
} as const;
