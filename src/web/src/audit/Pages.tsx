import "./audit.css";
// 管理员日志页面契约（07）：antd 只读表格、TanStack Router 类型化 search 和 Query 数据状态。
// 历史名字和明细只做安全文本展示，页面不提供修改单条记录的入口。
import { useRef, useState, type ReactElement } from "react";
import {
  Alert,
  AutoComplete,
  Breadcrumb,
  Button,
  Card,
  Col,
  Flex,
  Form,
  Input,
  Popover,
  Row,
  Select,
  Table,
  Typography,
} from "antd";
import { getRouteApi } from "@tanstack/react-router";
import type { TableColumnsType } from "antd";
import type { OperationLogPage, LoginLogPage, OperationSearch, LoginSearch } from "../api/audit";
import { AUDIT_MIN_RETENTION_DAYS, AUDIT_MAX_RETENTION_DAYS, AUDIT_PAGE_LIMIT } from "../api/audit";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import {
  useAuditAccountOptions,
  useOperationLogs,
  useLoginLogs,
  useAuditRetention,
  useSetAuditRetention,
} from "./queries";
import {
  OPERATION_LABELS,
  OPERATION_RESULTS,
  LOGIN_KINDS,
  LOGIN_RESULTS,
  validateOperationSearch,
  validateLoginSearch,
} from "./search";
import { formatDateTime, withLocalOffset } from "../time";

const operationRoute = getRouteApi("/audit/operations");
const loginRoute = getRouteApi("/audit/logins");

/**
 * 显示管理员操作日志、筛选和共同保留期设置。
 * @returns antd 的倒序只读表格、类型化时间/操作人账号/对象账号/操作/结果筛选、游标翻页和 7-365 天设置表单；无单条编辑/删除入口。actor/target.deleted 显示“名字（已删除）”，不按同名新账号改写旧记录；空来源显示“未知”，运维显示“运维”。
 * @throws 无；查询/保存失败用 DiagnosticCard，服务端文字作为文本渲染。
 * @sideEffects 通过 getRouteApi("/audit/operations").useSearch 与 useNavigate 的 typed search 管理筛选；“操作人”绑定 account_id，“对象账号”绑定 target_account_id，可独立清空并同时取交集；改任一筛选清 cursor，翻页用 next_cursor。用 useOperationLogs/useAuditRetention/useSetAuditRetention，来源为既有账号感知客户端；成员不加载日志或设置，管理员菜单才有入口。
 * @timeSemantics 显示时转浏览器本地时间，提交时带偏移并转 UTC；缓存立即过期、离页释放、窗口聚焦重查；请求上限 10 秒、无轮询或自动重试，迟到结果不覆盖新筛选。
 */
export function OperationLogsPage(): ReactElement {
  const search = operationRoute.useSearch();
  const navigate = operationRoute.useNavigate();
  if (search.invalidAuditSearch)
    return (
      <InvalidFilters
        operation
        onApply={(raw) => {
          void navigate({ search: validateOperationSearch(raw) });
        }}
      />
    );
  return <OperationContent search={search} />;
}

// 仅在路由筛选有效时挂载查询，避免把无效输入当成空条件查全部日志。
function OperationContent({ search }: { search: OperationSearch }): ReactElement {
  const logs = useOperationLogs(search);
  const navigate = operationRoute.useNavigate();
  const filterKey = JSON.stringify({ ...search, cursor: undefined });
  const [pageHistory, setPageHistory] = useState<{
    filterKey: string;
    stack: (string | undefined)[];
  }>({ filterKey, stack: [] });
  const currentCursor = search.cursor ?? undefined;
  const cursorStack =
    currentCursor === undefined || pageHistory.filterKey !== filterKey ? [] : pageHistory.stack;
  return (
    <section className="audit-page">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "审计" }, { title: "操作日志" }]} />
        <Typography.Title level={2} className="app-page-title">
          操作日志
        </Typography.Title>
        <Typography.Text type="secondary" className="audit-header-sub">
          记录账号变更、权限调整、数据集与作业等只读审计流水，支持多维筛选与保留期配置。
        </Typography.Text>
      </header>
      <Retention />
      {logs.isError && <DiagnosticCard failure={toFailureView(logs.error)} />}
      <Card className="audit-content">
        <Filters
          key={filterKey}
          search={search}
          operation
          onApply={(raw) => {
            const next = validateOperationSearch(raw);
            setPageHistory({
              filterKey: JSON.stringify({ ...next, cursor: undefined }),
              stack: [],
            });
            void navigate({ search: next });
          }}
        />
        {!logs.isError && (
          <Table
            scroll={{ x: "max-content" }}
            rowKey="log_id"
            columns={operationColumns}
            dataSource={logs.data?.items}
            loading={logs.isPending}
            pagination={false}
            locale={{ emptyText: "暂无日志" }}
          />
        )}
        {!logs.isError && (currentCursor !== undefined || Boolean(logs.data?.next_cursor)) && (
          <Flex className="audit-pagination" justify="end" gap="small">
            {currentCursor !== undefined && (
              <Button
                onClick={() => {
                  setPageHistory({ filterKey, stack: [] });
                  void navigate({ search: { ...search, cursor: undefined } });
                }}
              >
                回到首页
              </Button>
            )}
            {cursorStack.length > 0 && (
              <Button
                onClick={() => {
                  const previousCursor = cursorStack[cursorStack.length - 1];
                  setPageHistory({ filterKey, stack: cursorStack.slice(0, -1) });
                  void navigate({ search: { ...search, cursor: previousCursor } });
                }}
              >
                上一页
              </Button>
            )}
            {logs.data?.next_cursor && (
              <Button
                onClick={() => {
                  setPageHistory({ filterKey, stack: [...cursorStack, currentCursor] });
                  void navigate({
                    search: { ...search, cursor: logs.data.next_cursor ?? undefined },
                  });
                }}
              >
                下一页
              </Button>
            )}
          </Flex>
        )}
      </Card>
    </section>
  );
}

/**
 * 显示管理员登录日志和来源 IP。
 * @returns antd 只读表格和时间/账号/kind/result 筛选、游标翻页；未知账号只显示“账号不存在”，空 IP 显示“未知”；已删账号以历史显示名加“（已删除）”，可显示已知账号当时的登录名。
 * @throws 无；失败用统一 DiagnosticCard，不回显未知登录名或凭据。
 * @sideEffects 用 getRouteApi("/audit/logins").useSearch 读取已校验的 typed search，useNavigate 更新筛选或游标，变更筛选回首页；用 useLoginLogs，不解析 URLSearchParams、不单独创建 fetch 客户端。成员看不到菜单、无法加载页面内容或发日志查询。
 * @timeSemantics UTC 事件时间只在显示转浏览器本地；固定时间测试不修改全局时区。缓存 staleTime/gcTime=0、聚焦重查，无轮询/retry，离页取消 10 秒上限请求并忽略迟到结果。
 */
export function LoginLogsPage(): ReactElement {
  const search = loginRoute.useSearch();
  const navigate = loginRoute.useNavigate();
  if (search.invalidAuditSearch)
    return (
      <InvalidFilters
        operation={false}
        onApply={(raw) => {
          void navigate({ search: validateLoginSearch(raw) });
        }}
      />
    );
  return <LoginContent search={search} />;
}

// 登录列表和设置查询都不能在无效筛选页面启动；用户修正后由路由重新挂载。
function LoginContent({ search }: { search: LoginSearch }): ReactElement {
  const logs = useLoginLogs(search);
  const navigate = loginRoute.useNavigate();
  const filterKey = JSON.stringify({ ...search, cursor: undefined });
  const [pageHistory, setPageHistory] = useState<{
    filterKey: string;
    stack: (string | undefined)[];
  }>({ filterKey, stack: [] });
  const currentCursor = search.cursor ?? undefined;
  const cursorStack =
    currentCursor === undefined || pageHistory.filterKey !== filterKey ? [] : pageHistory.stack;
  return (
    <section className="audit-page">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "审计" }, { title: "登录日志" }]} />
        <Typography.Title level={2} className="app-page-title">
          登录日志
        </Typography.Title>
        <Typography.Text type="secondary" className="audit-header-sub">
          追溯所有账号的登录成功、失败、登出记录及来源 IP 地址。
        </Typography.Text>
      </header>
      {logs.isError && <DiagnosticCard failure={toFailureView(logs.error)} />}
      <Card className="audit-content">
        <Filters
          key={filterKey}
          search={search}
          operation={false}
          onApply={(raw) => {
            const next = validateLoginSearch(raw);
            setPageHistory({
              filterKey: JSON.stringify({ ...next, cursor: undefined }),
              stack: [],
            });
            void navigate({ search: next });
          }}
        />
        {!logs.isError && (
          <Table
            scroll={{ x: "max-content" }}
            rowKey="log_id"
            columns={loginColumns}
            dataSource={logs.data?.items}
            loading={logs.isPending}
            pagination={false}
            locale={{ emptyText: "暂无日志" }}
          />
        )}
        {!logs.isError && (currentCursor !== undefined || Boolean(logs.data?.next_cursor)) && (
          <Flex className="audit-pagination" justify="end" gap="small">
            {currentCursor !== undefined && (
              <Button
                onClick={() => {
                  setPageHistory({ filterKey, stack: [] });
                  void navigate({ search: { ...search, cursor: undefined } });
                }}
              >
                回到首页
              </Button>
            )}
            {cursorStack.length > 0 && (
              <Button
                onClick={() => {
                  const previousCursor = cursorStack[cursorStack.length - 1];
                  setPageHistory({ filterKey, stack: cursorStack.slice(0, -1) });
                  void navigate({ search: { ...search, cursor: previousCursor } });
                }}
              >
                上一页
              </Button>
            )}
            {logs.data?.next_cursor && (
              <Button
                onClick={() => {
                  setPageHistory({ filterKey, stack: [...cursorStack, currentCursor] });
                  void navigate({
                    search: { ...search, cursor: logs.data.next_cursor ?? undefined },
                  });
                }}
              >
                下一页
              </Button>
            )}
          </Flex>
        )}
      </Card>
    </section>
  );
}

// 历史名字只取响应快照，不查询当前账号；React 文本节点自动转义 HTML。
function historical(value: { name: string; deleted: boolean }): string {
  return value.name + (value.deleted ? "（已删除）" : "");
}
// 仅展示层使用浏览器本地时区，筛选和传输仍用 UTC。
function localTime(value: string): string {
  return formatDateTime(value);
}
// 即使响应额外夹带字段也只展示契约白名单，过滤掉 null/undefined 空字段，绝不把凭据序列化到 DOM。
function sanitizeAuditValues(
  input: OperationLogPage["items"][number]["details"]["before"],
): Record<string, unknown> {
  const candidates: Record<string, unknown> = {
    display_name: input.display_name,
    login_name: input.login_name,
    role: input.role,
    status: input.status,
    must_change_password: input.must_change_password,
    retention_days: input.retention_days,
    job_id: input.job_id,
    job_type: input.job_type,
    job_state: input.job_state,
    resubmitted_from: input.resubmitted_from,
    dataset_ids: input.dataset_ids,
    dataset_count: input.dataset_count,
    file_count: input.file_count,
    link_count: input.link_count,
    change_record_id: input.change_record_id,
    reverts_job_id: input.reverts_job_id,
  };
  return Object.fromEntries(
    Object.entries(candidates).filter(
      ([, fieldValue]) => fieldValue !== null && fieldValue !== undefined,
    ),
  );
}

function renderDetails(value: OperationLogPage["items"][number]["details"]): ReactElement {
  const before = sanitizeAuditValues(value.before);
  const after = sanitizeAuditValues(value.after);
  const hasBefore = Object.keys(before).length > 0;
  const hasAfter = Object.keys(after).length > 0;
  if (!hasBefore && !hasAfter) {
    return <Typography.Text type="secondary">—</Typography.Text>;
  }
  const summaryPayload: Record<string, unknown> = {};
  if (hasBefore) summaryPayload.before = before;
  if (hasAfter) summaryPayload.after = after;
  const compact = JSON.stringify(summaryPayload);
  const formatted = JSON.stringify({ version: value.version, ...summaryPayload }, null, 2);
  return (
    <Popover
      title="变更明细"
      trigger={["hover", "click"]}
      content={<pre className="audit-details-preview">{formatted}</pre>}
    >
      <span className="audit-details-trigger" tabIndex={0}>
        {compact}
      </span>
    </Popover>
  );
}
const operationColumns: TableColumnsType<OperationLogPage["items"][number]> = [
  { title: "时间", key: "time", render: (_, row) => localTime(row.occurred_at) },
  { title: "操作人", key: "actor", render: (_, row) => historical(row.actor) },
  { title: "对象", key: "target", render: (_, row) => historical(row.target) },
  { title: "操作类型", key: "operation", render: (_, row) => OPERATION_LABELS[row.operation] },
  { title: "结果", key: "result", render: (_, row) => OPERATION_RESULTS[row.result] },
  { title: "失败类别", dataIndex: "failure_category" },
  { title: "来源 IP", key: "ip", render: (_, row) => row.source_ip ?? "未知" },
  { title: "请求编号", dataIndex: "request_id" },
  { title: "明细", key: "details", render: (_, row) => renderDetails(row.details) },
];
const loginColumns: TableColumnsType<LoginLogPage["items"][number]> = [
  { title: "时间", key: "time", render: (_, row) => localTime(row.occurred_at) },
  {
    title: "账号",
    key: "account",
    render: (_, row) => (row.account ? historical(row.account) : "账号不存在"),
  },
  { title: "登录名", dataIndex: "login_name" },
  { title: "次数", dataIndex: "attempt_count" },
  { title: "类型", key: "kind", render: (_, row) => LOGIN_KINDS[row.kind] },
  { title: "结果", key: "result", render: (_, row) => LOGIN_RESULTS[row.result] },
  { title: "失败类别", dataIndex: "failure_category" },
  { title: "来源 IP", key: "ip", render: (_, row) => row.source_ip ?? "未知" },
  { title: "请求编号", dataIndex: "request_id" },
];

type TimePreset = "1h" | "today" | "7d" | "30d";
const TIME_PRESETS: readonly { key: TimePreset; label: string }[] = [
  { key: "1h", label: "近 1 小时" },
  { key: "today", label: "今天" },
  { key: "7d", label: "近 7 天" },
  { key: "30d", label: "近 30 天" },
];

/**
 * 将规范化后的 UTC ISO 时间戳转回本地可读时间文本，避免筛选框回显生硬的 .000000Z。
 */
export function formatFilterTime(value: string | null | undefined): string | undefined {
  if (!value) return undefined;
  const match = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?Z$/.exec(value);
  if (!match) return value;
  const date = new Date(`${match[1] ?? ""}Z`);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number): string => String(n).padStart(2, "0");
  const base =
    `${String(date.getFullYear()).padStart(4, "0")}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  const fraction = (match[2] ?? "").replace(/0+$/, "");
  return fraction ? `${base}.${fraction}` : base;
}

function timePresetRange(preset: TimePreset): { start: string; end?: string } {
  const now = new Date();
  now.setMilliseconds(0);
  if (preset === "1h") return { start: new Date(now.getTime() - 3_600_000).toISOString() };
  if (preset === "7d") return { start: new Date(now.getTime() - 7 * 86_400_000).toISOString() };
  if (preset === "30d") return { start: new Date(now.getTime() - 30 * 86_400_000).toISOString() };
  const startOfDay = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const startOfNextDay = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
  return { start: startOfDay.toISOString(), end: startOfNextDay.toISOString() };
}

// 提交统一走路由校验；表单空项代表移除条件，已验证的游标从不继承到新筛选。
function Filters(props: {
  search: OperationSearch | LoginSearch;
  operation: boolean;
  invalidRoute?: boolean;
  onApply: (raw: Record<string, unknown>) => void;
}): ReactElement {
  const [form] = Form.useForm<Record<string, unknown>>();
  const [invalid, setInvalid] = useState(false);
  const [accountsRequested, setAccountsRequested] = useState(false);
  const accountOptions = useAuditAccountOptions(!props.invalidRoute && accountsRequested);
  const requestAccountOptions = (): void => {
    if (!accountsRequested) setAccountsRequested(true);
  };
  const hasFilter = Boolean(props.invalidRoute) || Object.keys(props.search).length > 0;
  const initialValues: Record<string, unknown> = {
    ...props.search,
    start: formatFilterTime(props.search.start),
    end: formatFilterTime(props.search.end),
  };
  function submitValues(values: Record<string, unknown>): void {
    const raw = Object.fromEntries(
      Object.entries(values).filter(
        ([key, value]) => key !== "cursor" && value !== "" && value !== undefined,
      ),
    );
    for (const key of ["start", "end"])
      if (typeof raw[key] === "string") raw[key] = withLocalOffset(raw[key]);
    try {
      props.onApply(raw);
      setInvalid(false);
    } catch {
      setInvalid(true);
    }
  }
  return (
    <Form<Record<string, unknown>>
      form={form}
      className="audit-filters"
      layout="vertical"
      initialValues={initialValues}
      onFinish={submitValues}
    >
      <Row gutter={[16, 0]}>
        <Col xs={24} md={12} lg={6}>
          <Form.Item name="start" label="开始时间（含）">
            <Input allowClear placeholder="YYYY-MM-DD 或 YYYY-MM-DD HH:mm" />
          </Form.Item>
        </Col>
        <Col xs={24} md={12} lg={6}>
          <Form.Item name="end" label="结束时间（不含）">
            <Input allowClear placeholder="YYYY-MM-DD 或 YYYY-MM-DD HH:mm" />
          </Form.Item>
        </Col>
        <Col xs={24} md={12} lg={6}>
          <Form.Item name="account_id" label={props.operation ? "操作人编号" : "账号编号"}>
            <AutoComplete
              allowClear
              className="audit-account-autocomplete"
              options={[...accountOptions]}
              placeholder="输入编号或搜索账号"
              onFocus={requestAccountOptions}
              onOpenChange={(open) => {
                if (open) requestAccountOptions();
              }}
              showSearch={{
                filterOption: (input, option) =>
                  (option?.label ?? "").toLowerCase().includes(input.trim().toLowerCase()),
              }}
            />
          </Form.Item>
        </Col>
        {props.operation && (
          <Col xs={24} md={12} lg={6}>
            <Form.Item name="target_account_id" label="对象账号编号">
              <AutoComplete
                allowClear
                className="audit-account-autocomplete"
                options={[...accountOptions]}
                placeholder="输入编号或搜索账号"
                showSearch={{
                  filterOption: (input, option) =>
                    (option?.label ?? "").toLowerCase().includes(input.trim().toLowerCase()),
                }}
              />
            </Form.Item>
          </Col>
        )}
        <Col xs={24} md={12} lg={6}>
          <Form.Item
            name={props.operation ? "operation" : "kind"}
            label={props.operation ? "操作类型" : "登录类型"}
          >
            <Select
              allowClear
              className="audit-kind-select"
              options={options(props.operation ? OPERATION_LABELS : LOGIN_KINDS)}
            />
          </Form.Item>
        </Col>
        <Col xs={24} md={12} lg={6}>
          <Form.Item name="result" label="筛选结果">
            <Select
              allowClear
              className="audit-result-select"
              options={options(props.operation ? OPERATION_RESULTS : LOGIN_RESULTS)}
            />
          </Form.Item>
        </Col>
        <Col xs={24} md={12} lg={6}>
          <Form.Item name="limit" label="每页条数">
            <Input allowClear placeholder={`1–${String(AUDIT_PAGE_LIMIT)}`} />
          </Form.Item>
        </Col>
        <Col xs={24}>
          <Flex gap="small" wrap="wrap" align="center">
            <Button type="primary" htmlType="submit" autoInsertSpace={false}>
              筛选
            </Button>
            <Button
              autoInsertSpace={false}
              disabled={!hasFilter}
              onClick={() => {
                form.resetFields();
                props.onApply({});
                setInvalid(false);
              }}
            >
              重置
            </Button>
            <Typography.Text type="secondary">快捷时间：</Typography.Text>
            {TIME_PRESETS.map((preset) => (
              <Button
                key={preset.key}
                size="small"
                autoInsertSpace={false}
                onClick={() => {
                  const range = timePresetRange(preset.key);
                  const start = formatFilterTime(range.start);
                  const end = formatFilterTime(range.end);
                  const next = { ...form.getFieldsValue(), start, end };
                  form.setFieldsValue({ start, end });
                  submitValues(next);
                }}
              >
                {preset.label}
              </Button>
            ))}
          </Flex>
        </Col>
      </Row>
      {invalid && <Alert type="error" title="日志筛选参数不合法" />}
    </Form>
  );
}
// 选项复用路由枚举字典，防止页面与校验接受不同值。
function options(labels: Record<string, string>) {
  return Object.entries(labels).map(([value, label]) => ({ value, label }));
}

// 读设置失败时不构造默认值；草稿只在该表单内保留，保存失败不动表格或 URL。
function Retention(): ReactElement {
  const setting = useAuditRetention();
  const mutation = useSetAuditRetention();
  const [draft, setDraft] = useState<string | undefined>(undefined);
  const [invalid, setInvalid] = useState(false);
  const pending = useRef(false);
  const value = draft ?? (setting.data ? String(setting.data.days) : "");
  const submit = () => {
    if (!setting.isSuccess || pending.current) return;
    const days = /^[0-9]+$/.test(value) ? Number(value) : NaN;
    if (
      !Number.isInteger(days) ||
      days < AUDIT_MIN_RETENTION_DAYS ||
      days > AUDIT_MAX_RETENTION_DAYS
    ) {
      setInvalid(true);
      return;
    }
    setInvalid(false);
    pending.current = true;
    mutation.mutate(
      { days },
      {
        onSettled: () => {
          pending.current = false;
        },
      },
    );
  };
  return (
    <section aria-label="日志保留期">
      {setting.isError && <DiagnosticCard failure={toFailureView(setting.error)} />}
      {mutation.isError && <DiagnosticCard failure={toFailureView(mutation.error)} />}
      <Card className="audit-retention" size="small">
        <div className="audit-retention-row">
          <div className="audit-retention-info">
            <Typography.Text strong>日志保留期设置</Typography.Text>
            <span className="audit-retention-hint">
              操作日志与登录日志共用同一保留周期（支持 {String(AUDIT_MIN_RETENTION_DAYS)}–
              {String(AUDIT_MAX_RETENTION_DAYS)} 天）。
            </span>
          </div>
          <Form layout="inline" onFinish={submit}>
            <Form.Item label="保留天数" htmlFor="audit-retention-days">
              <Input
                id="audit-retention-days"
                value={value}
                disabled={!setting.isSuccess || mutation.isPending}
                onChange={(event) => {
                  setDraft(event.target.value);
                }}
              />
            </Form.Item>
            <Button
              type="primary"
              htmlType="submit"
              loading={mutation.isPending}
              disabled={!setting.isSuccess || mutation.isPending}
            >
              保存保留期
            </Button>
          </Form>
        </div>
        {invalid && (
          <Alert
            type="error"
            className="audit-retention-alert"
            title={`保留期须为 ${String(AUDIT_MIN_RETENTION_DAYS)}–${String(AUDIT_MAX_RETENTION_DAYS)} 天的整数`}
          />
        )}
      </Card>
    </section>
  );
}

// 无效链接保留页面和可提交的空表单，不回显坏值；提交后仍经同一套路由校验。
function InvalidFilters(props: {
  operation: boolean;
  onApply: (raw: Record<string, unknown>) => void;
}): ReactElement {
  return (
    <section className="audit-page">
      <header className="app-page-header">
        <Breadcrumb
          items={[{ title: "审计" }, { title: props.operation ? "操作日志" : "登录日志" }]}
        />
        <Typography.Title level={2} className="app-page-title">
          {props.operation ? "操作日志" : "登录日志"}
        </Typography.Title>
      </header>
      <Alert role="alert" type="error" title="日志筛选参数不合法" />
      <Filters search={{}} operation={props.operation} invalidRoute onApply={props.onApply} />
    </section>
  );
}
