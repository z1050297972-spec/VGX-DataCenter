// 账号导航规则（06），只负责站内回跳和权限路由，不读写 cookie 或浏览器持久存储。
import { redirect } from "@tanstack/react-router";
import { ACCOUNT_STALE_TIME_MS, fetchCurrentAccount } from "../api/accounts";
import { toFailureView } from "../api/problems";
import type { HealthClient } from "../api/client";
import type { Account } from "../api/accounts";
import type { QueryClient } from "@tanstack/react-query";

/** 管理员页面的唯一清单（06/07），导航守卫与聚焦后的布局复核共用，避免权限入口漂移。 */
export const ADMINISTRATOR_PAGE_PATHS: ReadonlySet<string> = new Set([
  "/accounts",
  "/audit/operations",
  "/audit/logins",
]);

/** 当前应用的身份查询键；登出清空整个 QueryClient，不能跨账号复用。 */
export const ACCOUNT_QUERY_KEY = ["current-account"] as const;

/** 路由守卫的可注入输入，真实导航由 TanStack Router 完成，测试用内存 history。 */
export interface AccountGuardInput {
  /** 类型化客户端，必填、无默认。 */
  client: HealthClient;
  /** 当前 pathname+search+hash，必填；不得包含 origin 或凭据。 */
  destination: string;
  /** 管理员页面为 true，普通页面 false；必填。 */
  administratorOnly: boolean;
  /** 路由加载的取消信号，必填。 */
  signal: AbortSignal;
  /** 可选的应用查询缓存；提供时同步读写 ACCOUNT_QUERY_KEY，消除首屏串行二次请求。 */
  queryClient?: QueryClient;
}

/** 统一未登录跳转的依赖，禁止硬编码 window.location 造成测试不可控。 */
export interface UnauthorizedNavigation {
  /** 当前查询缓存，必填；账号切换时清空旧身份、列表及报错详情。 */
  queryClient: QueryClient;
  /** 当前站内位置，必填；登录页自身不作为回跳地址。 */
  currentPath: string;
  /** 用 TanStack Router replace 执行站内跳转；必填，不接受外部 URL。 */
  replace: (path: string) => void;
}

interface CachedGuardAccount {
  account: Account;
  at: number;
  generation: number;
}

const guardAccountCache = new WeakMap<HealthClient, CachedGuardAccount>();
// 按客户端与 QueryClient 实例隔离记录刚确认未登录的时间戳，避免跨测试串扰并消除跳 /login 后的重复 401。
const recentUnauthenticatedAt = new WeakMap<HealthClient, number>();
const recentUnauthenticatedQueryAt = new WeakMap<QueryClient, number>();
const RECENT_UNAUTHENTICATED_TTL_MS = 1500;
let guardCacheGeneration = 0;

/**
 * 检查当前应用实例是否刚刚由路由守卫或 401 处理确认过未登录，防止跳到 /login 后重复请求 /api/auth/me。
 */
export function consumeRecentUnauthenticated(
  client: HealthClient,
  queryClient?: QueryClient,
): boolean {
  const recordedAt = Math.max(
    recentUnauthenticatedAt.get(client) ?? 0,
    queryClient ? (recentUnauthenticatedQueryAt.get(queryClient) ?? 0) : 0,
  );
  if (recordedAt === 0) return false;
  return Date.now() - recordedAt < RECENT_UNAUTHENTICATED_TTL_MS;
}

/**
 * 立即清空路由守卫的短期身份缓存（登录、登出、改密或收到 401 时调用）。
 *
 * @returns 无。
 * @throws 无。
 * @sideEffects 递增内存缓存代数，使下一次路由导航重新拉取 /api/auth/me。
 * @timeSemantics 同步更新，无网络请求。
 */
export function invalidateAccountGuardCache(): void {
  guardCacheGeneration += 1;
}

/**
 * 校验登录后的站内回跳目标。
 *
 * @param value - 未信任的 search 参数，允许任意值、undefined 或重复参数数组。
 * @returns 仅以单个 / 开头的站内路径；拒绝协议相对、反斜杠、登录/改密循环地址或超长文本，回退 /。
 * @throws 无。非法目标一律回退 /。
 * @sideEffects 无；不导航、不发请求、不写浏览器存储。
 * @timeSemantics 同步校验，无时钟或重试。
 */
export function safeReturnTo(value: unknown): string {
  if (typeof value !== "string" || value.length > 2048) return "/";
  if (!/^\/(?:[^/\\]|$)/u.test(value) || value.includes("\\")) return "/";
  const [head = ""] = value.split(/[?#]/u);
  const pathname = head.replace(/\/$/u, "");
  return pathname === "/login" || pathname === "/change-password" ? "/" : value;
}

/**
 * 同步更新路由守卫的短期身份缓存（供身份 Query 刷新成功后回填）。
 *
 * @param client - 当前应用同源客户端。
 * @param account - 最新核验通过的账号快照。
 * @returns 无。
 * @throws 无。
 * @sideEffects 更新内存 WeakMap 中的身份快照与时间戳。
 * @timeSemantics 同步更新，有效期受 ACCOUNT_STALE_TIME_MS 控制。
 */
export function syncGuardAccountCache(client: HealthClient, account: Account): void {
  guardAccountCache.set(client, {
    account,
    at: Date.now(),
    generation: guardCacheGeneration,
  });
}

/**
 * 将已核验身份同时写入路由守卫缓存与 TanStack Query 缓存，避免首屏或登录后再次串行请求 /api/auth/me。
 *
 * @param client - 当前应用同源客户端。
 * @param queryClient - 可选的 TanStack Query 缓存实例。
 * @param account - 已核验通过的账号快照。
 * @returns 无。
 * @throws 无。
 * @sideEffects 写入内存守卫缓存及 ACCOUNT_QUERY_KEY 查询数据，不写浏览器持久存储。
 * @timeSemantics 同步更新，遵循 ACCOUNT_STALE_TIME_MS 新鲜期。
 */
export function cacheAuthenticatedAccount(
  client: HealthClient,
  queryClient: QueryClient | undefined,
  account: Account,
): void {
  recentUnauthenticatedAt.delete(client);
  if (queryClient) recentUnauthenticatedQueryAt.delete(queryClient);
  syncGuardAccountCache(client, account);
  queryClient?.setQueryData(ACCOUNT_QUERY_KEY, account);
}

// 复用短时身份缓存与 Query 缓存，消除首屏路由守卫与布局挂载之间的二次 /api/auth/me 瀑布流。
function readGuardedAccount(input: AccountGuardInput): Promise<Account> {
  const cached = guardAccountCache.get(input.client);
  if (input.queryClient) {
    const queryState = input.queryClient.getQueryState<Account>(ACCOUNT_QUERY_KEY);
    if (
      (!cached || cached.generation === guardCacheGeneration) &&
      queryState?.status === "success" &&
      !queryState.isInvalidated &&
      queryState.data !== undefined &&
      Date.now() - queryState.dataUpdatedAt < ACCOUNT_STALE_TIME_MS
    ) {
      return Promise.resolve(queryState.data);
    }
  } else if (
    cached &&
    cached.generation === guardCacheGeneration &&
    Date.now() - cached.at < ACCOUNT_STALE_TIME_MS
  ) {
    return Promise.resolve(cached.account);
  }
  return fetchCurrentAccount({
    client: input.client,
    payload: undefined,
    signal: input.signal,
  }).then((account) => {
    cacheAuthenticatedAccount(input.client, input.queryClient, account);
    return account;
  });
}

/**
 * 在受保护页面加载前核验身份和角色，不再因为 must_change_password 强制拦阻所有页面。
 *
 * @param input - 路由守卫输入，字段见 AccountGuardInput。
 * @returns 已登录且满足页面权限的 Account；缓存未过期时直接复用，否则请求 /api/auth/me。
 * @throws TanStack Router redirect：401 去 /login?returnTo=安全目标；成员访问管理员页面去 / 并显示权限提示。
 * @sideEffects 最多一次身份 GET，并在提供 queryClient 时同步填充 ACCOUNT_QUERY_KEY；路由取消时取消请求并忽略迟到结果。
 * @timeSemantics 使用 ACCOUNT_TIMEOUT_MS 与 ACCOUNT_STALE_TIME_MS 缓存，不轮询、不重试。
 */
export function guardAccountRoute(input: AccountGuardInput): Promise<Account> {
  return readGuardedAccount(input)
    .then((account) => {
      if (input.administratorOnly && account.role !== "administrator")
        routeRedirect("/?permission=denied");
      return account;
    })
    .catch((error: unknown) => {
      const failure = toFailureView(error);
      if (failure.kind === "problem" && failure.problem.status === 401) {
        invalidateAccountGuardCache();
        const now = Date.now();
        recentUnauthenticatedAt.set(input.client, now);
        if (input.queryClient) recentUnauthenticatedQueryAt.set(input.queryClient, now);
        input.queryClient?.removeQueries({ queryKey: ACCOUNT_QUERY_KEY });
        routeRedirect("/login?returnTo=" + encodeURIComponent(safeReturnTo(input.destination)));
      }
      throw error;
    });
}

/**
 * 将任意接口的 401 汇合为一次清缓存和登录导航。
 *
 * @param input - 内存 QueryClient、当前位置和 replace 回调，不可缺失。
 * @returns 无；已经在登录页时不再次跳转，保留登录错误卡片；否则回跳目标经 safeReturnTo。
 * @throws 无。并发 401 合并，不把原始服务端异常作为导航参数。
 * @sideEffects 取消并清空所有旧账号查询、路由身份缓存和 mutation；使用 replace 导航，不写浏览器持久存储。
 * @timeSemantics 同步请求导航；清理期间忽略迟到响应，不自动重试登录。
 */
export function handleUnauthorized(input: UnauthorizedNavigation): void {
  if (pendingNavigation.has(input.queryClient)) return;
  pendingNavigation.add(input.queryClient);
  try {
    invalidateAccountGuardCache();
    recentUnauthenticatedQueryAt.set(input.queryClient, Date.now());
    void input.queryClient.cancelQueries().catch(() => undefined);
    input.queryClient.clear();
    if (input.currentPath.split(/[?#]/u)[0] !== "/login") {
      input.replace("/login?returnTo=" + encodeURIComponent(safeReturnTo(input.currentPath)));
    }
  } catch {
    /* 导航适配器失效也不能把异常或敏感位置带到页面。 */
  } finally {
    queueMicrotask(() => {
      if (input.queryClient.getQueryData<Account>(ACCOUNT_QUERY_KEY) === undefined) {
        input.queryClient.clear();
      }
      pendingNavigation.delete(input.queryClient);
    });
  }
}

// 同一批未授权响应只导航一次；下一任务重新允许，避免新登录后永远不能退出。
const pendingNavigation = new WeakSet<QueryClient>();

// TanStack Router 用 Response 控制导航，不是供错误视图展示的异常。
function routeRedirect(href: string): never {
  // eslint-disable-next-line @typescript-eslint/only-throw-error -- TanStack Router 要求抛出 redirect 返回的 Response 来中断页面加载。
  throw redirect({ href });
}
