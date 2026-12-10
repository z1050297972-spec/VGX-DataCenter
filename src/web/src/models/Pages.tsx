// 模型架构准入与权重仓库主页面（/models）：通过 URL query `tab` 在架构与规则、数据准入矩阵、权重仓库三页签间切换。
import "./models.css";
import type { ReactElement } from "react";
import { getRouteApi } from "@tanstack/react-router";
import { Breadcrumb, Card, Tabs, Typography } from "antd";
import { ArchitectureTab } from "./ArchitectureTab";
import { AdmissionTab } from "./AdmissionTab";
import { WeightsTab } from "./WeightsTab";
import type { ModelsTabKey } from "./search";

const route = getRouteApi("/models");

/** `/models` 顶层页面组件。 */
export function ModelsPage(): ReactElement {
  const search = route.useSearch();
  const navigate = route.useNavigate();
  const activeTab: ModelsTabKey = search.tab ?? "architectures";

  function handleTabChange(nextKey: string): void {
    const tab: ModelsTabKey =
      nextKey === "admission" ? "admission" : nextKey === "weights" ? "weights" : "architectures";
    void navigate({
      search: search.archId !== undefined ? { tab, archId: search.archId } : { tab },
    });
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
              统一管理模型架构规则、数据集准入核验与权重目录台账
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
            { key: "admission", label: "数据准入矩阵" },
            { key: "weights", label: "权重仓库" },
          ]}
        />
      </Card>

      {activeTab === "architectures" && <ArchitectureTab />}
      {activeTab === "admission" && (
        <AdmissionTab initialArchId={search.archId} onArchIdChange={handleArchIdChange} />
      )}
      {activeTab === "weights" && (
        <WeightsTab initialArchId={search.archId} onArchIdChange={handleArchIdChange} />
      )}
    </section>
  );
}
