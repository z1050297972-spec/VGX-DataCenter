// 存储盘页面契约清单（10、L3）；路由行为经内存history与真实router验证。
import { formatDateTime } from "../time";
import { describe, it, expect, vi } from "vitest";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { focusManager, onlineManager } from "@tanstack/react-query";
import { mountPage } from "../scheduling/pageTestSupport";
import { account, problemResponse } from "../accounts/testSupport";
import type { Account } from "../api/accounts";
import type {
  HostMounts,
  RootPermissions,
  ScanIgnores,
  StorageProbeResult,
  StorageRootImpact,
  StorageRoots,
} from "../api/storage";
import type { FetchImplementation } from "../api/client";
import { storageRoots } from "./testSupport";
import { ACCOUNT_QUERY_KEY } from "../accounts/runtime";
import { completedJob, job as runningJobSample } from "../jobs/testSupport";

function transport(
  snapshot: () => StorageRoots = () => storageRoots,
  identity: () => Account = () => account,
): FetchImplementation {
  return (request) =>
    Promise.resolve(
      Response.json(
        new URL(request.url).pathname === "/api/auth/me"
          ? identity()
          : new URL(request.url).pathname === "/api/storage-roots"
            ? snapshot()
            : { status: "ok" },
      ),
    );
}

describe("存储盘页面", () => {
  // 验证接入说明默认收起，展开后保留宿主机 fstab 挂载示例并改为页面检测与免重启登记，不再出现旧 config.toml/重启步骤。
  it("NAS 接入流程默认收起，点开后显示 fstab 挂载指引及页面免重启登记说明", async () => {
    const page = mountPage("/storage-roots", transport());
    try {
      const panel = await screen.findByRole("button", { name: "NAS 接入流程" });
      expect(panel.getAttribute("aria-expanded")).toBe("false");
      fireEvent.click(panel);
      expect(panel.getAttribute("aria-expanded")).toBe("true");
      expect(
        screen.getByText(
          "192.168.0.247:/volume1/rdp-dataset  /mnt/nas_platform  nfs  rw,vers=3,noatime,hard,_netdev,nofail  0  0",
          { normalizer: (text) => text },
        ),
      ).toBeTruthy();
      expect(
        screen.getByText(
          "192.168.0.247:/volume1/rdp-model  /mnt/nas_model  nfs  rw,vers=3,noatime,hard,_netdev,nofail  0  0",
          { normalizer: (text) => text },
        ),
      ).toBeTruthy();
      expect(screen.getByText("用途选择与模型权重存储盘说明")).toBeTruthy();
      expect(screen.getByText(/免重启即时生效/)).toBeTruthy();
      expect(screen.queryByText(/config\.toml/)).toBeNull();
      expect(screen.queryByText(/systemctl --user restart/)).toBeNull();
    } finally {
      page.close();
    }
  });
  // 验证所有登录账号能通过菜单及直达路由进入，未登录遵循守卫跳转。
  it("成员与管理员均能从菜单打开 /storage-roots，未登录回登录页", async () => {
    for (const role of ["member", "administrator"] as const) {
      const page = mountPage(
        "/",
        transport(undefined, () => ({ ...account, role })),
      );
      try {
        fireEvent.click(await screen.findByRole("link", { name: "存储盘" }));
        expect(await screen.findByRole("heading", { name: "存储盘" })).toBeTruthy();
        expect(page.router.state.location.pathname).toBe("/storage-roots");
      } finally {
        page.close();
      }
    }
    const page = mountPage("/storage-roots", () => Promise.resolve(problemResponse(401)));
    try {
      await waitFor(() => {
        expect(page.router.state.location.pathname).toBe("/login");
      });
    } finally {
      page.close();
    }
  });
  // 验证展示使用生成模型字段，在线无原因，许可是平台登记值。
  it("按配置顺序显示名字、路径、只读或可写、在线状态和浏览器本地检查时间", async () => {
    const first = storageRoots.items[0];
    if (!first) throw new Error("测试样本缺失");
    const page = mountPage(
      "/storage-roots",
      transport(() => ({
        items: [first, { ...first, name: "writable", path: "/fake/write", writable: true }],
      })),
    );
    try {
      await screen.findByText("disk");
      const rows = screen.getAllByRole("row");
      expect(within(rows[1] as HTMLElement).getByText("只读")).toBeTruthy();
      expect(within(rows[2] as HTMLElement).getByText("可写")).toBeTruthy();
      expect(screen.getByText("/fake/disk")).toBeTruthy();
      expect(screen.getAllByText("在线")).toHaveLength(2);
      expect(screen.getAllByText(formatDateTime(first.checked_at))).toHaveLength(2);
    } finally {
      page.close();
    }
  });
  // 验证三种原因各自展示，不把不响应和没挂载混为一谈。
  it("not_mounted 显示没挂载", async () => {
    const page = mountPage(
      "/storage-roots",
      transport(() => ({
        items: storageRoots.items.map((item) => ({
          ...item,
          online: false,
          reason: "not_mounted",
        })),
      })),
    );
    try {
      expect(await screen.findByText("没挂载")).toBeTruthy();
    } finally {
      page.close();
    }
  });
  it("source_mismatch 显示挂错了盘", async () => {
    const page = mountPage(
      "/storage-roots",
      transport(() => ({
        items: storageRoots.items.map((item) => ({
          ...item,
          online: false,
          reason: "source_mismatch",
        })),
      })),
    );
    try {
      expect(await screen.findByText("挂错了盘")).toBeTruthy();
    } finally {
      page.close();
    }
  });
  it("timeout 显示超时，并说明本页挂载核对不能发现访问超时", async () => {
    const page = mountPage(
      "/storage-roots",
      transport(() => ({
        items: storageRoots.items.map((item) => ({ ...item, online: false, reason: "timeout" })),
      })),
    );
    try {
      expect(await screen.findByText("超时")).toBeTruthy();
      expect(screen.getByText(/访问是否超时，请查看作业检查结果/)).toBeTruthy();
    } finally {
      page.close();
    }
  });
  // 验证查询节奏由显式动作决定，不因聚焦、重连或时间流逝重查。
  it("进入页面检查一次，重新检查按钮只发一次GET，请求中按钮禁用", async () => {
    let calls = 0;
    let finish: ((response: Response) => void) | undefined;
    const fallback = transport();
    const page = mountPage("/storage-roots", (request) => {
      if (new URL(request.url).pathname !== "/api/storage-roots") return fallback(request);
      calls += 1;
      return calls === 1
        ? Promise.resolve(Response.json(storageRoots))
        : new Promise<Response>((resolve) => {
            finish = resolve;
          });
    });
    try {
      await screen.findByText("disk");
      expect(calls).toBe(1);
      const button = screen.getByRole("button", { name: "重新检查" });
      fireEvent.click(button);
      await waitFor(() => {
        expect(calls).toBe(2);
        expect(button).toHaveProperty("disabled", true);
      });
      fireEvent.click(button);
      expect(calls).toBe(2);
      await act(async () => {
        finish?.(Response.json(storageRoots));
        await Promise.resolve();
      });
      await waitFor(() => {
        expect(button).toHaveProperty("disabled", false);
      });
    } finally {
      page.close();
    }
  });
  it("不轮询、不重试、不在聚焦或重连时自动请求，离页重入重新检查", async () => {
    let calls = 0;
    const fallback = transport();
    const page = mountPage("/storage-roots", (request) => {
      if (new URL(request.url).pathname !== "/api/storage-roots") return fallback(request);
      calls += 1;
      return Promise.resolve(calls === 2 ? problemResponse(502) : Response.json(storageRoots));
    });
    try {
      await screen.findByText("disk");
      await waitFor(() => {
        expect(screen.getByRole("button", { name: "重新检查" })).toHaveProperty("disabled", false);
      });
      vi.useFakeTimers();
      await act(async () => {
        focusManager.setFocused(false);
        focusManager.setFocused(true);
        onlineManager.setOnline(false);
        onlineManager.setOnline(true);
        await vi.advanceTimersByTimeAsync(60_000);
      });
      expect(calls).toBe(1);
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "重新检查" }));
        await vi.advanceTimersByTimeAsync(60_000);
      });
      expect(calls).toBe(2);
      vi.useRealTimers();
      await act(() => page.router.navigate({ to: "/" }));
      await act(() => page.router.navigate({ to: "/storage-roots" }));
      await waitFor(() => {
        expect(calls).toBe(3);
      });
    } finally {
      page.close();
      vi.useRealTimers();
      focusManager.setFocused(undefined);
      onlineManager.setOnline(true);
    }
  });
  // 验证失败不能伪装成新的在线结果，旧时刻始终可识别。
  it("失败由DiagnosticCard展示，保留旧数据及原时刻，成功后更新检查时间", async () => {
    let calls = 0;
    const fallback = transport();
    const page = mountPage("/storage-roots", (request) => {
      if (new URL(request.url).pathname !== "/api/storage-roots") return fallback(request);
      calls += 1;
      return Promise.resolve(
        calls === 2
          ? problemResponse(502)
          : Response.json(
              calls === 1
                ? storageRoots
                : {
                    items: storageRoots.items.map((item) => ({
                      ...item,
                      checked_at: "2026-10-27T12:01:00Z",
                    })),
                  },
            ),
      );
    });
    try {
      await screen.findByText("disk");
      const button = screen.getByRole("button", { name: "重新检查" });
      fireEvent.click(button);
      expect(await screen.findByRole("alert")).toBeTruthy();
      expect(screen.getByText("disk")).toBeTruthy();
      expect(screen.getByText(formatDateTime("2026-10-27T12:00:00Z"))).toBeTruthy();
      fireEvent.click(button);
      expect(await screen.findByText(formatDateTime("2026-10-27T12:01:00Z"))).toBeTruthy();
      expect(screen.queryByRole("alert")).toBeNull();
    } finally {
      page.close();
    }
  });
  it("空items显示未登记存储盘，初始请求显示加载状态", async () => {
    let finish: ((response: Response) => void) | undefined;
    const fallback = transport();
    const page = mountPage("/storage-roots", (request) =>
      new URL(request.url).pathname === "/api/storage-roots"
        ? new Promise<Response>((resolve) => {
            finish = resolve;
          })
        : fallback(request),
    );
    try {
      expect(await screen.findByRole("status")).toHaveProperty("textContent", "正在检查");
      expect(screen.queryByText("未登记存储盘")).toBeNull();
      await act(async () => {
        finish?.(Response.json({ items: [] }));
        await Promise.resolve();
      });
      expect(await screen.findByText("未登记存储盘")).toBeTruthy();
      expect(screen.queryByRole("status")).toBeNull();
    } finally {
      page.close();
    }
  });
  // 验证账号隔离与迟到响应，避免上个账号的请求覆盖当前界面。
  it("换号或卸载取消请求并清缓存，迟到响应被忽略，401统一回登录", async () => {
    let identity = account;
    let unauthorized = false;
    let signedOut = false;
    const requests: Request[] = [];
    const finishes: ((response: Response) => void)[] = [];
    const fallback = transport(undefined, () => identity);
    const page = mountPage("/storage-roots", (request) => {
      if (signedOut && new URL(request.url).pathname === "/api/auth/me")
        return Promise.resolve(problemResponse(401));
      if (new URL(request.url).pathname !== "/api/storage-roots") return fallback(request);
      requests.push(request);
      if (unauthorized) {
        signedOut = true;
        return Promise.resolve(problemResponse(401));
      }
      if (requests.length === 2)
        return Promise.resolve(
          Response.json({
            items: storageRoots.items.map((item) => ({ ...item, name: "new-account-root" })),
          }),
        );
      return new Promise<Response>((resolve) => {
        finishes.push(resolve);
      });
    });
    try {
      await waitFor(() => {
        expect(requests).toHaveLength(1);
      });
      identity = { ...account, account_id: "42", display_name: "另一成员", role: "member" };
      await act(() => page.cache.invalidateQueries({ queryKey: ACCOUNT_QUERY_KEY }));
      await screen.findByText("new-account-root");
      expect(requests[0]?.signal.aborted).toBe(true);
      await act(async () => {
        finishes[0]?.(Response.json(storageRoots));
        await Promise.resolve();
      });
      expect(screen.queryByText("disk")).toBeNull();
      await waitFor(() => {
        expect(page.cache.getQueryData(["storage-roots", account.account_id])).toBeUndefined();
      });
      fireEvent.click(screen.getByRole("button", { name: "重新检查" }));
      await waitFor(() => {
        expect(requests).toHaveLength(3);
      });
      await act(() => page.router.navigate({ to: "/" }));
      expect(requests[2]?.signal.aborted).toBe(true);
      await act(async () => {
        finishes[1]?.(Response.json(storageRoots));
        await Promise.resolve();
      });
      unauthorized = true;
      await act(() => page.router.navigate({ to: "/storage-roots" }));
      fireEvent.click(await screen.findByRole("button", { name: "重新检查" }));
      await waitFor(() => {
        expect(page.router.state.location.pathname).toBe("/login");
      });
      expect(page.cache.getQueryData(["storage-roots", "42"])).toBeUndefined();
    } finally {
      page.close();
      for (const finish of finishes) finish(Response.json(storageRoots));
    }
  });
  // 验证页面不引入search语义；真实router接受直达和刷新，不依赖手工URL解析。
  it("真实router下 /storage-roots 直达与刷新可用，无search参数", async () => {
    for (const label of ["direct", "reloaded"]) {
      const page = mountPage(
        "/storage-roots",
        transport(() => ({ items: storageRoots.items.map((item) => ({ ...item, name: label })) })),
      );
      try {
        expect(await screen.findByText(label)).toBeTruthy();
        expect(page.router.state.location.pathname).toBe("/storage-roots");
        expect(page.router.state.location.search).toEqual({});
      } finally {
        page.close();
      }
    }
  });

  // 验证普通成员视角仅展示清爽只读列表（用途、挂载方式、有效权限），不展示任何管理操作、探针面板或路径迁移横幅。
  it("普通成员仅见有权访问的只读清单，含用途、挂载方式与自身有效权限，且无管理按钮与探针面板", async () => {
    const base = storageRoots.items[0];
    if (!base) throw new Error("测试样本缺失");
    const memberRoots: StorageRoots = {
      items: [
        {
          ...base,
          name: "nas_models",
          path: "/mnt/nas/models",
          writable: true,
          usage_kind: "model_weights",
          mount_kind: "nfs",
          effective_permission: "read_write",
          has_pending_path_migration: true,
          pending_migration_old_path: "/old/models",
          pending_migration_new_path: "/mnt/nas/models",
        },
        {
          ...base,
          name: "local_ro",
          path: "/data/local",
          writable: false,
          usage_kind: "mixed",
          mount_kind: "local",
          effective_permission: "read",
        },
      ],
    };
    const page = mountPage(
      "/storage-roots",
      transport(
        () => memberRoots,
        () => ({ ...account, role: "member", display_name: "普通成员" }),
      ),
    );
    try {
      expect(await screen.findByText("nas_models")).toBeTruthy();
      expect(screen.getByText("模型权重")).toBeTruthy();
      expect(screen.getByText("NFS")).toBeTruthy();
      expect(screen.getByText("读写")).toBeTruthy();
      expect(screen.getByText("混合")).toBeTruthy();
      expect(screen.getByText("本地目录")).toBeTruthy();
      expect(screen.getByText("只读")).toBeTruthy();
      expect(screen.queryByRole("button", { name: "添加存储盘" })).toBeNull();
      expect(screen.queryByRole("button", { name: "检测挂载路径" })).toBeNull();
      expect(screen.queryByRole("button", { name: "编辑" })).toBeNull();
      expect(screen.queryByRole("button", { name: "访问权限" })).toBeNull();
      expect(screen.queryByRole("button", { name: "扫描忽略" })).toBeNull();
      expect(screen.queryByRole("button", { name: "删除" })).toBeNull();
      expect(screen.queryByText(/待处理的路径迁移/)).toBeNull();
    } finally {
      page.close();
    }
  });

  // 验证管理员 5 项可视化探针：事前 5 项清单、宿主机已挂载盘选择、红/黄/绿亮灯与系统盘本地目录风险确认及一键带入添加表单。
  it("管理员 5 项可视化探针支持宿主机挂载盘选择、黄灯风险勾选、红灯拦截与绿灯一键带入新建", async () => {
    const base = storageRoots.items[0];
    if (!base) throw new Error("测试样本缺失");
    const hostMounts: HostMounts = {
      items: [
        {
          mount_point: "/mnt/nas",
          mount_kind: "nfs",
          source: "192.168.0.247:/volume1/rdp",
          filesystem: "nfs",
          read_only: false,
          is_autofs_stacked: false,
          uuid: null,
          nfs_export: "192.168.0.247:/volume1/rdp",
          registered_roots: ["disk"],
        },
        {
          mount_point: "/mnt/nvme2",
          mount_kind: "ext4",
          source: "/dev/nvme1n1p1",
          filesystem: "ext4",
          read_only: false,
          is_autofs_stacked: false,
          uuid: "uuid-nvme-2",
          nfs_export: null,
          registered_roots: [],
        },
      ],
    };
    let probeMode: "warn_local" | "fail_conflict" | "pass_nfs" = "warn_local";
    const createBodies: unknown[] = [];

    const page = mountPage("/storage-roots", async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/auth/me") return Response.json(account);
      if (url.pathname === "/api/storage-roots" && request.method === "GET")
        return Response.json(storageRoots);
      if (url.pathname === "/api/storage-roots/host-mounts") return Response.json(hostMounts);
      if (url.pathname === "/api/storage-roots/probe" && request.method === "POST") {
        const result: StorageProbeResult =
          probeMode === "warn_local"
            ? {
                path: "/tmp/local_dir",
                normalized_path: "/tmp/local_dir",
                overall_status: "warn",
                can_submit: true,
                requires_local_dir_ack: true,
                mount_kind: "local",
                mount_point: null,
                is_subdirectory: false,
                uuid: null,
                nfs_export: null,
                is_autofs_stacked: false,
                is_read_only_mount: false,
                checks: [
                  { key: "exists", label: "目录是否存在", status: "pass", message: "目录存在" },
                  {
                    key: "mount_identity",
                    label: "是否挂载成功",
                    status: "warn",
                    message: "落在系统盘 / 本地目录",
                    hint: "若刚执行 mount 请检查挂载是否生效",
                  },
                  {
                    key: "mount_health",
                    label: "挂载方式与响应",
                    status: "pass",
                    message: "响应正常",
                  },
                  { key: "writable", label: "实际写入权限", status: "skip", message: "只读根跳过" },
                  {
                    key: "path_conflict",
                    label: "路径冲突预检",
                    status: "pass",
                    message: "无冲突",
                  },
                ],
              }
            : probeMode === "fail_conflict"
              ? {
                  path: "/fake/disk/sub",
                  normalized_path: "/fake/disk/sub",
                  overall_status: "fail",
                  can_submit: false,
                  requires_local_dir_ack: false,
                  mount_kind: "ext4",
                  mount_point: "/fake/disk",
                  is_subdirectory: true,
                  uuid: "uuid-1",
                  nfs_export: null,
                  is_autofs_stacked: false,
                  is_read_only_mount: false,
                  checks: [
                    { key: "exists", label: "目录是否存在", status: "pass", message: "目录存在" },
                    {
                      key: "mount_identity",
                      label: "是否挂载成功",
                      status: "pass",
                      message: "ext4 正常",
                    },
                    {
                      key: "mount_health",
                      label: "挂载方式与响应",
                      status: "pass",
                      message: "响应正常",
                    },
                    { key: "writable", label: "实际写入权限", status: "skip", message: "跳过" },
                    {
                      key: "path_conflict",
                      label: "路径冲突预检",
                      status: "fail",
                      message: "与已有存储盘 disk 发生父子嵌套",
                      hint: "请改用非嵌套兄弟目录",
                    },
                  ],
                }
              : {
                  path: "/mnt/nas/rdp_datasets",
                  normalized_path: "/mnt/nas/rdp_datasets",
                  overall_status: "pass",
                  can_submit: true,
                  requires_local_dir_ack: false,
                  mount_kind: "nfs",
                  mount_point: "/mnt/nas",
                  is_subdirectory: true,
                  uuid: null,
                  nfs_export: "192.168.0.247:/volume1/rdp",
                  is_autofs_stacked: false,
                  is_read_only_mount: false,
                  checks: [
                    { key: "exists", label: "目录是否存在", status: "pass", message: "目录存在" },
                    {
                      key: "mount_identity",
                      label: "是否挂载成功",
                      status: "pass",
                      message: "NFS 挂载有效",
                    },
                    {
                      key: "mount_health",
                      label: "挂载方式与响应",
                      status: "pass",
                      message: "响应正常",
                    },
                    {
                      key: "writable",
                      label: "实际写入权限",
                      status: "pass",
                      message: "具备实际写权限",
                    },
                    {
                      key: "path_conflict",
                      label: "路径冲突预检",
                      status: "pass",
                      message: "无路径冲突",
                    },
                  ],
                };
        return Response.json(result);
      }
      if (url.pathname === "/api/storage-roots" && request.method === "POST") {
        const body: unknown = await request.json();
        createBodies.push(body);
        return Response.json(
          {
            root: { ...base, name: "nas_datasets", path: "/mnt/nas/rdp_datasets", writable: true },
            rescan_job_id: "501",
            downgraded_member_count: 0,
            pending_migration: null,
          },
          { status: 201 },
        );
      }
      return Response.json({ status: "ok" });
    });

    try {
      await screen.findByText("disk");
      const checklist = screen.getByRole("list", { name: "挂载路径 5 项检查清单" });
      expect(within(checklist).getByText("1. 目录是否存在")).toBeTruthy();
      expect(within(checklist).getByText("5. 路径冲突预检")).toBeTruthy();

      // 下拉按需加载宿主机已挂载盘并标注已登记/未登记。
      fireEvent.click(screen.getByRole("button", { name: "刷新已挂载盘" }));
      fireEvent.mouseDown(screen.getByRole("combobox", { name: "从宿主机已挂载盘选择" }));
      expect(await screen.findByText(/\/mnt\/nas.*已登记（disk）/)).toBeTruthy();
      expect(screen.getByText(/\/mnt\/nvme2.*未登记/)).toBeTruthy();

      // 黄灯系统盘本地目录：未勾选知情确认时禁止一键带入，勾选后解锁。
      fireEvent.change(screen.getByLabelText("待检测挂载路径"), {
        target: { value: "/tmp/local_dir" },
      });
      fireEvent.click(screen.getByRole("button", { name: "检测挂载路径" }));
      expect(await screen.findByText(/排查建议：若刚执行 mount 请检查挂载是否生效/)).toBeTruthy();
      const applyBtn = screen.getByRole("button", { name: "一键带入添加存储盘" });
      expect(applyBtn).toHaveProperty("disabled", true);
      fireEvent.click(screen.getByLabelText(/我已知晓系统盘本地目录风险/));
      expect(applyBtn).toHaveProperty("disabled", false);

      // 红灯路径冲突：一键带入始终禁用。
      probeMode = "fail_conflict";
      fireEvent.change(screen.getByLabelText("待检测挂载路径"), {
        target: { value: "/fake/disk/sub" },
      });
      fireEvent.click(screen.getByRole("button", { name: "检测挂载路径" }));
      expect(await screen.findByText(/与已有存储盘 disk 发生父子嵌套/)).toBeTruthy();
      expect(screen.getByRole("button", { name: "一键带入添加存储盘" })).toHaveProperty(
        "disabled",
        true,
      );

      // 绿灯 NFS 子目录：一键带入新建弹窗，自动回填路径、祖先 mount_point 与 nfs_export，并提交展示重扫作业号。
      probeMode = "pass_nfs";
      fireEvent.change(screen.getByLabelText("待检测挂载路径"), {
        target: { value: "/mnt/nas/rdp_datasets" },
      });
      fireEvent.click(screen.getByLabelText("计划登记为可写"));
      fireEvent.click(screen.getByRole("button", { name: "检测挂载路径" }));
      expect(await screen.findByText(/具备实际写权限/)).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "一键带入添加存储盘" }));

      const modal = await screen.findByRole("dialog");
      expect(within(modal).getByLabelText<HTMLInputElement>("存储盘路径").value).toBe(
        "/mnt/nas/rdp_datasets",
      );
      expect(within(modal).getByLabelText<HTMLInputElement>("挂载点").value).toBe("/mnt/nas");
      expect(within(modal).getByLabelText<HTMLInputElement>("NFS 导出来源").value).toBe(
        "192.168.0.247:/volume1/rdp",
      );
      fireEvent.change(within(modal).getByLabelText("存储盘名称"), {
        target: { value: "nas_datasets" },
      });
      fireEvent.click(within(modal).getByRole("button", { name: "确认添加存储盘" }));

      expect(await screen.findByText(/已自动提交扫描作业 #501/)).toBeTruthy();
      expect(createBodies[0]).toMatchObject({
        name: "nas_datasets",
        path: "/mnt/nas/rdp_datasets",
        mount_point: "/mnt/nas",
        nfs_export: "192.168.0.247:/volume1/rdp",
        uuid: null,
        writable: true,
        usage_kind: "dataset",
        default_member_permission: "read",
      });
    } finally {
      page.close();
    }
  });

  // 验证编辑/解绑弹窗的实时影响评估、活跃作业与模型引用阻断、可写改只读降权提醒与输入存储盘名称二次确认。
  it("管理员编辑与解绑弹窗展示影响评估、活跃作业阻断、不删磁盘声明并校验手动输入根名", async () => {
    const base = storageRoots.items[0];
    if (!base) throw new Error("测试样本缺失");
    const rootItem = {
      ...base,
      name: "nas_platform",
      path: "/mnt/nas_platform",
      writable: true,
      usage_kind: "mixed" as const,
      mount_kind: "nfs" as const,
      mount_point: "/mnt/nas_platform",
    };
    let impactData: StorageRootImpact = {
      root_name: "nas_platform",
      path: "/mnt/nas_platform",
      writable: true,
      usage_kind: "mixed",
      default_member_permission: "read",
      mount_kind: "nfs",
      mount_point: "/mnt/nas_platform",
      uuid: null,
      nfs_export: "192.168.0.247:/volume1/rdp",
      active_jobs: [{ job_id: "88", job_type: "download", status: "running" }],
      affected_dataset_count: 5,
      affected_dataset_ids: ["d1"],
      model_architectures: [{ arch_id: 1, name: "Pi0", slug: "pi0", status: "active" }],
      model_weights: [{ weight_id: 9, arch_id: 1, name: "v1", status: "ready" }],
      write_member_count: 3,
      scan_ignore_count: 1,
      pending_migration: null,
      can_delete: false,
      delete_block_reasons: ["存在活跃作业 #88"],
    };
    const patchBodies: unknown[] = [];
    const deleteUrls: string[] = [];

    const page = mountPage("/storage-roots", async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/auth/me") return Response.json(account);
      if (url.pathname === "/api/storage-roots" && request.method === "GET")
        return Response.json({ items: [rootItem] });
      if (url.pathname === "/api/storage-roots/nas_platform/impact")
        return Response.json(impactData);
      if (url.pathname === "/api/storage-roots/nas_platform" && request.method === "PATCH") {
        patchBodies.push(await request.json());
        return Response.json({
          root: { ...rootItem, path: "/mnt/nas_v2", writable: false },
          rescan_job_id: "602",
          downgraded_member_count: 3,
          pending_migration: null,
        });
      }
      if (url.pathname === "/api/storage-roots/nas_platform" && request.method === "DELETE") {
        deleteUrls.push(`${url.pathname}${url.search}`);
        return Response.json({
          deleted_name: "nas_platform",
          affected_dataset_count: 5,
          rescan_job_id: "603",
        });
      }
      return Response.json({ status: "ok" });
    });

    try {
      await screen.findByText("nas_platform");

      // 1) 编辑弹窗：活跃作业阻断修改路径/用途/可写改只读，同时展示降权成员人数。
      fireEvent.click(screen.getByRole("button", { name: "编辑" }));
      const editDialog = await screen.findByRole("dialog");
      expect(await within(editDialog).findByText(/#88（download · running）/)).toBeTruthy();
      expect(within(editDialog).getByText("受影响数据集：5")).toBeTruthy();
      fireEvent.click(within(editDialog).getByRole("switch", { name: "允许平台写入" }));
      expect(within(editDialog).getByText(/3 名普通成员的读写权限将同步降级为只读/)).toBeTruthy();
      expect(within(editDialog).getByRole("button", { name: "保存修改" })).toHaveProperty(
        "disabled",
        true,
      );
      fireEvent.click(within(editDialog).getByRole("button", { name: "取消" }));

      // 2) 无活跃作业但改路径触发高危二次确认：必须输入存储盘名解锁。
      impactData = {
        ...impactData,
        active_jobs: [],
        model_architectures: [],
        model_weights: [],
        can_delete: true,
        delete_block_reasons: [],
      };
      fireEvent.click(screen.getByRole("button", { name: "编辑" }));
      const editDialog2 = await screen.findByRole("dialog");
      await waitFor(() => {
        expect(within(editDialog2).queryByText(/#88/)).toBeNull();
      });
      await within(editDialog2).findByText("受影响数据集：5");
      fireEvent.change(within(editDialog2).getByLabelText("存储盘路径"), {
        target: { value: "/mnt/nas_v2" },
      });
      const saveBtn = within(editDialog2).getByRole("button", { name: "保存修改" });
      expect(saveBtn).toHaveProperty("disabled", true);
      fireEvent.change(within(editDialog2).getByLabelText("确认存储盘名称"), {
        target: { value: "nas_platform" },
      });
      await waitFor(() => {
        expect(saveBtn).toHaveProperty("disabled", false);
      });
      fireEvent.click(saveBtn);
      expect(await screen.findByText(/已自动提交扫描作业 #602/)).toBeTruthy();
      expect(patchBodies[0]).toMatchObject({
        path: "/mnt/nas_v2",
        confirm_root_name: "nas_platform",
      });

      // 3) 解绑弹窗：醒目声明绝不删磁盘文件，且需输入存储盘名方可确认。
      fireEvent.click(screen.getByRole("button", { name: "删除" }));
      const dialogs = await screen.findAllByRole("dialog");
      const delDialog = dialogs.find((el) =>
        within(el).queryByText("仅解绑平台登记，绝对不会删除磁盘上的任何真实文件"),
      );
      if (!delDialog) throw new Error("未找到解绑弹窗");
      const delBtn = within(delDialog).getByRole("button", { name: "确认解绑存储盘" });
      expect(delBtn).toHaveProperty("disabled", true);
      const confirmInput = await within(delDialog).findByLabelText("输入存储盘名称确认解绑");
      await waitFor(() => {
        expect(confirmInput).toHaveProperty("disabled", false);
      });
      fireEvent.change(confirmInput, {
        target: { value: "nas_platform" },
      });
      expect(delBtn).toHaveProperty("disabled", false);
      fireEvent.click(delBtn);
      expect(await screen.findByText(/已解绑存储盘 nas_platform/)).toBeTruthy();
      expect(deleteUrls).toEqual(["/api/storage-roots/nas_platform?confirm_name=nas_platform"]);
    } finally {
      page.close();
    }
  });

  // 验证按盘配人抽屉、扫描忽略抽屉与路径迁移横幅关闭提醒。
  it("管理员可管理路径迁移提醒、按盘配人权限抽屉与扫描忽略抽屉", async () => {
    const base = storageRoots.items[0];
    if (!base) throw new Error("测试样本缺失");
    let hasMigration = true;
    const rootItem = {
      ...base,
      name: "nas_rw",
      path: "/mnt/nas_new",
      writable: true,
      has_pending_path_migration: true,
      pending_migration_old_path: "/mnt/nas_old",
      pending_migration_new_path: "/mnt/nas_new",
      scan_ignore_count: 1,
    };
    const rootPerms: RootPermissions = {
      storage_root_name: "nas_rw",
      writable: true,
      default_member_permission: "read",
      items: [
        {
          account_id: "1",
          login_name: "admin",
          display_name: "管理员",
          role: "administrator",
          status: "enabled",
          explicit_permission: null,
          permission: "read_write",
          updated_at: null,
          updated_by_account_id: null,
        },
        {
          account_id: "2",
          login_name: "alice",
          display_name: "成员甲",
          role: "member",
          status: "enabled",
          explicit_permission: "read",
          permission: "read",
          updated_at: "2026-12-01T00:00:00Z",
          updated_by_account_id: "1",
        },
      ],
    };
    let ignores: ScanIgnores = {
      storage_root_name: "nas_rw",
      items: [
        {
          ignore_id: 10,
          storage_root_name: "nas_rw",
          rel_path: "legacy/tmp",
          created_at: "2026-12-01T00:00:00Z",
          created_by_account_id: "1",
        },
      ],
    };
    const permPutBodies: unknown[] = [];
    let dismissed = false;

    const page = mountPage("/storage-roots", async (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/auth/me") return Response.json(account);
      if (url.pathname === "/api/storage-roots")
        return Response.json({
          items: [{ ...rootItem, has_pending_path_migration: hasMigration }],
        });
      if (url.pathname === "/api/storage-roots/nas_rw/path-migration/dismiss") {
        dismissed = true;
        hasMigration = false;
        return Response.json({
          migration_id: 1,
          storage_root_name: "nas_rw",
          old_path: "/mnt/nas_old",
          new_path: "/mnt/nas_new",
          status: "dismissed",
          created_at: "2026-12-01T00:00:00Z",
          resolved_at: "2026-12-02T00:00:00Z",
        });
      }
      if (url.pathname === "/api/storage-roots/nas_rw/permissions" && request.method === "GET")
        return Response.json(rootPerms);
      if (url.pathname === "/api/storage-roots/nas_rw/permissions" && request.method === "PUT") {
        permPutBodies.push(await request.json());
        return Response.json(rootPerms);
      }
      if (url.pathname === "/api/storage-roots/nas_rw/scan-ignores" && request.method === "GET")
        return Response.json(ignores);
      if (url.pathname === "/api/storage-roots/nas_rw/scan-ignores" && request.method === "POST") {
        const body = (await request.json()) as { rel_path: string };
        const added = {
          ignore_id: 11,
          storage_root_name: "nas_rw",
          rel_path: body.rel_path,
          created_at: "2026-12-02T00:00:00Z",
          created_by_account_id: "1",
        };
        ignores = { ...ignores, items: [...ignores.items, added] };
        return Response.json(added, { status: 201 });
      }
      if (
        url.pathname === "/api/storage-roots/nas_rw/scan-ignores/10" &&
        request.method === "DELETE"
      ) {
        ignores = { ...ignores, items: ignores.items.filter((item) => item.ignore_id !== 10) };
        return new Response(null, { status: 204 });
      }
      return Response.json({ status: "ok" });
    });

    try {
      // 1) 路径迁移横幅与关闭提醒
      expect(await screen.findByText(/\/mnt\/nas_old → \/mnt\/nas_new/)).toBeTruthy();
      expect(
        screen.getByRole("link", { name: "前往修改数据集存放路径" }).getAttribute("href"),
      ).toBe("/datasets");
      fireEvent.click(screen.getByRole("button", { name: "关闭提醒" }));
      await waitFor(() => {
        expect(dismissed).toBe(true);
      });

      // 2) 按盘配人抽屉
      fireEvent.click(screen.getByRole("button", { name: "访问权限" }));
      const permDrawer = await screen.findByRole("dialog");
      expect(await within(permDrawer).findByText("管理员默认拥有全部权限")).toBeTruthy();
      fireEvent.mouseDown(
        within(permDrawer).getByRole("combobox", { name: "成员 成员甲 的访问权限" }),
      );
      fireEvent.click(await screen.findByText("读写"));
      fireEvent.click(within(permDrawer).getByRole("button", { name: "保存权限" }));
      await waitFor(() => {
        expect(permPutBodies).toEqual([{ permissions: { "2": "read_write" } }]);
      });
      fireEvent.click(within(permDrawer).getByRole("button", { name: /close|关闭/i }));

      // 3) 扫描忽略抽屉
      fireEvent.click(screen.getByRole("button", { name: "扫描忽略 (1)" }));
      const ignoreDrawer = await screen.findByRole("dialog");
      expect(await within(ignoreDrawer).findByText("legacy/tmp")).toBeTruthy();
      fireEvent.change(within(ignoreDrawer).getByLabelText("扫描忽略相对路径"), {
        target: { value: "../bad" },
      });
      fireEvent.click(within(ignoreDrawer).getByRole("button", { name: "新增忽略路径" }));
      expect(within(ignoreDrawer).getByText(/不能包含 \. 或 \.\. 段/)).toBeTruthy();

      fireEvent.change(within(ignoreDrawer).getByLabelText("扫描忽略相对路径"), {
        target: { value: "raw/staging_junk" },
      });
      fireEvent.click(within(ignoreDrawer).getByRole("button", { name: "新增忽略路径" }));
      expect(await within(ignoreDrawer).findByText("raw/staging_junk")).toBeTruthy();

      const removeButtons = within(ignoreDrawer).getAllByRole("button", { name: "移除" });
      fireEvent.click(removeButtons[0] as HTMLElement);
      await waitFor(() => {
        expect(within(ignoreDrawer).queryByText("legacy/tmp")).toBeNull();
      });
    } finally {
      page.close();
    }
  });

  it("回归契约：must_change_password 账号正常加载存储盘并显示改密提醒，且解绑成功后不再对已删根请求 /impact", async () => {
    const base = storageRoots.items[0];
    if (!base) throw new Error("测试样本缺失");
    let deleted = false;
    let postDeleteImpact404Count = 0;
    const rootItem = {
      ...base,
      name: "temp_disk",
      path: "/mnt/temp_disk",
      writable: false,
      usage_kind: "dataset" as const,
    };
    const impact: StorageRootImpact = {
      root_name: "temp_disk",
      path: "/mnt/temp_disk",
      writable: false,
      usage_kind: "dataset",
      default_member_permission: "read",
      mount_kind: "ext4",
      mount_point: "/mnt/temp_disk",
      uuid: "11111111-2222-3333-4444-555555555555",
      nfs_export: null,
      active_jobs: [],
      affected_dataset_count: 0,
      affected_dataset_ids: [],
      model_architectures: [],
      model_weights: [],
      write_member_count: 0,
      scan_ignore_count: 0,
      pending_migration: null,
      can_delete: true,
      delete_block_reasons: [],
    };

    const page = mountPage("/storage-roots", (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/auth/me") {
        return Promise.resolve(Response.json({ ...account, must_change_password: true }));
      }
      if (url.pathname === "/api/storage-roots" && request.method === "GET") {
        return Promise.resolve(Response.json({ items: deleted ? [] : [rootItem] }));
      }
      if (url.pathname === "/api/storage-roots/temp_disk/impact") {
        if (deleted) {
          postDeleteImpact404Count += 1;
          return Promise.resolve(Response.json({ detail: "Not Found" }, { status: 404 }));
        }
        return Promise.resolve(Response.json(impact));
      }
      if (url.pathname === "/api/storage-roots/temp_disk" && request.method === "DELETE") {
        deleted = true;
        return Promise.resolve(
          Response.json({
            deleted_name: "temp_disk",
            affected_dataset_count: 0,
            rescan_job_id: "701",
          }),
        );
      }
      return Promise.resolve(Response.json({ status: "ok" }));
    });

    try {
      expect(await screen.findByText("temp_disk")).toBeTruthy();
      expect(screen.getByText(/当前正在使用初始或重置后的密码/)).toBeTruthy();

      fireEvent.click(screen.getByRole("button", { name: /删除|解绑/ }));
      const delDialog = await screen.findByRole("dialog");
      const confirmInput = await within(delDialog).findByLabelText("输入存储盘名称确认解绑");
      await waitFor(() => {
        expect(confirmInput).toHaveProperty("disabled", false);
      });
      fireEvent.change(confirmInput, { target: { value: "temp_disk" } });
      fireEvent.click(within(delDialog).getByRole("button", { name: "确认解绑存储盘" }));

      expect(await screen.findByText(/已解绑存储盘 temp_disk/)).toBeTruthy();
      expect(postDeleteImpact404Count).toBe(0);
    } finally {
      page.close();
    }
  });

  it("存储盘变更联动失效跨模块缓存、轮询后台重扫作业自动刷新 datasets，且探针挂载下拉受控与成员覆盖支持翻页加载", async () => {
    const base = storageRoots.items[0];
    if (!base) throw new Error("测试样本缺失");
    let rescanFinished = false;
    const requestedAfterIds: string[] = [];
    const hostMounts: HostMounts = {
      items: [
        {
          mount_point: "/mnt/ext4_new",
          mount_kind: "ext4",
          filesystem: "ext4",
          source: "/dev/nvme1n1",
          uuid: "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
          nfs_export: null,
          read_only: false,
          is_autofs_stacked: false,
          registered_roots: [],
        },
      ],
    };

    const page = mountPage("/storage-roots", (request) => {
      const url = new URL(request.url);
      if (url.pathname === "/api/auth/me") return Promise.resolve(Response.json(account));
      if (url.pathname === "/api/storage-roots" && request.method === "GET") {
        return Promise.resolve(Response.json(storageRoots));
      }
      if (url.pathname === "/api/storage-roots/host-mounts") {
        return Promise.resolve(Response.json(hostMounts));
      }
      if (url.pathname === "/api/accounts") {
        const afterId = url.searchParams.get("after_id") ?? "0";
        requestedAfterIds.push(afterId);
        if (afterId === "0") {
          return Promise.resolve(
            Response.json({
              items: [
                {
                  account_id: "2",
                  login_name: "zhangsan",
                  display_name: "张三",
                  role: "member",
                  status: "active",
                  must_change_password: false,
                  created_at: "2026-12-01T00:00:00Z",
                },
              ],
              next_after_id: "100",
            }),
          );
        }
        return Promise.resolve(
          Response.json({
            items: [
              {
                account_id: "101",
                login_name: "wangwu",
                display_name: "王五",
                role: "member",
                status: "active",
                must_change_password: false,
                created_at: "2026-12-01T00:00:00Z",
              },
            ],
            next_after_id: null,
          }),
        );
      }
      if (url.pathname === "/api/storage-roots" && request.method === "POST") {
        return Promise.resolve(
          Response.json(
            {
              root: { ...base, name: "ext4_new", path: "/mnt/ext4_new", writable: true },
              rescan_job_id: "888",
              downgraded_member_count: 0,
              pending_migration: null,
            },
            { status: 201 },
          ),
        );
      }
      if (url.pathname === "/api/jobs/888") {
        return Promise.resolve(
          Response.json(
            rescanFinished
              ? { ...completedJob, job_id: "888", type_name: "dataset_rescan" }
              : {
                  ...runningJobSample,
                  job_id: "888",
                  type_name: "dataset_rescan",
                  state: "running",
                },
          ),
        );
      }
      return Promise.resolve(Response.json({ status: "ok" }));
    });

    const invalidateSpy = vi.spyOn(page.cache, "invalidateQueries");
    try {
      await screen.findByRole("heading", { name: "存储盘" });

      // 1) 验证独立探针面板的宿主机挂载盘下拉受 pathValue 控制：手改路径后下拉不再滞留旧挂载点标签。
      const mountSelect = screen.getByRole("combobox", { name: "从宿主机已挂载盘选择" });
      fireEvent.mouseDown(mountSelect);
      fireEvent.click(await screen.findByRole("option", { name: /\/mnt\/ext4_new/ }));
      expect(screen.getByLabelText<HTMLInputElement>("待检测挂载路径").value).toBe("/mnt/ext4_new");
      fireEvent.change(screen.getByLabelText("待检测挂载路径"), {
        target: { value: "/mnt/custom_unlisted" },
      });
      expect(
        document.querySelector(".storage-mount-select .ant-select-content-value")?.textContent ??
          "",
      ).not.toContain("/mnt/ext4_new");

      // 2) 新建存储盘弹窗内展开「成员初始权限覆盖」，验证 next_after_id 非空时展示「加载更多成员」并追加第 2 页成员。
      fireEvent.click(screen.getByRole("button", { name: "添加存储盘" }));
      const modal = await screen.findByRole("dialog");
      fireEvent.click(within(modal).getByText(/成员初始权限覆盖/));
      expect(await within(modal).findByText("张三")).toBeTruthy();
      const loadMoreBtn = await within(modal).findByRole("button", { name: "加载更多成员" });
      fireEvent.click(loadMoreBtn);
      expect(await within(modal).findByText("王五")).toBeTruthy();
      expect(requestedAfterIds).toEqual(["0", "100"]);

      // 3) 提交新增存储盘：立即失效 ["datasets"]、["models"]、["jobs", "list"]，并在后台重扫作业完成时再次自动失效 ["datasets"]。
      fireEvent.change(within(modal).getByLabelText("存储盘名称"), {
        target: { value: "ext4_new" },
      });
      fireEvent.change(within(modal).getByLabelText("存储盘路径"), {
        target: { value: "/mnt/ext4_new" },
      });
      fireEvent.change(within(modal).getByLabelText("磁盘 UUID"), {
        target: { value: "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" },
      });
      fireEvent.click(within(modal).getByRole("button", { name: "确认添加存储盘" }));
      expect(await screen.findByText(/已自动提交扫描作业 #888/)).toBeTruthy();

      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["datasets"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["models"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["jobs", "list"] });

      invalidateSpy.mockClear();
      rescanFinished = true;
      await page.cache.invalidateQueries({ queryKey: ["jobs", "detail", "888"] });
      await waitFor(() => {
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["datasets"] });
      });
    } finally {
      page.close();
    }
  });
});
