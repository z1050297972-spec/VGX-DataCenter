import "./accounts.css";
// 账号业务页面（06/14）：本人改密与管理员账号管理表按路由懒加载，与首屏顶栏壳层分离。
import { useState, type ReactElement } from "react";
import {
  Alert,
  Breadcrumb,
  Button,
  Card,
  Flex,
  Form,
  Input,
  Modal,
  Select,
  Space,
  Table,
  Tag,
  Typography,
} from "antd";
import { useLocation, useNavigate } from "@tanstack/react-router";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { changeToken, getTokenState } from "../api/downloadToken";
import {
  changePassword,
  createAccount,
  deleteAccount,
  listAccounts,
  PASSWORD_MAX_CHARS,
  PASSWORD_MIN_CHARS,
  resetAccountPassword,
  setAccountRole,
  setAccountStatus,
  type Account,
  type NewAccountInput,
  type PasswordInput,
} from "../api/accounts";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { cacheAuthenticatedAccount, invalidateAccountGuardCache } from "./navigation";
import { ACCOUNT_QUERY_KEY, useAccountClient, useCurrentAccount } from "./runtime";
import {
  AccountLayout,
  AccountMenu,
  ActionFailure,
  LoginPage,
  returnTarget,
  useAccountAction,
} from "./AccountLayout";
import { formatDateTime } from "../time";
import type { StoragePermission } from "../api/storage";
import {
  AccountStoragePermissionsDrawer,
  InitialStoragePermissionsSection,
} from "./StoragePermissionsDrawer";

export { AccountLayout, AccountMenu, LoginPage };

// 三处设置新密码的表单共用长度规则；按 Unicode 码点计数，与后端一致，不增加复杂度要求。
const NEW_PASSWORD_RULES = [
  { required: true, message: "请输入密码" },
  {
    validator: (_rule: unknown, value: unknown): Promise<void> => {
      if (typeof value !== "string") return Promise.reject(new Error("请输入密码"));
      const length = Array.from(value).length;
      if (length < PASSWORD_MIN_CHARS)
        return Promise.reject(new Error(`密码至少需要 ${String(PASSWORD_MIN_CHARS)} 个字符`));
      if (length > PASSWORD_MAX_CHARS)
        return Promise.reject(new Error(`密码最多 ${String(PASSWORD_MAX_CHARS)} 个字符`));
      return Promise.resolve();
    },
  },
];

/**
 * 本人当前/新密码与确认表单；新密码长度或确认不一致时只显示字段提示，不提交请求。强制改密时说明原因、操作与回跳结果，成功后回安全目的地；旧密码错误400提示“当前密码不正确”并留在本页；真实401仍跳登录，服务端错误用 DiagnosticCard。
 *
 * @returns 使用 antd 的表单、状态或诊断视图；仅身份明确且权限满足时显示受保护内容。
 * @throws 无。请求错误经 toFailureView/DiagnosticCard 呈现，不展示原始异常或执行服务端 HTML。
 * @sideEffects 提交 changePassword，成功刷新身份；任何结束路径清空秘密；不因超时声称服务端已回滚。
 * @timeSemantics 请求上限 ACCOUNT_TIMEOUT_MS；切页/卸载取消请求，忽略迟到结果，无自动重试。
 */
export function PasswordPage(): ReactElement {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const search = useLocation({ select: (location) => location.searchStr });
  const [form] = Form.useForm<PasswordInput & { confirmation: string }>();
  const action = useAccountAction();
  return (
    <section className="accounts-page accounts-page-narrow">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "账号" }, { title: "修改密码" }]} />
        <Typography.Title level={2} className="app-page-title">
          修改密码
        </Typography.Title>
        <Typography.Text type="secondary" className="accounts-header-sub">
          更新当前账号的登录密码，保存后立即生效。
        </Typography.Text>
      </header>
      <ActionFailure action={action} />
      {identity.data?.must_change_password && (
        <Alert
          type="info"
          showIcon
          title="请先修改密码"
          description="这是首次登录，或者管理员重置了密码。请先设置新密码；设置完成后会自动回到刚才要去的页面，之后即可使用其他功能。"
        />
      )}
      <Card className="accounts-password">
        <Form
          form={form}
          layout="vertical"
          onFinish={(values: PasswordInput & { confirmation: string }) => {
            const payload: PasswordInput = {
              current_password: values.current_password,
              new_password: values.new_password,
            };
            void action.run(
              (signal) => changePassword({ client, payload, signal }),
              (account) => {
                invalidateAccountGuardCache();
                cacheAuthenticatedAccount(client, queryClient, account);
                void navigate({ href: returnTarget(search), replace: true });
              },
              () => {
                form.resetFields();
              },
            );
          }}
        >
          <Form.Item
            name="current_password"
            label="当前密码"
            rules={[{ required: true, message: "请输入当前密码" }]}
          >
            <Input.Password autoComplete="current-password" />
          </Form.Item>
          <Form.Item
            name="new_password"
            label="新密码"
            extra={`至少 ${String(PASSWORD_MIN_CHARS)} 个字符`}
            validateFirst
            rules={NEW_PASSWORD_RULES}
          >
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <Form.Item
            name="confirmation"
            label="确认新密码"
            dependencies={["new_password"]}
            validateFirst
            rules={[
              { required: true, message: "请再次输入新密码" },
              ({ getFieldValue }) => ({
                validator: (_rule, value: unknown) =>
                  value === getFieldValue("new_password")
                    ? Promise.resolve()
                    : Promise.reject(new Error("两次新密码不一致")),
              }),
            ]}
          >
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <div className="accounts-modal-footer">
            <Button
              aria-label="保存密码"
              htmlType="submit"
              type="primary"
              loading={action.busy}
              disabled={action.busy}
            >
              保存密码
            </Button>
          </div>
        </Form>
      </Card>
    </section>
  );
}

/**
 * 管理员分页账号列表、新建、改角色、启停、重置密码、删除。新密码长度不合格只显示字段提示，不提交请求；新建或重置成功提示下次登录须先改密；停用和删除均用 antd Modal 二次确认，取消不发请求；403、404、409、422、429/网络错误用 DiagnosticCard，失败保留原列表。
 *
 * @returns 使用 antd 的表单、状态或诊断视图；仅身份明确且权限满足时显示受保护内容。
 * @throws 无。请求错误经 toFailureView/DiagnosticCard 呈现，不展示原始异常或执行服务端 HTML。
 * @sideEffects 通过生成类型的 accounts API 操作；写成功才刷新列表，不乐观删除；新建/重置密码只在表单内存，结束后清除。
 * @timeSemantics 请求上限 ACCOUNT_TIMEOUT_MS；切页/卸载取消请求，忽略迟到结果，无自动重试。
 */
export function AccountsPage(): ReactElement {
  const client = useAccountClient();
  const cache = useQueryClient();
  const [afterId, setAfterId] = useState("0");
  const [previous, setPrevious] = useState<string[]>([]);
  const list = useQuery({
    queryKey: ["accounts", afterId],
    queryFn: ({ signal }) => listAccounts({ client, signal, payload: undefined, afterId }),
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
  });
  const action = useAccountAction();
  const [modal, holder] = Modal.useModal();
  const [editor, setEditor] = useState<"create" | Account | null>(null);
  const [permissionTarget, setPermissionTarget] = useState<Account | null>(null);
  const [initialPermissions, setInitialPermissions] = useState<Record<string, StoragePermission>>(
    {},
  );
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const [form] = Form.useForm<NewAccountInput>();
  const watchedRole = Form.useWatch("role", form) as NewAccountInput["role"] | undefined;
  function refresh(): void {
    void cache.invalidateQueries({ queryKey: ["accounts"] });
    void cache.invalidateQueries({ queryKey: ACCOUNT_QUERY_KEY });
  }
  function confirm(target: Account, operation: "disable" | "delete"): void {
    modal.confirm({
      title: operation === "disable" ? "确认停用账号" : "确认删除账号",
      content: target.display_name,
      okText: operation === "disable" ? "确认停用" : "确认删除",
      cancelText: "取消",
      onOk: () =>
        action.run<unknown>(
          (signal) =>
            operation === "disable"
              ? setAccountStatus({
                  client,
                  signal,
                  accountId: target.account_id,
                  payload: { status: "disabled" },
                })
              : deleteAccount({ client, signal, accountId: target.account_id, payload: undefined }),
          refresh,
        ),
    });
  }
  const columns = [
    { title: "编号", dataIndex: "account_id" },
    { title: "登录名", dataIndex: "login_name" },
    { title: "显示名", dataIndex: "display_name" },
    {
      title: "角色",
      render: (_value: unknown, row: Account) => (row.role === "administrator" ? "管理员" : "成员"),
    },
    {
      title: "状态",
      render: (_value: unknown, row: Account) => (row.status === "enabled" ? "启用" : "停用"),
    },
    {
      title: "必须改密码",
      render: (_value: unknown, row: Account) => (row.must_change_password ? "是" : "否"),
    },
    { title: "创建人", render: (_value: unknown, row: Account) => row.created_by.name },
    {
      title: "修改时间",
      render: (_value: unknown, row: Account) => formatDateTime(row.updated_at),
    },
    {
      title: "操作",
      render: (_value: unknown, row: Account) => (
        <Space wrap>
          <Button
            disabled={action.busy}
            onClick={() => {
              void action.run(
                (signal) =>
                  setAccountRole({
                    client,
                    signal,
                    accountId: row.account_id,
                    payload: { role: row.role === "administrator" ? "member" : "administrator" },
                  }),
                refresh,
              );
            }}
          >
            {row.role === "administrator" ? "改为成员" : "改为管理员"}
          </Button>
          <Button
            aria-label={row.status === "enabled" ? "停用" : "启用"}
            disabled={action.busy}
            onClick={() => {
              if (row.status === "enabled") confirm(row, "disable");
              else
                void action.run(
                  (signal) =>
                    setAccountStatus({
                      client,
                      signal,
                      accountId: row.account_id,
                      payload: { status: "enabled" },
                    }),
                  refresh,
                );
            }}
          >
            {row.status === "enabled" ? "停用" : "启用"}
          </Button>
          <Button
            disabled={action.busy}
            onClick={() => {
              setSuccessMessage(null);
              form.resetFields();
              setEditor(row);
            }}
          >
            重置密码
          </Button>
          {row.role === "member" ? (
            <Button
              disabled={action.busy}
              onClick={() => {
                setPermissionTarget(row);
              }}
            >
              存储权限
            </Button>
          ) : (
            <Tag>管理员默认拥有全部权限</Tag>
          )}
          <Button
            aria-label="删除"
            danger
            disabled={action.busy}
            onClick={() => {
              confirm(row, "delete");
            }}
          >
            删除
          </Button>
        </Space>
      ),
    },
  ];
  return (
    <section className="accounts-page">
      <header className="app-page-header">
        <Breadcrumb items={[{ title: "系统" }, { title: "账号管理" }]} />
        <Flex className="accounts-header-row" justify="space-between" align="center" wrap="wrap">
          <div>
            <Typography.Title level={2} className="app-page-title">
              账号管理
            </Typography.Title>
            <Typography.Text type="secondary" className="accounts-header-sub">
              管理平台成员账号、角色权限、存储根访问策略与下载凭据。
            </Typography.Text>
          </div>
          <Button
            type="primary"
            onClick={() => {
              setSuccessMessage(null);
              setInitialPermissions({});
              form.resetFields();
              setEditor("create");
            }}
          >
            新建账号
          </Button>
        </Flex>
      </header>
      <DownloadTokenSection />
      {holder}
      <ActionFailure action={action} />
      {successMessage && <Alert type="success" showIcon title={successMessage} />}
      {list.isError && <DiagnosticCard failure={toFailureView(list.error)} />}
      <Card>
        <Table<Account>
          scroll={{ x: "max-content" }}
          rowKey="account_id"
          columns={columns}
          dataSource={list.data?.items ?? []}
          pagination={false}
          loading={list.isFetching}
        />
        <div className="accounts-table-footer">
          <Space>
            <Button
              disabled={previous.length === 0 || list.isFetching}
              onClick={() => {
                const copy = [...previous];
                setAfterId(copy.pop() ?? "0");
                setPrevious(copy);
              }}
            >
              上一页
            </Button>
            <Button
              disabled={!list.data?.next_after_id || list.isFetching}
              onClick={() => {
                if (list.data?.next_after_id) {
                  setPrevious([...previous, afterId]);
                  setAfterId(list.data.next_after_id);
                }
              }}
            >
              下一页
            </Button>
          </Space>
        </div>
      </Card>
      <Modal
        open={editor !== null}
        title={editor === "create" ? "新建账号" : "重置密码"}
        footer={null}
        onCancel={() => {
          if (!action.busy) {
            form.resetFields();
            setInitialPermissions({});
            setEditor(null);
          }
        }}
        destroyOnHidden
      >
        <Form
          form={form}
          layout="vertical"
          initialValues={{ role: "member" }}
          onFinish={(values: NewAccountInput) => {
            const selected = editor;
            if (selected === null) return;
            const createPayload: NewAccountInput =
              values.role === "member" && Object.keys(initialPermissions).length > 0
                ? { ...values, initial_storage_permissions: initialPermissions }
                : values;
            void action.run(
              (signal) =>
                selected === "create"
                  ? createAccount({ client, signal, payload: createPayload })
                  : resetAccountPassword({
                      client,
                      signal,
                      accountId: selected.account_id,
                      payload: { password: values.password },
                    }),
              () => {
                setEditor(null);
                setInitialPermissions({});
                setSuccessMessage(
                  `${selected === "create" ? "账号创建成功" : "密码重置成功"}；该用户下次登录时需要先修改密码。`,
                );
                refresh();
              },
              () => {
                form.resetFields(["password"]);
              },
            );
          }}
        >
          {editor === "create" && (
            <>
              <Form.Item
                name="login_name"
                label="登录名"
                rules={[{ required: true, message: "请输入登录名" }]}
              >
                <Input autoComplete="off" />
              </Form.Item>
              <Form.Item
                name="display_name"
                label="显示名"
                rules={[{ required: true, message: "请输入显示名" }]}
              >
                <Input />
              </Form.Item>
              <Form.Item name="role" label="角色">
                <Select
                  onChange={(nextRole: NewAccountInput["role"]) => {
                    if (nextRole === "administrator") {
                      setInitialPermissions({});
                    }
                  }}
                  options={[
                    { value: "member", label: "成员" },
                    { value: "administrator", label: "管理员" },
                  ]}
                />
              </Form.Item>
              {(watchedRole ?? "member") === "member" && (
                <InitialStoragePermissionsSection
                  value={initialPermissions}
                  onChange={setInitialPermissions}
                />
              )}
            </>
          )}
          <Form.Item
            name="password"
            label="初始密码"
            extra={`至少 ${String(PASSWORD_MIN_CHARS)} 个字符`}
            validateFirst
            rules={NEW_PASSWORD_RULES}
          >
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <div className="accounts-modal-footer">
            <Button aria-label="保存账号" htmlType="submit" type="primary" loading={action.busy}>
              保存账号
            </Button>
          </div>
        </Form>
      </Modal>
      <AccountStoragePermissionsDrawer
        account={permissionTarget}
        onClose={() => {
          setPermissionTarget(null);
        }}
      />
    </section>
  );
}

// 复用账号页短期写请求生命周期；token 不放入 Query mutation 缓存。
function DownloadTokenSection(): ReactElement {
  const client = useAccountClient();
  const cache = useQueryClient();
  const action = useAccountAction();
  const [form] = Form.useForm<{ token: string }>();
  const state = useQuery({
    queryKey: ["downloads", "token-state"],
    queryFn: ({ signal }) => getTokenState(client, signal),
    retry: false,
  });
  function apply(token: string | null): void {
    void action.run(
      (signal) => changeToken(client, token, signal),
      (result) => {
        cache.setQueryData(["downloads", "token-state"], result);
      },
      () => {
        form.resetFields();
      },
    );
  }
  return (
    <section className="accounts-token">
      {state.isError && <DiagnosticCard failure={toFailureView(state.error)} />}
      <ActionFailure action={action} />
      <Card>
        <div className="accounts-token-head">
          <Typography.Title level={3} className="app-card-heading">
            Hugging Face token
          </Typography.Title>
          {state.data && (
            <Tag color={state.data.configured ? "success" : "default"}>
              {state.data.configured ? "已设置" : "未设置"}
            </Tag>
          )}
        </div>
        <div className="accounts-token-bar">
          <Form
            form={form}
            className="accounts-token-form"
            onFinish={(values: { token: string }) => {
              apply(values.token);
            }}
          >
            <Form.Item
              name="token"
              label="token"
              className="accounts-token-item"
              rules={[{ required: true, message: "请输入 token" }]}
            >
              <Input.Password autoComplete="off" placeholder="输入 Hugging Face 访问令牌" />
            </Form.Item>
            <Space size="small">
              <Button type="primary" htmlType="submit" loading={action.busy} disabled={action.busy}>
                设置 token
              </Button>
              <Button
                disabled={action.busy || !state.data?.configured}
                onClick={() => {
                  apply(null);
                }}
              >
                清除 token
              </Button>
            </Space>
          </Form>
        </div>
      </Card>
    </section>
  );
}
