import "./accounts.css";
import "../shell.css";
// 账号壳层与登录页（06/14）：保留顶部毛玻璃信息条、底部悬浮胶囊主菜单（.app-menu）与页面级错误边界，
// 将管理员账号管理表拆回按需路由块，避免普通成员首屏下载。
import { Component, useEffect, useRef, useState, type ReactElement, type ReactNode } from "react";
import { Alert, Button, Card, Flex, Form, Input, Typography } from "antd";
import {
  Link,
  Outlet,
  useLocation,
  useNavigate,
  useRouter,
  useRouterState,
} from "@tanstack/react-router";
import { useQueryClient } from "@tanstack/react-query";
import type { HealthClient } from "../api/client";
import { fetchCurrentAccount, login, logout, type Account, type LoginInput } from "../api/accounts";
import { toFailureView, type RequestFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { VersionFooter } from "../VersionFooter";
import { WorkerStatusBanner } from "../jobs/WorkerStatusBanner";
import { RecoveryBlockBanner } from "../navigation/RecoveryBlockBanner";
import {
  ADMINISTRATOR_PAGE_PATHS,
  cacheAuthenticatedAccount,
  consumeRecentUnauthenticated,
  invalidateAccountGuardCache,
  safeReturnTo,
} from "./navigation";
import { ACCOUNT_QUERY_KEY, useAccountClient, useCurrentAccount } from "./runtime";

/**
 * 登录名和密码表单；成功后直接填充新身份缓存并跳回 safeReturnTo，已登录者不重复显示登录表单。
 * 直接以 antd Card 作为根元素，以便 shell.css 的登录卡片 32px 圆角与 1.5 倍暖色有机背景色块生效。
 */
export function LoginPage(): ReactElement {
  const client = useAccountClient();
  const queryClient = useQueryClient();
  const router = useRouter();
  const search = useLocation({ select: (location) => location.searchStr });
  const target = returnTarget(search);
  const [form] = Form.useForm<LoginInput>();
  const action = useAccountAction();
  const redirectingRef = useRef(false);
  const [checking, setChecking] = useState(
    () => !consumeRecentUnauthenticated(client, queryClient),
  );
  const [checkError, setCheckError] = useState<unknown>();
  function complete(authenticated: Account): void {
    redirectingRef.current = true;
    invalidateAccountGuardCache();
    queryClient.clear();
    cacheAuthenticatedAccount(client, queryClient, authenticated);
    void router.navigate({ href: target, replace: true });
  }
  useEffect(() => {
    if (redirectingRef.current) return;
    if (queryClient.getQueryData<Account>(ACCOUNT_QUERY_KEY) !== undefined) {
      if (router.state.location.pathname === "/login" && router.state.status !== "pending") {
        redirectingRef.current = true;
        void router.navigate({ href: target, replace: true });
      }
      return;
    }
    if (!checking) return;
    const controller = new AbortController();
    void fetchCurrentAccount({ client, payload: undefined, signal: controller.signal })
      .then((authenticated) => {
        if (!controller.signal.aborted && !redirectingRef.current) {
          redirectingRef.current = true;
          cacheAuthenticatedAccount(client, queryClient, authenticated);
          void router.navigate({ href: target, replace: true });
        }
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        const failure = toFailureView(error);
        if (!(failure.kind === "problem" && failure.problem.status === 401)) setCheckError(error);
      })
      .finally(() => {
        if (!controller.signal.aborted) setChecking(false);
      });
    return () => {
      controller.abort();
    };
  }, [checking, client, queryClient, router, target]);
  return (
    <Card title="登录">
      {checking ? (
        <Typography.Text>正在确认登录状态…</Typography.Text>
      ) : (
        <>
          {checkError !== undefined && <DiagnosticCard failure={toFailureView(checkError)} />}
          <ActionFailure action={action} />
          <Form
            form={form}
            layout="vertical"
            onFinish={(payload: LoginInput) => {
              void action.run(
                (signal) => login({ client, payload, signal }),
                complete,
                () => {
                  form.resetFields(["password"]);
                },
              );
            }}
          >
            <Form.Item
              name="login_name"
              label="登录名"
              rules={[{ required: true, message: "请输入登录名" }]}
            >
              <Input autoComplete="username" />
            </Form.Item>
            <Form.Item
              name="password"
              label="密码"
              rules={[{ required: true, message: "请输入密码" }]}
            >
              <Input.Password autoComplete="current-password" />
            </Form.Item>
            <Button
              aria-label="登录"
              htmlType="submit"
              type="primary"
              loading={action.busy}
              disabled={action.busy}
            >
              登录
            </Button>
          </Form>
        </>
      )}
    </Card>
  );
}

const OPS_MENU_PREFIXES = [
  "/robots",
  "/collection-vocabulary",
  "/monitoring",
  "/scheduling",
  "/accounts",
  "/audit/",
  "/change-password",
] as const;

function isOpsPathname(pathname: string): boolean {
  return OPS_MENU_PREFIXES.some((prefix) =>
    prefix.endsWith("/") ? pathname.startsWith(prefix) : pathname === prefix,
  );
}

/** 顶部毛玻璃账号栏 + 底部悬浮珊瑚红胶囊主菜单（.app-menu）；高频工作台常驻，低频系统运维按需展开。 */
export function AccountMenu(): ReactElement {
  const identity = useCurrentAccount();
  const client = useAccountClient();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const pathname = useLocation({ select: (loc) => loc.pathname });
  const action = useAccountAction();
  const [manualOpsToggle, setManualOpsToggle] = useState<{ path: string; open: boolean } | null>(
    null,
  );
  if (!identity.data) return <></>;
  const isAdmin = identity.data.role === "administrator";
  const showOps =
    manualOpsToggle?.path === pathname ? manualOpsToggle.open : isOpsPathname(pathname);
  return (
    <div className="accounts-menu-row">
      <Link to="/" className="accounts-brand">
        VGX / DATA
      </Link>
      <Typography.Text>{identity.data.display_name}</Typography.Text>
      <Typography.Text>角色：{isAdmin ? "管理员" : "成员"}</Typography.Text>
      {/* 底部胶囊主导航收敛为 6 个核心工作台 + 可展开的「系统运维」分区，减轻首次上手视觉噪音。 */}
      <nav aria-label="主菜单" className="app-menu">
        <Link to="/datasets">数据集</Link>
        <Link to="/storage-roots">存储根</Link>
        <Link to="/models">模型与权重</Link>
        <Link to="/downloads">下载</Link>
        <Link to="/tools">工具库</Link>
        <Link to="/jobs">作业</Link>
        <button
          type="button"
          className="app-menu-toggle"
          aria-expanded={showOps}
          aria-label={showOps ? "收起运维菜单" : "展开运维菜单"}
          onClick={() => {
            setManualOpsToggle({ path: pathname, open: !showOps });
          }}
        >
          {showOps ? "收起运维 ◂" : "系统运维 ▸"}
        </button>
        <div className={showOps ? "app-menu-secondary is-expanded" : "app-menu-secondary"}>
          <Link to="/robots">机器人</Link>
          <Link to="/collection-vocabulary" search={{ tab: "methods" }}>
            采集词表
          </Link>
          <Link to="/monitoring">网络与资源</Link>
          <Link to="/scheduling">调度</Link>
          {isAdmin && <Link to="/accounts">账号管理</Link>}
          {isAdmin && (
            <>
              <Link to="/audit/operations">操作日志</Link>
              <Link to="/audit/logins">登录日志</Link>
            </>
          )}
          <Link to="/change-password">修改密码</Link>
        </div>
      </nav>
      <Button
        aria-label="登出"
        loading={action.busy}
        onClick={() => {
          void action.run(
            (signal) => logout({ client, signal, payload: undefined }),
            () => {
              invalidateAccountGuardCache();
              queryClient.clear();
              void navigate({ href: "/login", replace: true });
            },
          );
        }}
      >
        登出
      </Button>
      <ActionFailure action={action} />
    </div>
  );
}

/**
 * 提供顶部 AccountMenu、底部胶囊导航、全局状态横幅及带页面级错误边界的受保护页面 Outlet。
 */
export function AccountLayout(): ReactElement {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const navigate = useNavigate();
  const location = useLocation();
  const targetHref = useRouterState({ select: (state) => state.location.href });
  const denied =
    identity.data?.role === "member" && ADMINISTRATOR_PAGE_PATHS.has(location.pathname);
  useEffect(() => {
    if (denied) void navigate({ href: "/?permission=denied", replace: true });
  }, [denied, navigate]);
  if (identity.isPending) return <Typography.Text>正在确认身份…</Typography.Text>;
  if (identity.isError) return <DiagnosticCard failure={toFailureView(identity.error)} />;
  if (denied) return <Typography.Text>正在跳转…</Typography.Text>;
  return (
    <div className="app-shell">
      <AccountMenu />
      <WorkerStatusBanner />
      <RecoveryBlockBanner />
      {identity.data.must_change_password && location.pathname !== "/change-password" && (
        <Alert
          type="warning"
          showIcon
          title="密码安全提醒"
          description={
            <>
              当前正在使用初始或重置后的密码，建议及时{" "}
              <Link to="/change-password">前往修改密码</Link>。
            </>
          }
        />
      )}
      {new URLSearchParams(location.searchStr).get("permission") === "denied" && (
        <Alert
          type="warning"
          showIcon
          title="需要管理员权限"
          description="当前账号为普通成员，无法访问系统管理页面；如需执行管理操作请联系管理员。"
        />
      )}
      <main className="accounts-main">
        <RouteOutletErrorBoundary resetKey={targetHref}>
          <Outlet />
        </RouteOutletErrorBoundary>
      </main>
      {renderVersionFooter(location.pathname, client)}
    </div>
  );
}

/**
 * 子路由统一的错误兜底视图：保留导航栏，展示安全提示并提供重新加载入口。
 */
export function RoutePageErrorFallback({
  error,
  reset,
}: {
  readonly error: unknown;
  readonly reset?: () => void;
}): ReactElement {
  return (
    <Card>
      <Flex vertical gap="middle" align="flex-start">
        {isDynamicChunkError(error) ? (
          <Alert
            type="warning"
            showIcon
            title="页面资源加载失败"
            description="应用版本可能已更新或网络连接中断，请重新加载页面以获取最新资源。"
          />
        ) : (
          <DiagnosticCard failure={toFailureView(error)} />
        )}
        <Button
          type="primary"
          onClick={() => {
            reset?.();
            window.location.reload();
          }}
        >
          重新加载页面
        </Button>
      </Flex>
    </Card>
  );
}

interface OutletBoundaryProps {
  readonly resetKey: string;
  readonly children: ReactNode;
}

interface OutletBoundaryState {
  readonly hasError: boolean;
  readonly error: unknown;
}

// 捕获业务子页面渲染异常或按需分包加载失败，保留导航栏供用户切换页面或刷新恢复；
// 仅在处于报错态且导航目标变化时复位，避免正常 search 参数更新导致子页面重挂载丢草稿。
class RouteOutletErrorBoundary extends Component<OutletBoundaryProps, OutletBoundaryState> {
  override state: OutletBoundaryState = { hasError: false, error: null };

  static getDerivedStateFromError(error: unknown): OutletBoundaryState {
    return { hasError: true, error };
  }

  override componentDidUpdate(prevProps: OutletBoundaryProps): void {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ hasError: false, error: null });
    }
  }

  override render(): ReactNode {
    if (!this.state.hasError) return this.props.children;
    return (
      <RoutePageErrorFallback
        error={this.state.error}
        reset={() => {
          this.setState({ hasError: false, error: null });
        }}
      />
    );
  }
}

function isDynamicChunkError(error: unknown): boolean {
  return (
    error instanceof Error &&
    /Failed to fetch dynamically imported module|Importing a module script failed|Unable to preload CSS|error loading dynamically imported module/i.test(
      error.message,
    )
  );
}

/** 回跳值每次使用前都校验，重复参数不能被 URLSearchParams.get 静默忽略。 */
export function returnTarget(search: string): string {
  const values = new URLSearchParams(search).getAll("returnTo");
  return safeReturnTo(values.length === 1 ? values[0] : values);
}

/** 写操作不进 Query mutation 缓存，密码只由提交闭包短暂持有，退出必须取消并清理。 */
export function useAccountAction() {
  const active = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<RequestFailureView | null>(null);
  useEffect(
    () => () => {
      active.current?.abort();
    },
    [],
  );
  async function run<T>(
    work: (signal: AbortSignal) => Promise<T>,
    success: (value: T) => void,
    clear: () => void = () => undefined,
  ): Promise<void> {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setFailure(null);
    try {
      const result = await work(controller.signal);
      if (!controller.signal.aborted) success(result);
    } catch (error) {
      if (!controller.signal.aborted) {
        setFailure(toFailureView(error));
      }
    } finally {
      clear();
      active.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  return { busy, failure, run };
}

/** 渲染单次账号写操作失败的诊断卡片。 */
export function ActionFailure({
  action,
}: {
  action: ReturnType<typeof useAccountAction>;
}): ReactElement | null {
  return action.failure ? <DiagnosticCard failure={action.failure} /> : null;
}

// 在已登录的业务页面底部显示受保护版本。
function renderVersionFooter(pathname: string, client: HealthClient): ReactElement | null {
  if (pathname === "/change-password") return null;
  return <VersionFooter client={client} />;
}
