import "./scheduling.css";
// 只读调度页面；沿用 Ant Design/DiagnosticCard，展示只读数据库快照。
import { Typography, Table, Alert, Breadcrumb, Card, Collapse, Descriptions } from "antd";
import { Link } from "@tanstack/react-router";
import { useScheduling } from "./queries";
import { DiagnosticCard, DiagnosticEntries } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import { JOB_OUTCOME_LABELS, JOB_STATE_LABELS } from "../jobs/progress";
import type { Scheduling } from "../api/scheduling";
import type { ReactElement } from "react";
import { formatDateTime } from "../time";

/**
 * 显示所有登录账号可见的只读调度页。
 * @returns /scheduling 的单一只读页面：每类上限和运行数、每张卡的可用/移出/未知状态、移出诊断及作业链接、写锁持有者、每日下次时刻及上次结果；空闲/从未提交有独立提示。页头及资源区附说明，定时作业用途直接显示接口的规则说明。
 * @throws 无；请求失败用 DiagnosticCard，不把故障伪装为资源空闲。
 * @sideEffects 调用 useScheduling，同时显示资源与每日计划，不添加页签或 URL 参数；不提供资源/并发配置修改操作。登录菜单增加“调度”入口，普通成员同样可见。
 * @timeSemantics 每秒轮询，离页停止；服务端 UTC 仅显示时转浏览器本地。worker 离线时注明“最后已保存状态”，到期而未提交显示等待 worker，不伪造下一天。
 */
export function SchedulingPage(): ReactElement {
  const query = useScheduling();
  if (query.isError) return <DiagnosticCard failure={toFailureView(query.error)} />;
  if (!query.data) return <Typography.Text>正在读取调度…</Typography.Text>;
  const data = query.data;
  return (
    <section className="scheduling-page">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "作业" }, { title: "调度" }]} />
        <Typography.Title level={2} className="app-page-title">
          调度
        </Typography.Title>
        <Typography.Text type="secondary">查看正在运行的作业、资源占用和定时任务。</Typography.Text>
      </header>
      {!data.worker_online && <Alert type="warning" title="后台服务离线，以下为上次保存的状态" />}
      <Card title="并发上限与运行中">
        <Table<Scheduling["types"][number]>
          scroll={{ x: "max-content" }}
          rowKey="type_name"
          pagination={false}
          dataSource={data.types}
          columns={[
            { title: "作业类型", dataIndex: "display_name" },
            { title: "并发上限", dataIndex: "concurrency", align: "right" },
            { title: "正在运行", dataIndex: "running_count", align: "right" },
          ]}
        />
      </Card>
      <div className="scheduling-resource-grid">
        <Card className="scheduling-resource-card">
          <section aria-label="GPU 名额">
            <Typography.Title level={3} className="scheduling-section-title">
              GPU 名额
            </Typography.Title>
            <div className="scheduling-slot-list">
              {data.gpus.length === 0 && (
                <div className="scheduling-slot-tile">
                  <Typography.Text type="secondary">平台未配置 GPU</Typography.Text>
                </div>
              )}
              {data.gpus.map((card) => (
                <div key={card.gpu_index} className="scheduling-slot-tile">
                  <div>
                    <Typography.Text strong>GPU {card.gpu_index}：</Typography.Text>
                    {card.availability === "excluded" ? (
                      <Typography.Text>已移出名额池</Typography.Text>
                    ) : card.job_id ? (
                      <Link to="/jobs/$jobId" params={{ jobId: card.job_id }}>
                        #{card.job_id}
                      </Link>
                    ) : (
                      <Typography.Text>
                        {card.availability === "available" ? "空闲" : "尚未核对"}
                      </Typography.Text>
                    )}
                  </div>
                  {card.availability === "excluded" && (
                    <>
                      <div>修复后请重启后台服务，再次检查</div>
                      {card.checked_at && (
                        <div>
                          核对时间：
                          <time dateTime={card.checked_at}>{formatDateTime(card.checked_at)}</time>
                        </div>
                      )}
                      <DiagnosticEntries diagnostics={card.diagnostics} />
                    </>
                  )}
                </div>
              ))}
            </div>
          </section>
        </Card>
        <Card className="scheduling-resource-card">
          <section aria-label="目录写入保护锁">
            <Typography.Title level={3} className="scheduling-section-title">
              目录写入保护锁
            </Typography.Title>
            <div className="scheduling-slot-tile">
              {data.navigation_job_id ? (
                <Link to="/jobs/$jobId" params={{ jobId: data.navigation_job_id }}>
                  #{data.navigation_job_id}
                </Link>
              ) : (
                "无人持有"
              )}
            </div>
          </section>
        </Card>
      </div>
      <Card>
        <section aria-label="定时作业">
          <Typography.Title level={3} className="scheduling-section-title">
            定时作业
          </Typography.Title>
          <Table<Scheduling["schedules"][number]>
            scroll={{ x: "max-content" }}
            rowKey="name"
            pagination={false}
            dataSource={data.schedules}
            columns={[
              { title: "名称", dataIndex: "name" },
              { title: "做什么", dataIndex: "description" },
              {
                title: "下次运行",
                render: (_value: unknown, item) => (
                  <>
                    <time dateTime={item.next_run_at}>{formatDateTime(item.next_run_at)}</time>
                    {Date.parse(item.next_run_at) <= Date.parse(data.checked_at) && (
                      <div>已到执行时间，等待后台服务</div>
                    )}
                  </>
                ),
              },
              {
                title: "上次作业",
                render: (_value: unknown, item) =>
                  item.last_job_id ? (
                    <Link to="/jobs/$jobId" params={{ jobId: item.last_job_id }}>
                      #{item.last_job_id}
                    </Link>
                  ) : (
                    "从未提交"
                  ),
              },
              {
                title: "上次结果",
                render: (_value: unknown, item) =>
                  item.last_outcome
                    ? JOB_OUTCOME_LABELS[item.last_outcome]
                    : item.last_state && item.last_state !== "completed"
                      ? JOB_STATE_LABELS[item.last_state]
                      : "—",
              },
            ]}
          />
        </section>
      </Card>
      <Collapse
        items={[
          {
            key: "guide",
            label: "查看调度与资源说明",
            children: (
              <Descriptions
                column={1}
                size="small"
                items={[
                  {
                    key: "overview",
                    label: "页面用途",
                    children:
                      "作业排队时，可在这里查看正在运行的作业、可用资源和定时任务的执行情况。",
                  },
                  {
                    key: "gpu",
                    label: "GPU 名额",
                    children:
                      "后台服务启动后会逐一检查 GPU。未通过检查的 GPU 会显示停用原因。需要 GPU 的作业会等待可用的设备。",
                  },
                  {
                    key: "lock",
                    label: "目录写入保护锁",
                    children:
                      '同一时间只能有一个作业修改数据集目录（建链、改字段、修改存放路径）。作业显示"等待目录写入保护锁"时，可在此查看当前持锁作业。',
                  },
                  {
                    key: "schedule",
                    label: "定时作业",
                    children:
                      '后台服务每天自动提交的作业，提交人显示为"系统"；错过时刻会在下次启动时补跑一次。',
                  },
                ]}
              />
            ),
          },
        ]}
      />
    </section>
  );
}
