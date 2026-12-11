// 数据集页面（M1-04、M1-05）：装配共用状态与部件，在本地 A/B 双视图布局之间切换；不承担索引计算或导航层写入。
import { useEffect, type ReactElement } from "react";
import { getRouteApi, Link, useRouter } from "@tanstack/react-router";
import { Alert, Breadcrumb, Button, Card, Segmented, Typography } from "antd";
import { DATASET_PAGE_SIZE, type DatasetPanel } from "../api/datasets";
import { useDatasetBrowser, useDatasetLayout, type ActiveDatasetLayout } from "./queries";
import { BrowserFilters } from "./browserState";
import { LayoutA } from "./LayoutA";
import { LayoutB } from "./LayoutB";
import { ClassificationManagementEntry } from "./ClassificationManagement";
import { CreateDatasetEntry } from "./CreationEntries";
import { StorageSyncEntry } from "./StorageSyncDrawer";
import { rememberDatasetSearch } from "./search";
import { formatDateTime } from "../time";
import "./browser.css";

const route = getRouteApi("/datasets");

/**
 * 显示登录账号的数据集浏览页：筛选、本地 A/B 布局切换、快捷刷新及开源下载入口。
 */
export function DatasetsPage(): ReactElement {
  const search = route.useSearch();
  const navigate = route.useNavigate();
  if (search.invalidDatasetSearch)
    return (
      <section>
        <div className="browser-header">
          <div>
            <Breadcrumb items={[{ title: "数据集" }, { title: "浏览" }]} />
            <Typography.Title level={2} className="browser-page-title">
              数据集浏览
            </Typography.Title>
          </div>
          <div className="browser-header-actions">
            <Link className="browser-action-link" to="/downloads">
              开源下载
            </Link>
            <CreateDatasetEntry />
          </div>
        </div>
        <Alert
          type="error"
          showIcon
          title="数据集筛选参数不合法"
          description="当前地址栏中的筛选条件格式、取值范围或分页偏移不受支持（例如负整数 FPS 或非法列表参数），未发送数据查询请求。"
          action={
            <Button
              onClick={() => {
                void navigate({ search: {}, replace: true });
              }}
            >
              重置筛选
            </Button>
          }
        />
      </section>
    );
  return <BrowserContent />;
}

// 列表、树、面板各自保留错误，单个请求失败不能遮住其他可用内容。
// 查询放在这一层，切换布局只换排布，不丢 URL 里的筛选和选中项。
function BrowserContent(): ReactElement {
  const router = useRouter();
  const search = route.useSearch();
  useEffect(() => {
    rememberDatasetSearch(router, search);
  }, [router, search]);
  const layout = useDatasetLayout();
  const query = useDatasetBrowser(
    {
      q: search.q,
      robot_model: search.robot_model,
      storage_root: search.storage_root,
      data_origin: search.data_origin,
      scene: search.scene,
      collection_status: search.collection_status,
      collection_method: search.collection_method,
      collection_purpose: search.collection_purpose,
      collection_robot: search.collection_robot,
      tasks: search.tasks,
      fps: search.fps,
      offset: search.offset,
      entry_path: search.entry_path,
      limit: DATASET_PAGE_SIZE,
    },
    layout.layout,
  );
  const isRefreshing =
    (layout.layout === "A" && query.list.isFetching) ||
    query.trees.isFetching ||
    query.panel.isFetching;
  const layoutSwitcher = (
    <Segmented<ActiveDatasetLayout>
      aria-label="布局切换"
      name="dataset-layout"
      value={layout.layout}
      onChange={layout.choose}
      options={[
        { value: "A", label: "分栏树表" },
        { value: "B", label: "目录大表" },
      ]}
    />
  );
  const refreshButton = (
    <Button
      aria-label="刷新"
      loading={isRefreshing}
      onClick={() => {
        if (layout.layout === "A") void query.list.refetch();
        void query.trees.refetch();
        void query.panel.refetch();
        void query.filters.refetch();
      }}
    >
      刷新
    </Button>
  );
  return (
    <section>
      <div className="browser-header">
        <div>
          <Breadcrumb items={[{ title: "数据集" }, { title: "浏览" }]} />
          <Typography.Title level={2} className="browser-page-title">
            数据集浏览
          </Typography.Title>
          <div className="browser-page-subtitle">
            按格式、任务与场景浏览数据集，支持多维筛选、批量分类与详情核验
          </div>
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
      {query.panel.data && <StorageWarnings roots={query.panel.data.storage_roots} />}
      <Card className="browser-filter-card">
        <BrowserFilters query={query} />
      </Card>
      {layout.layout === "B" ? (
        <LayoutB query={query} layoutSwitcher={layoutSwitcher} refreshButton={refreshButton} />
      ) : (
        <LayoutA query={query} layoutSwitcher={layoutSwitcher} refreshButton={refreshButton} />
      )}
    </section>
  );
}

const OFFLINE_REASONS = {
  not_mounted: "未挂载",
  source_mismatch: "挂载源不符",
  timeout: "访问超时",
} as const;

function StorageWarnings({ roots }: { roots: DatasetPanel["storage_roots"] }): ReactElement {
  return (
    <>
      {roots
        .filter((root) => root.online === false)
        .map((root) => (
          <Alert
            key={root.name}
            type="warning"
            showIcon
            title={`存储根 ${root.name} 离线：${root.reason ? OFFLINE_REASONS[root.reason] : "原因未知"}；其下磁盘检查已跳过`}
            description={`检查时间：${root.checked_at ? formatDateTime(root.checked_at) : "未知"}`}
          />
        ))}
    </>
  );
}
