// 存储根传输契约清单（10）；请求只经账号客户端与生成OpenAPI类型。
import { describe, it, expect, vi } from "vitest";
import { createAccountClient } from "./accounts";
import { defaultFetch, type FetchImplementation } from "./client";
import {
  addStorageScanIgnore,
  canWriteToStorageRoot,
  createStorageRoot,
  deleteStorageRoot,
  dismissStoragePathMigration,
  getStorageRootImpact,
  getStorageRootPermissions,
  getStorageRoots,
  listHostMounts,
  listStorageScanIgnores,
  OFFLINE_REASON_LABELS,
  probeStoragePath,
  removeStorageScanIgnore,
  updateStorageRoot,
  updateStorageRootPermissions,
} from "./storage";
import { storageRoots } from "../storage/testSupport";
import { problemResponse } from "../accounts/testSupport";
import apiSchema from "./openapi.json";

describe("存储根传输", () => {
  // 验证稳定相对接口与完整响应类型，不手写重复字段模型。
  it("getStorageRoots经openapi-fetch发送一次GET并返回生成的StorageRoots类型", async () => {
    const transport = vi.fn<FetchImplementation>().mockResolvedValue(Response.json(storageRoots));
    const client = createAccountClient({ fetchImpl: transport, onUnauthorized: vi.fn() });
    const controller = new AbortController();
    expect(
      await getStorageRoots({ client, payload: undefined, signal: controller.signal }),
    ).toEqual(storageRoots);
    expect(transport).toHaveBeenCalledTimes(1);
    const request = transport.mock.calls[0]?.[0];
    expect(request?.method).toBe("GET");
    expect(new URL(request?.url ?? "").pathname).toBe("/api/storage-roots");
    expect(request?.credentials).toBe("same-origin");
  });
  // 验证请求超时独立于worker的可配置访问预算，取消不会重试。
  it("十秒上限、外部取消和网络失败交统一诊断，无自动重试", async () => {
    vi.useFakeTimers();
    try {
      const transport = vi
        .fn<FetchImplementation>()
        .mockImplementation(() => new Promise<Response>(() => undefined));
      const client = createAccountClient({ fetchImpl: transport, onUnauthorized: vi.fn() });
      const controller = new AbortController();
      const pending = getStorageRoots({ client, payload: undefined, signal: controller.signal });
      const failure = expect(pending).rejects.toThrow();
      await vi.advanceTimersByTimeAsync(9999);
      expect(transport.mock.calls[0]?.[0].signal.aborted).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      await failure;
      expect(transport.mock.calls[0]?.[0].signal.aborted).toBe(true);
      const cancelled = expect(
        getStorageRoots({ client, payload: undefined, signal: controller.signal }),
      ).rejects.toThrow();
      controller.abort();
      await cancelled;
      transport.mockRejectedValueOnce(new TypeError("network"));
      await expect(
        getStorageRoots({ client, payload: undefined, signal: new AbortController().signal }),
      ).rejects.toThrow();
      expect(transport).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });
  // 验证缺响应体属于传输失败，禁止制造空根列表。
  it("成功响应缺data仍报错，401/403/502/500保留统一身份和诊断行为", async () => {
    const unauthorized = vi.fn();
    for (const status of [401, 403, 502, 500]) {
      const client = createAccountClient({
        fetchImpl: () =>
          Promise.resolve(
            status === 500
              ? Response.json(
                  {
                    type: "about:blank",
                    title: "Internal Server Error",
                    status: 500,
                    category: "defect",
                    detail: "安全摘要",
                    error_id: "00000000000040008000000000000000",
                    diagnostics: [],
                  },
                  { status, headers: { "Content-Type": "application/problem+json" } },
                )
              : problemResponse(status),
          ),
        onUnauthorized: unauthorized,
      });
      await expect(
        getStorageRoots({ client, payload: undefined, signal: new AbortController().signal }),
      ).rejects.toMatchObject({ cause: { kind: "problem", problem: { status } } });
    }
    expect(unauthorized).toHaveBeenCalledTimes(1);
    for (const response of [Response.json(null), new Response(null, { status: 204 })]) {
      const client = createAccountClient({
        fetchImpl: () => Promise.resolve(response),
        onUnauthorized: unauthorized,
      });
      await expect(
        getStorageRoots({ client, payload: undefined, signal: new AbortController().signal }),
      ).rejects.toThrow();
    }
  });
  // 验证默认传输不被作为对象方法错误绑定this，覆盖已有评审回归。
  it("默认fetch按浏览器this约束调用，响应无UUID、NFS来源或挂载表原文", async () => {
    vi.stubGlobal("fetch", function (this: unknown) {
      if (this !== undefined && this !== globalThis) throw new TypeError("Illegal invocation");
      return Promise.resolve(Response.json(storageRoots));
    });
    try {
      const client = createAccountClient({ fetchImpl: defaultFetch, onUnauthorized: vi.fn() });
      const result = await getStorageRoots({
        client,
        payload: undefined,
        signal: new AbortController().signal,
      });
      expect(result).toEqual(storageRoots);
      const keys = Object.keys(result.items[0] ?? {});
      expect(keys).not.toContain("uuid");
      expect(keys).not.toContain("nfs_export");
      expect(keys).not.toContain("mountinfo");
      expect(keys).toEqual(Object.keys(storageRoots.items[0] ?? {}));
    } finally {
      vi.unstubAllGlobals();
    }
  });
  it("离线原因展示文案常量与 openapi.json 的 x-display-labels 完全一致", () => {
    expect(OFFLINE_REASON_LABELS).toEqual(
      apiSchema.components.schemas.StorageRootResponse.properties.reason["x-display-labels"],
    );
  });
  // 验证可写目标根权限过滤器同时检查 writable 与 effective_permission。
  it("canWriteToStorageRoot 拦截仅有 read/none 权限的可写根并兼容缺省 effective_permission", () => {
    expect(canWriteToStorageRoot({ writable: true, effective_permission: "read_write" })).toBe(
      true,
    );
    expect(canWriteToStorageRoot({ writable: true, effective_permission: "read" })).toBe(false);
    expect(canWriteToStorageRoot({ writable: true, effective_permission: "none" })).toBe(false);
    expect(canWriteToStorageRoot({ writable: false, effective_permission: "read_write" })).toBe(
      false,
    );
    expect(canWriteToStorageRoot({ writable: true })).toBe(true);
    expect(canWriteToStorageRoot({ writable: false })).toBe(false);
  });
  // 验证功能 3 新增的存储根管理、探针、影响评估、权限、扫描忽略与迁移关闭端点全部使用正确方法与路径。
  it("功能 3 存储根管理与权限端点发送正确的 HTTP 方法、路径、查询参数与载荷", async () => {
    const calls: { method: string; url: string; body: unknown }[] = [];
    const transport = vi.fn<FetchImplementation>(async (request) => {
      const url = new URL(request.url);
      const body: unknown =
        request.method === "GET" || request.method === "DELETE"
          ? null
          : await request
              .clone()
              .json()
              .catch(() => null);
      calls.push({ method: request.method, url: `${url.pathname}${url.search}`, body });
      if (request.method === "DELETE" && url.pathname.includes("/scan-ignores/")) {
        return new Response(null, { status: 204 });
      }
      return Response.json({ items: [], ok: true });
    });
    const client = createAccountClient({ fetchImpl: transport, onUnauthorized: vi.fn() });
    const signal = new AbortController().signal;

    await listHostMounts({ client, payload: undefined, signal });
    await probeStoragePath({ client, payload: { path: "/mnt/nas", writable: true }, signal });
    await getStorageRootImpact({ client, name: "nas", payload: undefined, signal });
    await createStorageRoot({
      client,
      payload: {
        name: "nas",
        path: "/mnt/nas",
        writable: true,
        usage_kind: "mixed",
        default_member_permission: "read",
      },
      signal,
    });
    await updateStorageRoot({
      client,
      name: "nas",
      payload: { path: "/mnt/nas2", confirm_root_name: "nas" },
      signal,
    });
    await deleteStorageRoot({
      client,
      name: "nas",
      confirmName: "nas",
      payload: undefined,
      signal,
    });
    await getStorageRootPermissions({ client, name: "nas", payload: undefined, signal });
    await updateStorageRootPermissions({
      client,
      name: "nas",
      payload: { permissions: { "2": "read_write" } },
      signal,
    });
    await listStorageScanIgnores({ client, name: "nas", payload: undefined, signal });
    await addStorageScanIgnore({
      client,
      name: "nas",
      payload: { rel_path: "tmp/cache" },
      signal,
    });
    await removeStorageScanIgnore({
      client,
      name: "nas",
      ignoreId: 7,
      payload: undefined,
      signal,
    });
    await dismissStoragePathMigration({ client, name: "nas", payload: undefined, signal });

    expect(calls.map((c) => `${c.method} ${c.url}`)).toEqual([
      "GET /api/storage-roots/host-mounts",
      "POST /api/storage-roots/probe",
      "GET /api/storage-roots/nas/impact",
      "POST /api/storage-roots",
      "PATCH /api/storage-roots/nas",
      "DELETE /api/storage-roots/nas?confirm_name=nas",
      "GET /api/storage-roots/nas/permissions",
      "PUT /api/storage-roots/nas/permissions",
      "GET /api/storage-roots/nas/scan-ignores",
      "POST /api/storage-roots/nas/scan-ignores",
      "DELETE /api/storage-roots/nas/scan-ignores/7",
      "POST /api/storage-roots/nas/path-migration/dismiss",
    ]);
    expect(calls[1]?.body).toEqual({ path: "/mnt/nas", writable: true });
    expect(calls[4]?.body).toEqual({ path: "/mnt/nas2", confirm_root_name: "nas" });
    expect(calls[7]?.body).toEqual({ permissions: { "2": "read_write" } });
    expect(calls[9]?.body).toEqual({ rel_path: "tmp/cache" });
  });
});
