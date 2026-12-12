import "./navigation.css";
// 导航层恢复失败：所有页面顶部的提示，以及列出对不上项、供管理员确认的独立页面（M1-07）。
// 独立成页而不放进作业页：标记是全局事实，可跨多个作业；提示的链接直接到这里。
import type { ReactElement } from "react";
import { Alert, Breadcrumb, Button, Card, Modal, Table, Typography } from "antd";
import { Link } from "@tanstack/react-router";
import { useCurrentAccount } from "../accounts/runtime";
import { DiagnosticCard } from "../DiagnosticCard";
import { toFailureView } from "../api/problems";
import type { MismatchItem, RecoveryBlock } from "../api/navigation";
import { formatDateTime } from "../time";
import { useAcknowledgeRecoveryBlock, useRecoveryBlock } from "./queries";

/**
 * 列出对不上的项，管理员可确认放行。
 * @returns /navigation/recovery 页面：设置时间、涉及作业、样例数与总数、表格；管理员有“已处理，放行写操作”按钮，点击后二次确认；成员不显示按钮。
 * @throws 无；请求失败用 DiagnosticCard，确认失败保留标记并显示诊断。
 * @sideEffects 确认时一次 POST，成功后标记缓存置空。
 * @timeSemantics 约每秒轮询；时间用 formatDateTime 显示本地时间；确认请求不重试。
 */
export function NavigationRecoveryPage(): ReactElement {
  const query = useRecoveryBlock();
  if (query.isError) return <DiagnosticCard failure={toFailureView(query.error)} />;
  if (!query.data) return <Typography.Text>正在读取…</Typography.Text>;
  return (
    <section className="navigation-page">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "导航层" }, { title: "恢复" }]} />
        <Typography.Title level={2} className="app-page-title">
          {query.data.blocked ? "目录写入已暂停" : "目录恢复状态"}
        </Typography.Title>
      </header>
      {query.data.blocked ? (
        <BlockDetails block={query.data} />
      ) : (
        <Card>
          <Alert type="success" title="目录可以正常写入" />
        </Card>
      )}
    </section>
  );
}

function BlockSummary({ block }: { block: RecoveryBlock }): ReactElement {
  const shown = block.items?.length ?? 0;
  const total = block.total_items ?? 0;
  return (
    <div className="navigation-summary-bar">
      <Typography.Paragraph>
        设置时间：
        {block.set_at ? (
          <time dateTime={block.set_at}>{formatDateTime(block.set_at)}</time>
        ) : (
          "未知"
        )}
        ；涉及作业：
        {(block.job_ids ?? []).map((id) => (
          <span key={id}>
            <Link to="/jobs/$jobId" params={{ jobId: id }}>
              #{id}
            </Link>{" "}
          </span>
        ))}
        ；不一致的记录共 {total} 项{shown < total ? `，仅显示前 ${String(shown)} 项` : ""}
      </Typography.Paragraph>
    </div>
  );
}

function BlockDetails({ block }: { block: RecoveryBlock }): ReactElement {
  const account = useCurrentAccount();
  const acknowledge = useAcknowledgeRecoveryBlock();
  const [modal, holder] = Modal.useModal();
  function confirm(): void {
    modal.confirm({
      title: "确认已处理并恢复写入",
      content:
        "请先核对并修复下方列出的路径。确认后，系统会归档写入记录，并在操作日志中保留本次确认。",
      okText: "确认放行",
      cancelText: "取消",
      onOk: () => acknowledge.mutateAsync().catch(() => undefined),
    });
  }
  return (
    <>
      {holder}
      <Card>
        <BlockSummary block={block} />
        <Table<MismatchItem>
          rowKey={(row) => `${row.job_id}:${String(row.step_index)}:${row.path}`}
          pagination={false}
          scroll={{ x: "max-content" }}
          dataSource={[...(block.items ?? [])]}
          columns={[
            { title: "作业", dataIndex: "job_id", width: 110, ellipsis: true },
            { title: "路径", dataIndex: "path", width: 360, ellipsis: true },
            { title: "修改前状态", dataIndex: "expected_before", width: 220, ellipsis: true },
            { title: "修改后状态", dataIndex: "expected_after", width: 220, ellipsis: true },
            { title: "当前磁盘状态", dataIndex: "actual", width: 220, ellipsis: true },
          ]}
        />
        <div className="navigation-footer">
          {account.data?.role === "administrator" ? (
            <Button
              type="primary"
              danger
              aria-label="已处理，放行写操作"
              loading={acknowledge.isPending}
              onClick={confirm}
              className="navigation-action"
            >
              已处理，放行写操作
            </Button>
          ) : (
            <Typography.Paragraph type="secondary" className="navigation-action">
              需要管理员处理后才能放行。
            </Typography.Paragraph>
          )}
        </div>
      </Card>
      {acknowledge.isError && <DiagnosticCard failure={toFailureView(acknowledge.error)} />}
    </>
  );
}
