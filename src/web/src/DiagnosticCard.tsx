import "./diagnostic.css";
// 统一诊断展示组件：常见输入/冲突错误以简洁 Alert 直出人话结论并折叠技术详情，程序缺陷保留按需详情加载器。
import type { ReactElement } from "react";
import { Alert, Button, Card, Collapse } from "antd";
import { useEffect, useState } from "react";
import type { components } from "./api/schema";
import type { ProblemResponse, RequestFailureView } from "./api/problems";

// 类别中文名与后端 DiagnosticCategory 的显示约定一致，统一用于诊断标题。
const CATEGORY_LABELS: Record<ProblemResponse["category"], string> = {
  input: "输入或数据问题",
  conflict: "冲突",
  external: "外部失败",
  defect: "程序缺陷",
};

/** 详情加载上限（毫秒），避免展开程序缺陷后永久等待。 */
export const ERROR_DETAILS_TIMEOUT_MS = 5000;

export interface DiagnosticCardProps {
  /** 已归一化的请求失败。 */
  failure: RequestFailureView;
  /** 可选的程序缺陷完整报错加载器，仅用户首次展开时调用。 */
  loadDetails?: (errorId: ProblemResponse["error_id"], signal: AbortSignal) => Promise<string>;
}

export function DiagnosticCard(props: DiagnosticCardProps): ReactElement {
  if (props.failure.kind === "unavailable") {
    return (
      <Alert
        className="diagnostic-alert"
        type="error"
        showIcon
        title={props.failure.message}
        description={
          props.failure.errorId ? (
            <div className="diagnostic-error-id">错误编号：{props.failure.errorId}</div>
          ) : undefined
        }
      />
    );
  }
  const problem = props.failure.problem;
  const retryAfterSeconds = props.failure.retryAfterSeconds;
  if (problem.category === "defect") {
    return <DefectCard key={problem.error_id} problem={problem} loadDetails={props.loadDetails} />;
  }
  if (problem.category === "input" || problem.category === "conflict") {
    return <FriendlyProblemAlert problem={problem} retryAfterSeconds={retryAfterSeconds} />;
  }
  const retryNotice =
    retryAfterSeconds !== undefined ? (
      <div className="diagnostic-retry-after">请等待 {String(retryAfterSeconds)} 秒后重试</div>
    ) : null;
  if (!problem.diagnostics.length) {
    return (
      <Alert
        className="diagnostic-alert"
        type="error"
        showIcon
        title={problem.detail}
        description={
          retryNotice ? (
            <div className="diagnostic-friendly-body">
              {retryNotice}
              <div className="diagnostic-error-id">错误编号：{problem.error_id}</div>
            </div>
          ) : (
            <div className="diagnostic-error-id">错误编号：{problem.error_id}</div>
          )
        }
      />
    );
  }
  return (
    <Alert
      className="diagnostic-alert"
      type="error"
      showIcon
      title={problem.detail}
      description={
        <div className="diagnostic-friendly-body">
          {retryNotice}
          <DiagnosticEntries diagnostics={problem.diagnostics} />
          <div className="diagnostic-error-id">错误编号：{problem.error_id}</div>
        </div>
      }
    />
  );
}

// 常见 4xx / 409 错误直出人话结论（actual 与 next_step），机器排障字段折叠进“查看技术详情”。
function FriendlyProblemAlert({
  problem,
  retryAfterSeconds,
}: {
  problem: ProblemResponse;
  retryAfterSeconds?: number;
}): ReactElement {
  const onlyWarnings =
    problem.diagnostics.length > 0 && problem.diagnostics.every((item) => item.level === "warning");
  const alertType = problem.category === "conflict" || onlyWarnings ? "warning" : "error";
  const retryNotice =
    retryAfterSeconds !== undefined ? (
      <div className="diagnostic-retry-after">请等待 {String(retryAfterSeconds)} 秒后重试</div>
    ) : null;
  if (!problem.diagnostics.length) {
    return (
      <Alert
        className="diagnostic-alert"
        type={alertType}
        showIcon
        title={problem.detail}
        description={
          retryNotice ? (
            <div className="diagnostic-friendly-body">
              {retryNotice}
              <div className="diagnostic-error-id">错误编号：{problem.error_id}</div>
            </div>
          ) : (
            <div className="diagnostic-error-id">错误编号：{problem.error_id}</div>
          )
        }
      />
    );
  }
  const first = problem.diagnostics[0];
  const isSingle = problem.diagnostics.length === 1 && first !== undefined;
  return (
    <Alert
      className="diagnostic-alert"
      type={alertType}
      showIcon
      title={isSingle ? first.actual : problem.detail}
      description={
        <div className="diagnostic-friendly-body">
          {retryNotice}
          {isSingle ? (
            <div className="diagnostic-next-step">{first.next_step}</div>
          ) : (
            <ul className="diagnostic-summary-list">
              {problem.diagnostics.map((item, index) => (
                <li key={index}>
                  <span className="diagnostic-summary-actual">{item.actual}</span>
                  {" — "}
                  <span className="diagnostic-next-step">{item.next_step}</span>
                </li>
              ))}
            </ul>
          )}
          <Collapse
            ghost
            size="small"
            className="diagnostic-details-collapse"
            items={[
              {
                key: "technical-details",
                label: "查看技术详情",
                children: <DiagnosticEntries diagnostics={problem.diagnostics} />,
              },
            ]}
          />
          <div className="diagnostic-error-id">错误编号：{problem.error_id}</div>
        </div>
      }
    />
  );
}

function DefectCard({
  problem,
  loadDetails,
}: {
  problem: ProblemResponse;
  loadDetails?: DiagnosticCardProps["loadDetails"];
}): ReactElement {
  const [previousLoader, setPreviousLoader] = useState(() => loadDetails);
  const [open, setOpen] = useState(false);
  const [requested, setRequested] = useState(false);
  const [details, setDetails] = useState("正在加载完整报错…");
  // 同编号更换加载器也视为新详情来源，先在渲染阶段复位，避免旧内容闪现。
  if (previousLoader !== loadDetails) {
    setPreviousLoader(() => loadDetails);
    setOpen(false);
    setRequested(false);
    setDetails("正在加载完整报错…");
  }
  useEffect(() => {
    if (!requested || !loadDetails) return;
    const controller = new AbortController();
    let active = true;
    const timer = setTimeout(() => {
      active = false;
      controller.abort();
      setDetails("完整报错暂不可用，请按编号查询运行日志。");
    }, ERROR_DETAILS_TIMEOUT_MS);
    void Promise.resolve()
      .then(() => loadDetails(problem.error_id, controller.signal))
      .then((value) => {
        if (active) setDetails(value);
      })
      .catch(() => {
        if (active) setDetails("完整报错暂不可用，请按编号查询运行日志。");
      })
      .finally(() => {
        clearTimeout(timer);
      });
    return () => {
      active = false;
      controller.abort();
      clearTimeout(timer);
    };
  }, [requested, loadDetails, problem.error_id]);
  return (
    <Alert
      className="diagnostic-alert"
      type="error"
      showIcon
      title={problem.detail}
      description={
        <div className="diagnostic-friendly-body">
          <div className="diagnostic-defect-actions">
            <Button
              size="small"
              onClick={() => {
                setOpen(!open);
                if (!requested && loadDetails) setRequested(true);
              }}
            >
              完整报错
            </Button>
            <span className="diagnostic-error-id">错误编号：{problem.error_id}</span>
          </div>
          {open && (
            <pre className="diagnostic-defect-report">
              {loadDetails ? details : "请按错误编号在运行日志中查询完整报错。"}
            </pre>
          )}
        </div>
      }
    />
  );
}

interface DiagnosticEntriesProps {
  /** 已校验的统一诊断样例，全部字段沿用生成类型；原始总数由外层单独显示。 */
  diagnostics: ProblemResponse["diagnostics"];
}

/** 共用请求与作业的五段诊断展示，不为作业伪造 HTTP 错误编号。 */
export function DiagnosticEntries(props: DiagnosticEntriesProps): ReactElement {
  return (
    <div className="diagnostic-entries">
      {props.diagnostics.map((d, index) => {
        const debugEntries = d.objects.filter(
          (item) => item.key === "stderr_tail" || item.key === "stderr",
        );
        const summaryObjects = debugEntries.length
          ? d.objects.filter((item) => item.key !== "stderr_tail" && item.key !== "stderr")
          : d.objects;
        return (
          <Card key={index} size="small" className="diagnostic-entry-card">
            <div className="diagnostic-entry-meta">
              {d.level === "error" ? "错误" : "警告"} · {CATEGORY_LABELS[d.category]} · {d.stage} ·
              来源：{d.source}
            </div>
            <div className="diagnostic-fields">
              <div className="diagnostic-field-actual">
                实际：{d.actual}
                {d.expected != null ? "；期望：" + d.expected : ""}
              </div>
              <div className="diagnostic-field-action">检查：{d.next_step}</div>
              <div className="diagnostic-field-secondary">后果：{d.consequence}</div>
              <div className="diagnostic-field-secondary">
                对象：
                {summaryObjects.map((item) => item.key + "=" + item.value).join(" ") || "全局"}
              </div>
              <div className="diagnostic-field-secondary">规则：{d.rule}</div>
            </div>
            {debugEntries.map((item) => (
              <div key={item.key} className="diagnostic-debug-block">
                <div className="diagnostic-field-secondary">工具错误输出（{item.key}）：</div>
                <pre className="diagnostic-defect-report">{item.value}</pre>
              </div>
            ))}
            {!!d.error_chain.length && (
              <Collapse
                ghost
                size="small"
                items={[
                  {
                    key: "chain",
                    label: `错误链（${String(d.error_chain.length)} 层）`,
                    children: (
                      <ol className="diagnostic-error-chain">
                        {d.error_chain.map((layer, i) => (
                          <li key={i}>{layer}</li>
                        ))}
                      </ol>
                    ),
                  },
                ]}
              />
            )}
          </Card>
        );
      })}
    </div>
  );
}

interface JobDiagnosticCardProps {
  /** 永久作业编号及诊断聚合，沿用生成的作业响应类型；不要求 HTTP 错误编号。 */
  job: Pick<components["schemas"]["JobResponse"], "job_id" | "diagnostics">;
}

/** 展示作业聚合诊断，共用请求诊断的五段渲染并隔离程序缺陷细节。 */
export function JobDiagnosticCard(props: JobDiagnosticCardProps): ReactElement {
  return (
    <>
      {props.job.diagnostics.map((group) => (
        <section className="diagnostic-group" key={JSON.stringify([group.source, group.rule])}>
          <div className="diagnostic-group-title">
            {group.rule} · 共 {group.total} 条（展示 {group.samples.length} 条）
          </div>
          {group.samples.some((item) => item.category === "defect") && (
            <Alert
              className="diagnostic-alert"
              type="error"
              showIcon
              title="作业发生程序缺陷，请按作业编号查看日志。"
              description={<div className="diagnostic-error-id">作业编号：{props.job.job_id}</div>}
            />
          )}
          <DiagnosticEntries
            diagnostics={group.samples.filter((item) => item.category !== "defect")}
          />
        </section>
      ))}
    </>
  );
}
