// M1-08 创建预览与确认部件；只展示保存的计划投影，不在前端重算差异或编号。
import type { ReactElement } from "react";
import { Alert, Button, Card, Collapse, Flex, Typography } from "antd";
import { Link } from "@tanstack/react-router";
import { formatDateTime } from "../time";
import { DiagnosticCard } from "../DiagnosticCard";
import type { CreationPreview } from "../api/datasetCreation";
import type { RequestFailureView } from "../api/problems";

/** 预览审阅组件输入。 */
export interface CreationReviewProps {
  /** 成功预览，report.creation 必须非空；缺失时不允许确认。 */
  preview: CreationPreview;
  /** 写入提交请求在途时为 true，防止重复点击。 */
  pending: boolean;
  /** 本预览已经成功提交时为 true；仅禁用再次确认，仍可修改参数开始新预览。 */
  submitted: boolean;
  /** 用户看过差异后打开确认流程，先刷新同数据集排队提醒。 */
  onConfirm: () => void;
  /** 返回表单编辑并使本预览确认资格失效。 */
  onEdit: () => void;
}

/**
 * 展示将写文件、链接、数据块、根变化及按格式入口，并请求明确确认。
 * @param props - 保存的预览、pending 和确认/编辑回调。
 * @returns 操作、预计编号、参数、完整差异路径、检查范围及 notices；noop 明确显示已经是这样了。
 * @throws 无；不合约预览禁用确认并由页面给出诊断。
 * @sideEffects 仅发出 onConfirm/onEdit；不把文件正文放入页面，不运行写入作业。
 * @timeSemantics created_at 使用 formatDateTime 显示浏览器本地时区；确认中的按钮禁用。
 */
export function CreationReview(props: CreationReviewProps): ReactElement {
  const details = props.preview.report.creation;
  if (!details) return <Alert type="error" title="预览缺少创建差异，请重新预览" />;
  return (
    <section className="creation-review" aria-label="预览差异">
      <Typography.Title level={3}>预览差异</Typography.Title>
      <div className="creation-review-meta">
        <p>
          数据集：{props.preview.dataset_name}（{props.preview.dataset_id}）
        </p>
        <p>
          预览时间：
          <time dateTime={props.preview.created_at}>
            {formatDateTime(props.preview.created_at)}
          </time>
        </p>
        <p>
          格式：{details.resolved_format ?? "未重新检查"}；版本：
          {details.resolved_version ?? "null"}
          ；来源：
          {details.metadata_source === "meta_info"
            ? "meta/info.json"
            : details.metadata_source === "selected_format"
              ? "用户选择（缺少 meta/info.json）"
              : "已有同目标链接，未读取元信息"}
        </p>
      </div>
      {details.noop && <Alert type="success" title="已经是这样了，本次不会写入" />}
      <div className="creation-review-grid">
        <PathList title="新增或更新的文件" items={details.file_paths} />
        <PathList title="新增目录" items={details.directory_paths} />
        <PathList title="生成的格式入口" items={details.format_entry_paths} />
        <PathList title="本次勾选的格式入口" items={details.selected_format_entry_paths} />
        <PathList title="dataset_roots 新增" items={details.dataset_roots_added} />
        <PathList
          title="新增链接"
          items={details.links.map((item) => `${item.path} → ${item.target_path}`)}
        />
      </div>
      <Collapse
        items={[
          {
            key: "sources",
            label: `新增数据块（${String(details.sources_added.length)} 个）`,
            children: (
              <div className="creation-scroll" aria-label="新增数据块">
                <pre>{JSON.stringify(details.sources_added, null, 2)}</pre>
              </div>
            ),
          },
        ]}
      />
      <Card title="检查范围">
        {props.preview.report.checks.map((item) => (
          <p key={item.name}>
            {item.name}：
            {item.scope === "full" ? "全量" : item.scope === "sampled" ? "抽样" : "执行后检查"}；
            {item.detail}
          </p>
        ))}
      </Card>
      {props.preview.report.notices.map((notice, index) => (
        <Alert key={`${notice.code}:${String(index)}`} type="info" title={notice.message} />
      ))}
      {props.preview.queued_jobs.length > 0 && (
        <Alert
          type="warning"
          showIcon
          title="当前有相关作业在队列中，提交后将按顺序排队执行"
          description={
            <Flex gap="small" wrap>
              {props.preview.queued_jobs.map((item) => (
                <Link key={item.job_id} to="/jobs/$jobId" params={{ jobId: item.job_id }}>
                  作业 #{item.job_id}
                </Link>
              ))}
            </Flex>
          }
        />
      )}
      <div className="creation-actions">
        <Button aria-label="修改参数" disabled={props.pending} onClick={props.onEdit}>
          修改参数
        </Button>
        <Button
          type="primary"
          aria-label="确认写入"
          loading={props.pending}
          disabled={props.pending || props.submitted}
          onClick={props.onConfirm}
        >
          确认写入
        </Button>
      </div>
    </section>
  );
}

/** 冲突反馈不复制服务端诊断协议。 */
export interface CreationConflictProps {
  /** HTTP 或写作业中的统一冲突诊断，包含对象、实际、期望及下一步。 */
  failure: RequestFailureView;
  /** 丢弃旧预览确认资格，回到当前参数重新预览。 */
  onPreviewAgain: () => void;
}

/**
 * 显示预览后导航状态变化的差异与重新预览入口。
 * @param props - 服务端冲突诊断和回到预览的回调。
 * @returns 复用 DiagnosticCard 的差异展示，提示本次冲突一行未写。
 * @throws 无。
 * @sideEffects 点击后触发 onPreviewAgain，不自动重提旧计划。
 * @timeSemantics 冲突是写锁内复核结果；重新预览生成新的状态与编号观察。
 */
export function CreationConflict(props: CreationConflictProps): ReactElement {
  return (
    <section aria-label="创建冲突">
      <DiagnosticCard failure={props.failure} />
      <Button aria-label="冲突后重新预览" onClick={props.onPreviewAgain}>
        重新预览
      </Button>
    </section>
  );
}

function PathList({ title, items }: { title: string; items: string[] }): ReactElement {
  return (
    <Card title={title}>
      {items.length ? (
        <ul className="creation-paths">
          {items.map((item, index) => (
            <li key={`${item}:${String(index)}`}>{item}</li>
          ))}
        </ul>
      ) : (
        <p>无</p>
      )}
    </Card>
  );
}
