import "./accounts.css";
import "../shell.css";
// 账号壳层与登录页（06/14）：保留轻量顶栏、登录表单与页面级错误边界，
// 将千行管理员账号管理表拆回按需路由块，避免普通成员首屏下载。
import { Component, useEffect, useRef, useState, type ReactElement, type ReactNode } from "react";
import { Alert, Button, Card, Flex, Form, Input, Tag, Typography } from "antd";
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
  invalidateAccountGuardCache,
  safeReturnTo,
} from "./navigation";
import { ACCOUNT_QUERY_KEY, useAccountClient, useCurrentAccount } from "./runtime";

/**
 * 登录名和密码表单；成功后直接填充新身份缓存并跳回 safeReturnTo，已登录者不重复显示登录表单。
 *
 * @returns 登录卡片、身份核对状态或安全诊断视图。
 * @throws 无。请求错误经 toFailureView/DiagnosticCard 呈现。
 * @sideEffects 提交 login；成功后清空旧查询缓存并写入新身份缓存，消除跳往目标页后的串行 /api/auth/me。
 * @timeSemantics 请求上限 ACCOUNT_TIMEOUT_MS；切页/卸载取消请求，无自动重试。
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
  const [checking, setChecking] = useState(true);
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
  }, [client, queryClient, router, target]);
  return (
    <div className="login-page">
      <Card className="login-card" title="登录">
        <div className="login-brand">VGX-DataCenter</div>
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
                block
                loading={action.busy}
                disabled={action.busy}
              >
                登录
              </Button>
            </Form>
          </>
        )}
      </Card>
    </div>
  );
}

/** 顶部粘性主导航栏：左侧品牌标识，中部核心直达链接与逻辑分组下拉，右侧当前用户下拉菜单。 */
export function AccountMenu(): ReactElement {
  const identity = useCurrentAccount();
  const client = useAccountClient();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const pathname = useLocation({ select: (location) => location.pathname });
  const action = useAccountAction();
  const userContainerRef = useRef<HTMLDivElement>(null);
  const userMenu = useDropdownMenu(userContainerRef);
  if (!identity.data) return <></>;
  const isAdmin = identity.data.role === "administrator";
  const roleLabel = isAdmin ? "管理员" : "成员";
  return (
    <>
      <header className="app-header">
        <div className="app-header-inner">
          <Link to="/" className="app-brand">
            VGX-DataCenter
          </Link>
          <nav aria-label="主菜单" className="app-nav">
            <Link to="/datasets" className="app-nav-link">
              数据集
            </Link>
            <Link to="/downloads" className="app-nav-link">
              下载
            </Link>
            <Link to="/conversions" className="app-nav-link">
              转换暂存
            </Link>
            <Link to="/jobs" className="app-nav-link">
              作业
            </Link>
            <NavGroupDropdown
              label="设备与采集"
              active={isPathActive(pathname, ["/robots", "/collection-vocabulary"])}
            >
              {(open, close) => (
                <>
                  <Link
                    to="/robots"
                    className="app-nav-item"
                    tabIndex={open ? undefined : -1}
                    onClick={close}
                  >
                    机器人
                  </Link>
                  <Link
                    to="/collection-vocabulary"
                    search={{ tab: "methods" }}
                    className="app-nav-item"
                    tabIndex={open ? undefined : -1}
                    onClick={close}
                  >
                    采集词表
                  </Link>
                </>
              )}
            </NavGroupDropdown>
            <NavGroupDropdown
              label="工具与资源"
              active={isPathActive(pathname, [
                "/tools",
                "/storage-roots",
                "/scheduling",
                "/monitoring",
              ])}
            >
              {(open, close) => (
                <>
                  <Link
                    to="/tools"
                    className="app-nav-item"
                    tabIndex={open ? undefined : -1}
                    onClick={close}
                  >
                    工具库
                  </Link>
                  <Link
                    to="/storage-roots"
                    className="app-nav-item"
                    tabIndex={open ? undefined : -1}
                    onClick={close}
                  >
                    存储根
                  </Link>
                  <Link
                    to="/scheduling"
                    className="app-nav-item"
                    tabIndex={open ? undefined : -1}
                    onClick={close}
                  >
                    调度
                  </Link>
                  <Link
                    to="/monitoring"
                    className="app-nav-item"
                    tabIndex={open ? undefined : -1}
                    onClick={close}
                  >
                    网络与资源
                  </Link>
                </>
              )}
            </NavGroupDropdown>
            {isAdmin && (
              <NavGroupDropdown
                label="系统管理"
                active={isPathActive(pathname, ["/accounts", "/audit/operations", "/audit/logins"])}
              >
                {(open, close) => (
                  <>
                    <Link
                      to="/accounts"
                      className="app-nav-item"
                      tabIndex={open ? undefined : -1}
                      onClick={close}
                    >
                      账号管理
                    </Link>
                    <Link
                      to="/audit/operations"
                      className="app-nav-item"
                      tabIndex={open ? undefined : -1}
                      onClick={close}
                    >
                      操作日志
                    </Link>
                    <Link
                      to="/audit/logins"
                      className="app-nav-item"
                      tabIndex={open ? undefined : -1}
                      onClick={close}
                    >
                      登录日志
                    </Link>
                  </>
                )}
              </NavGroupDropdown>
            )}
          </nav>
          <div
            ref={userContainerRef}
            className="app-nav-group app-user-group"
            data-open={userMenu.open ? "true" : undefined}
            onMouseEnter={userMenu.onMouseEnter}
            onMouseLeave={userMenu.onMouseLeave}
          >
            <button
              type="button"
              className="app-user-trigger"
              aria-expanded={userMenu.open}
              aria-haspopup="menu"
              onClick={userMenu.onToggle}
            >
              <span className="app-user-name">{identity.data.display_name}</span>
              <Tag color={isAdmin ? "orange" : "default"} className="app-user-role">
                {roleLabel}
              </Tag>
              <ChevronIcon />
            </button>
            <div className="app-nav-dropdown-wrap app-nav-dropdown-end">
              <div className="app-nav-dropdown">
                <Link
                  to="/change-password"
                  className="app-nav-item"
                  tabIndex={userMenu.open ? undefined : -1}
                  onClick={userMenu.close}
                >
                  修改密码
                </Link>
                <div className="app-nav-divider" />
                <Button
                  type="text"
                  danger
                  block
                  className="app-user-logout"
                  aria-label="登出"
                  tabIndex={userMenu.open ? undefined : -1}
                  loading={action.busy}
                  onClick={() => {
                    userMenu.close();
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
              </div>
            </div>
          </div>
        </div>
      </header>
      {action.failure !== null && (
        <div className="app-header-feedback">
          <ActionFailure action={action} />
        </div>
      )}
    </>
  );
}

/**
 * 提供顶部 AccountMenu、全局状态横幅及带页面级错误边界的受保护页面 Outlet。
 *
 * @returns 顶栏壳层与受保护子页面；子页面报错或分包加载失败时保留顶部导航栏并提供重新加载入口。
 * @throws 无。身份请求错误经 DiagnosticCard 呈现，子页面渲染或懒加载异常由内层边界兜底。
 * @sideEffects 复用路由守卫预填充的 ACCOUNT_QUERY_KEY 身份缓存；任何接口 401 统一清缓存回登录页。
 * @timeSemantics 身份缓存遵循 ACCOUNT_STALE_TIME_MS，无轮询、无自动重试。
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
 * 子路由统一的错误兜底视图：保留顶部导航栏，展示安全提示并提供重新加载入口。
 * @param props - TanStack Router 传入的错误与可选重试回调。
 * @returns 带重新加载页面按钮的卡片视图。
 * @throws 无。
 * @sideEffects 点击重新加载时刷新当前页面以获取最新静态资源清单。
 * @timeSemantics 同步渲染，无等待。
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

// 捕获业务子页面渲染异常或按需分包加载失败，保留顶部导航栏供用户切换页面或刷新恢复；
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

function isPathActive(pathname: string, prefixes: readonly string[]): boolean {
  return prefixes.some((prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`));
}

// 统一导航分组下拉与用户下拉的点击/悬停/Escape/点外部收起行为，不依赖 Portal 脱离语义导航。
function useDropdownMenu(containerRef: { readonly current: HTMLDivElement | null }) {
  const [clickOpen, setClickOpen] = useState(false);
  const [hoverOpen, setHoverOpen] = useState(false);
  const open = clickOpen || hoverOpen;
  function close(): void {
    setClickOpen(false);
    setHoverOpen(false);
  }
  useEffect(() => {
    if (!open) return;
    function handlePointerDown(event: MouseEvent): void {
      const node = event.target;
      if (node instanceof Node && !containerRef.current?.contains(node)) {
        setClickOpen(false);
        setHoverOpen(false);
      }
    }
    function handleKeyDown(event: KeyboardEvent): void {
      if (event.key === "Escape") {
        setClickOpen(false);
        setHoverOpen(false);
      }
    }
    document.addEventListener("mousedown", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handlePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [containerRef, open]);
  return {
    open,
    close,
    onMouseEnter: () => {
      setHoverOpen(true);
    },
    onMouseLeave: () => {
      setHoverOpen(false);
    },
    onToggle: () => {
      if (clickOpen) {
        setClickOpen(false);
        setHoverOpen(false);
      } else {
        setClickOpen(true);
      }
    },
  };
}

function NavGroupDropdown({
  label,
  active,
  children,
}: {
  label: string;
  active: boolean;
  children: (open: boolean, close: () => void) => ReactElement;
}): ReactElement {
  const containerRef = useRef<HTMLDivElement>(null);
  const menu = useDropdownMenu(containerRef);
  return (
    <div
      ref={containerRef}
      className="app-nav-group"
      data-open={menu.open ? "true" : undefined}
      onMouseEnter={menu.onMouseEnter}
      onMouseLeave={menu.onMouseLeave}
    >
      <button
        type="button"
        className="app-nav-trigger"
        data-active={active ? "true" : undefined}
        aria-expanded={menu.open}
        aria-haspopup="menu"
        onClick={menu.onToggle}
      >
        <span>{label}</span>
        <ChevronIcon />
      </button>
      <div className="app-nav-dropdown-wrap">
        <div className="app-nav-dropdown">{children(menu.open, menu.close)}</div>
      </div>
    </div>
  );
}

function ChevronIcon(): ReactElement {
  return (
    <svg className="app-nav-chevron" viewBox="0 0 12 12" aria-hidden="true" focusable="false">
      <path
        d="M3 4.5L6 7.5L9 4.5"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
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

function renderVersionFooter(pathname: string, client: HealthClient): ReactElement | null {
  if (pathname === "/change-password") return null;
  return <VersionFooter client={client} />;
}
