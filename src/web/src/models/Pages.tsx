// 模型架构准入与权重仓库主页面（/models）：通过 URL query `tab` 在架构与规则、数据集检查、权重仓库三页签间切换。
import "./models.css";
import { useRef, type ReactElement } from "react";
import { getRouteApi } from "@tanstack/react-router";
import { Breadcrumb, Card, Tabs, Typography } from "antd";
import { ArchitectureTab } from "./ArchitectureTab";
import { AdmissionTab } from "./AdmissionTab";
import { WeightsTab } from "./WeightsTab";
import type { ModelsSearch, ModelsTabKey } from "./search";

const route = getRouteApi("/models");

/** `/models` 顶层页面组件。 */
export function ModelsPage(): ReactElement {
  const search = route.useSearch();
  const navigate = route.useNavigate();
  const activeTab: ModelsTabKey = search.tab ?? "architectures";

  // 各页签独立记住筛选和正在跟踪的作业，切回检查页时可继续查看进度。
  const tabs = useRef<Partial<Record<ModelsTabKey, ModelsSearch>>>({});

  function handleTabChange(nextKey: string): void {
    const tab: ModelsTabKey =
      nextKey === "admission" ? "admission" : nextKey === "weights" ? "weights" : "architectures";
    tabs.current[activeTab] = search;
    void navigate({ search: { ...tabs.current[tab], tab } });
  }

  function handleArchIdChange(nextArchId: number | undefined): void {
    void navigate({
      search:
        nextArchId !== undefined ? { tab: activeTab, archId: nextArchId } : { tab: activeTab },
      replace: true,
    });
  }

  return (
    <section className="models-page">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "模型与权重" }]} />
        <div className="models-page-head">
          <div>
            <Typography.Title level={2} className="app-page-title">
              模型与权重
            </Typography.Title>
            <div className="models-page-subtitle">
              统一管理模型架构规则、数据集检查与权重目录台账
            </div>
          </div>
        </div>
      </header>

      <Card size="small" className="models-tabs-card">
        <Tabs
          className="models-tabs"
          activeKey={activeTab}
          onChange={handleTabChange}
          items={[
            { key: "architectures", label: "架构与规则" },
            { key: "admission", label: "数据集检查" },
            { key: "weights", label: "权重仓库" },
          ]}
        />
      </Card>

      {activeTab === "architectures" && <ArchitectureTab />}
      {activeTab === "admission" && <AdmissionTab />}
      {activeTab === "weights" && (
        <WeightsTab initialArchId={search.archId} onArchIdChange={handleArchIdChange} />
      )}
    </section>
  );
}
