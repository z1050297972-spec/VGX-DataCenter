// 模型架构准入与权重仓库页面测试夹具：纯内存 HTTP 替身，覆盖三页签、扫描防呆与数据集嵌入卡片。
import type { FetchImplementation } from "../api/client";
import type { Account } from "../api/accounts";
import type {
  CheckSpec,
  ModelArchitecture,
  ModelSettings,
  ModelTemplate,
  ModelWeight,
  WeightsScanSnapshot,
} from "../api/models";
import type { StorageRoot } from "../api/storage";
import { account as adminAccount } from "../accounts/testSupport";
import { completedJob, onlineWorker } from "../jobs/testSupport";
import { datasetFetch } from "../datasets/testSupport";

export const memberAccount: Account = {
  ...adminAccount,
  account_id: "2",
  login_name: "member",
  display_name: "普通成员",
  role: "member",
};

export const lingbotCheckSpec: CheckSpec = {
  lerobot_profile: "lerobot_0_4",
  allowed_versions: ["2.1", "3.0"],
  forbid_path_whitespace: true,
  min_fps: 1,
  max_fps_warn: 60,
  max_state_dim_warn: 32,
  require_zero_b_frames: true,
  require_scalar_columns_unwrapped: true,
  require_v3_tasks_string_index: true,
  sample_episodes: 3,
  min_episode_frames_warn: 50,
  min_cameras_warn: 3,
  wide_aspect_ratio_warn: 2.4,
  same_frame_overall_threshold: 0.95,
  same_frame_dim_threshold: 0.7,
  range_jump_ratio_warn: 10,
  outlier_abs_warn: 10000,
  max_meta_bytes: 4 * 1024 * 1024,
  ffprobe_timeout_s: 15,
  manual_checklist: [
    {
      key: "state_action_semantics",
      title: "关节/末端维度语义与顺序",
      description: "核对左右臂与夹爪维度排布",
      required: true,
    },
    {
      key: "camera_views_resolution",
      title: "相机视角与分辨率",
      description: "核对主视角与腕部视角编码及 0 B 帧",
      required: true,
    },
  ],
};

export const sampleTemplates: ModelTemplate[] = [
  {
    template_id: "lingbot_vla_v2",
    slug: "lingbot_vla_v2",
    name: "LingBot-VLA v2",
    summary: "完整 VLA 准入规则（LeRobot 2.1/3.0、0 B-frames）",
    description: "面向 LingBot-VLA v2 的完整准入模板",
    lerobot_profile: "lerobot_0_4",
    check_spec: lingbotCheckSpec,
  },
  {
    template_id: "lerobot_0_5",
    slug: "lerobot_0_5_base",
    name: "LeRobot 0.5.x (v3.0)",
    summary: "LeRobot 0.5.x / v3.0 合片格式通用档位",
    description: "面向 LeRobot 0.5.x 合片格式",
    lerobot_profile: "lerobot_0_5",
    check_spec: {
      ...lingbotCheckSpec,
      lerobot_profile: "lerobot_0_5",
      allowed_versions: ["3.0"],
    },
  },
];

export const sampleStorageRoots: StorageRoot[] = [
  {
    name: "dataset1",
    path: "/mnt/dataset1",
    mount_point: "/mnt/dataset1",
    mount_kind: "ext4",
    usage_kind: "dataset",
    writable: false,
    default_member_permission: "read",
    effective_permission: "read",
    scan_ignore_count: 0,
    has_pending_path_migration: false,
    online: true,
    reason: null,
    checked_at: "2026-12-05T08:00:00Z",
  },
  {
    name: "nas_weights",
    path: "/mnt/nas_weights",
    mount_point: "/mnt/nas_weights",
    mount_kind: "nfs",
    usage_kind: "model_weights",
    writable: true,
    default_member_permission: "read_write",
    effective_permission: "read_write",
    scan_ignore_count: 0,
    has_pending_path_migration: false,
    online: true,
    reason: null,
    checked_at: "2026-12-05T08:00:00Z",
  },
  {
    name: "nas_readonly_weights",
    path: "/mnt/nas_ro_weights",
    mount_point: "/mnt/nas_ro_weights",
    mount_kind: "nfs",
    usage_kind: "model_weights",
    writable: false,
    default_member_permission: "read",
    effective_permission: "read",
    scan_ignore_count: 0,
    has_pending_path_migration: false,
    online: true,
    reason: null,
    checked_at: "2026-12-05T08:00:00Z",
  },
  {
    name: "nas_mixed",
    path: "/mnt/nas_mixed",
    mount_point: "/mnt/nas_mixed",
    mount_kind: "nfs",
    usage_kind: "mixed",
    writable: true,
    default_member_permission: "read",
    effective_permission: "read",
    scan_ignore_count: 0,
    has_pending_path_migration: false,
    online: true,
    reason: null,
    checked_at: "2026-12-05T08:00:00Z",
  },
];

export const sampleArchitecture: ModelArchitecture = {
  arch_id: 1,
  slug: "lingbot_vla_v2",
  name: "LingBot-VLA v2",
  description: "双臂多视角 VLA 主力架构",
  storage_root_name: "nas_weights",
  base_rel_dir: "models/lingbot_vla_v2",
  weights_rel_dir: null,
  effective_weights_rel_dir: "models/lingbot_vla_v2/weights",
  full_base_path: "/mnt/nas_weights/models/lingbot_vla_v2",
  full_weights_path: "/mnt/nas_weights/models/lingbot_vla_v2/weights",
  dir_status: "pending_create",
  dir_checked_at: "2026-12-05T08:00:00Z",
  check_spec: lingbotCheckSpec,
  spec_version: 2,
  status: "active",
  weight_count: 1,
  total_weight_size_bytes: 5_000_000_000,
  created_by_id: 1,
  created_by_name: "管理员",
  created_at: "2026-12-01T08:00:00Z",
  updated_by_id: 1,
  updated_by_name: "管理员",
  updated_at: "2026-12-05T08:00:00Z",
};

export const readonlyRootArchitecture: ModelArchitecture = {
  ...sampleArchitecture,
  arch_id: 2,
  slug: "pi0_mixed",
  name: "Pi0 混合根架构",
  storage_root_name: "nas_mixed",
  base_rel_dir: "models/pi0_mixed",
  effective_weights_rel_dir: "models/pi0_mixed/weights",
  full_base_path: "/mnt/nas_mixed/models/pi0_mixed",
  full_weights_path: "/mnt/nas_mixed/models/pi0_mixed/weights",
  dir_status: "ready",
  spec_version: 1,
};

export const sampleWeight: ModelWeight = {
  weight_id: 101,
  arch_id: 1,
  arch_slug: "lingbot_vla_v2",
  arch_name: "LingBot-VLA v2",
  name: "LingBot-VLA v2 基座权重",
  storage_root_name: "nas_weights",
  base_rel_dir: "models/lingbot_vla_v2/weights",
  storage_rel_path: "lingbot_base_v2",
  full_disk_path: "/mnt/nas_weights/models/lingbot_vla_v2/weights/lingbot_base_v2",
  size_bytes: 5_000_000_000,
  file_count: 12,
  size_checked_at: "2026-12-05T08:30:00Z",
  description: "官方发布基座权重",
  weight_kind: "base",
  dataset_ids: ["dataset-14"],
  dataset_names: { "dataset-14": "libero_10" },
  disk_status: "present",
  status: "active",
  created_by_id: 1,
  created_by_name: "管理员",
  created_at: "2026-12-02T08:00:00Z",
  updated_by_id: 1,
  updated_by_name: "管理员",
  updated_at: "2026-12-05T08:30:00Z",
};

export const sampleScanSnapshot: WeightsScanSnapshot = {
  job_id: 77,
  arch_id: 1,
  arch_slug: "lingbot_vla_v2",
  storage_root_name: "nas_weights",
  weights_base_rel_dir: "models/lingbot_vla_v2/weights",
  scanned_at: "2026-12-05T10:00:00Z",
  root_online: true,
  dir_exists: true,
  existing_updated: 1,
  missing_marked: 0,
  transferring_count: 1,
  auto_registered_count: 0,
  bare_file_count: 0,
  unregistered_candidates: [
    {
      storage_rel_path: "ckpt_syncing_now",
      full_disk_path: "/mnt/nas_weights/models/lingbot_vla_v2/weights/ckpt_syncing_now",
      size_bytes: 1_200_000_000,
      file_count: 3,
      disk_status: "transferring",
      transferring_reason: "检测到临时传输文件 .rsync-partial",
      latest_mtime: "2026-12-05T09:59:50Z",
    },
    {
      storage_rel_path: "ckpt_posttrain_clean",
      full_disk_path: "/mnt/nas_weights/models/lingbot_vla_v2/weights/ckpt_posttrain_clean",
      size_bytes: 3_500_000_000,
      file_count: 8,
      disk_status: "present",
      transferring_reason: null,
      latest_mtime: "2026-12-05T09:10:00Z",
    },
  ],
};

export interface RecordedCall {
  readonly method: string;
  readonly pathname: string;
  readonly search: string;
  readonly body: unknown;
}

export interface ModelsFixtureOptions {
  readonly account?: Account;
  readonly storageRoots?: StorageRoot[];
  readonly architectures?: ModelArchitecture[];
  readonly weights?: ModelWeight[];
  readonly settings?: ModelSettings;
  readonly scanSnapshot?: WeightsScanSnapshot | null;
  readonly calls?: RecordedCall[];
}

/** 创建支持模型全量 API 与数据集详情的隔离内存 HTTP 替身。 */
export function createModelsFetch(options: ModelsFixtureOptions = {}): FetchImplementation {
  const actor = options.account ?? adminAccount;
  let settings: ModelSettings = options.settings ?? {
    default_storage_root_name: "nas_weights",
    default_base_rel_dir: "models",
    updated_at: "2026-12-05T08:00:00Z",
    updated_by_account_id: 1,
  };
  let archList: ModelArchitecture[] = options.architectures
    ? [...options.architectures]
    : [sampleArchitecture, readonlyRootArchitecture];
  let weightList: ModelWeight[] = options.weights ? [...options.weights] : [sampleWeight];
  const scanSnapshot =
    options.scanSnapshot === undefined ? sampleScanSnapshot : options.scanSnapshot;
  const calls = options.calls ?? [];
  const baseDatasetFetch = datasetFetch();

  return async (request) => {
    const url = new URL(request.url);
    const body: unknown =
      request.method === "GET" || request.method === "HEAD"
        ? undefined
        : await request
            .clone()
            .json()
            .catch(() => undefined);
    calls.push({ method: request.method, pathname: url.pathname, search: url.search, body });

    if (url.pathname === "/api/auth/me") return Response.json(actor);
    if (url.pathname === "/api/worker/status") return Response.json(onlineWorker);
    if (url.pathname === "/api/navigation/recovery-block") return Response.json({ blocked: false });
    if (url.pathname === "/api/version") return Response.json({ version: "test" });
    if (url.pathname === "/api/storage-roots")
      return Response.json({ items: options.storageRoots ?? sampleStorageRoots });

    const handled = handleModelsApi({
      method: request.method,
      url,
      body,
      getSettings: () => settings,
      setSettings: (next) => {
        settings = next;
      },
      getArchList: () => archList,
      setArchList: (next) => {
        archList = next;
      },
      getWeightList: () => weightList,
      setWeightList: (next) => {
        weightList = next;
      },
      scanSnapshot,
    });
    if (handled) return handled;

    return baseDatasetFetch(request);
  };
}

function handleModelsApi(ctx: {
  readonly method: string;
  readonly url: URL;
  readonly body: unknown;
  readonly getSettings: () => ModelSettings;
  readonly setSettings: (next: ModelSettings) => void;
  readonly getArchList: () => ModelArchitecture[];
  readonly setArchList: (next: ModelArchitecture[]) => void;
  readonly getWeightList: () => ModelWeight[];
  readonly setWeightList: (next: ModelWeight[]) => void;
  readonly scanSnapshot: WeightsScanSnapshot | null;
}): Response | null {
  const { pathname } = ctx.url;
  if (!pathname.startsWith("/api/models")) return null;

  if (pathname === "/api/models/templates") return Response.json({ items: sampleTemplates });
  if (pathname === "/api/models/settings") {
    if (ctx.method === "PUT") {
      const input = (ctx.body ?? {}) as Partial<ModelSettings>;
      ctx.setSettings({
        ...ctx.getSettings(),
        default_storage_root_name: input.default_storage_root_name ?? null,
        default_base_rel_dir: input.default_base_rel_dir ?? null,
      });
    }
    return Response.json(ctx.getSettings());
  }

  const archRes = handleArchitectureRoutes(ctx);
  if (archRes) return archRes;

  const weightRes = handleWeightRoutes(ctx);
  if (weightRes) return weightRes;

  if (pathname.startsWith("/api/models/datasets/") && pathname.endsWith("/summary")) {
    const datasetId = pathname.slice("/api/models/datasets/".length, -"/summary".length);
    return Response.json({
      dataset_id: datasetId,
      weights: ctx.getWeightList().filter((w) => w.dataset_ids.includes(datasetId)),
    });
  }
  return null;
}

interface ArchRouteCtx {
  readonly method: string;
  readonly url: URL;
  readonly body: unknown;
  readonly getArchList: () => ModelArchitecture[];
  readonly setArchList: (next: ModelArchitecture[]) => void;
  readonly scanSnapshot: WeightsScanSnapshot | null;
}

function handleArchitectureRoutes(ctx: ArchRouteCtx): Response | null {
  const { pathname } = ctx.url;
  if (pathname === "/api/models/architectures") {
    return handleArchCollection(ctx);
  }
  const archMatch = /^\/api\/models\/architectures\/(\d+)(.*)$/u.exec(pathname);
  if (!archMatch) return null;
  const archId = Number(archMatch[1]);
  const suffix = archMatch[2] ?? "";
  const arch = ctx.getArchList().find((item) => item.arch_id === archId) ?? sampleArchitecture;
  return handleArchSubroute(ctx, archId, arch, suffix);
}

function handleArchCollection(ctx: ArchRouteCtx): Response {
  if (ctx.method === "POST") {
    const input = ctx.body as {
      slug: string;
      name: string;
      description?: string | null;
      check_spec?: CheckSpec | null;
    };
    const created: ModelArchitecture = {
      ...sampleArchitecture,
      arch_id: ctx.getArchList().length + 10,
      slug: input.slug,
      name: input.name,
      description: input.description ?? null,
      check_spec: input.check_spec ?? lingbotCheckSpec,
      spec_version: 1,
      status: "active",
    };
    ctx.setArchList([...ctx.getArchList(), created]);
    return Response.json(created, { status: 201 });
  }
  const includeRetired = ctx.url.searchParams.get("include_retired") === "true";
  const items = ctx.getArchList().filter((item) => includeRetired || item.status === "active");
  return Response.json({ items });
}

function handleArchSubroute(
  ctx: ArchRouteCtx,
  archId: number,
  arch: ModelArchitecture,
  suffix: string,
): Response | null {
  if (suffix === "") return handleArchDetailOrPatch(ctx, archId, arch);
  if (suffix === "/retire" || suffix === "/reactivate") {
    const updated: ModelArchitecture = {
      ...arch,
      status: suffix === "/retire" ? "retired" : "active",
    };
    ctx.setArchList(ctx.getArchList().map((a) => (a.arch_id === archId ? updated : a)));
    return Response.json(updated);
  }
  if (suffix === "/ensure-dir" || suffix === "/weights/scan") {
    return Response.json({ ...completedJob, job_id: "501" }, { status: 202 });
  }
  if (suffix === "/weights/scan/latest") {
    return Response.json({
      arch_id: archId,
      job: ctx.scanSnapshot ? { ...completedJob, job_id: "77" } : null,
      snapshot: ctx.scanSnapshot,
    });
  }
  return null;
}

function handleArchDetailOrPatch(
  ctx: ArchRouteCtx,
  archId: number,
  arch: ModelArchitecture,
): Response {
  if (ctx.method === "DELETE") {
    ctx.setArchList(ctx.getArchList().filter((a) => a.arch_id !== archId));
    return Response.json({
      arch_id: archId,
      slug: arch.slug,
      name: arch.name,
      deleted_check_count: 0,
    });
  }
  if (ctx.method !== "PATCH") return Response.json(arch);
  const patch = ctx.body as { name?: string; check_spec?: CheckSpec };
  const updated: ModelArchitecture = {
    ...arch,
    name: patch.name ?? arch.name,
    check_spec: patch.check_spec ?? arch.check_spec,
    spec_version: patch.check_spec ? arch.spec_version + 1 : arch.spec_version,
  };
  ctx.setArchList(ctx.getArchList().map((a) => (a.arch_id === archId ? updated : a)));
  return Response.json(updated);
}

interface WeightRouteCtx {
  readonly method: string;
  readonly url: URL;
  readonly body: unknown;
  readonly getArchList: () => ModelArchitecture[];
  readonly getWeightList: () => ModelWeight[];
  readonly setWeightList: (next: ModelWeight[]) => void;
  readonly scanSnapshot: WeightsScanSnapshot | null;
}

function handleWeightRoutes(ctx: WeightRouteCtx): Response | null {
  const { pathname } = ctx.url;
  if (pathname === "/api/models/weights/scan" && ctx.method === "POST") {
    return Response.json({ ...completedJob, job_id: "502" }, { status: 202 });
  }
  if (pathname === "/api/models/weights/scan/latest" && ctx.method === "GET") {
    return handleStandaloneScanLatestRoute(ctx);
  }
  if (pathname === "/api/models/weights") {
    return handleWeightsCollectionRoute(ctx);
  }
  return handleSingleWeightRoute(ctx);
}

function handleStandaloneScanLatestRoute(ctx: WeightRouteCtx): Response {
  const rootName = ctx.url.searchParams.get("storage_root_name") ?? "nas_weights";
  const baseRelDir = ctx.url.searchParams.get("base_rel_dir") ?? "";
  return Response.json({
    arch_id: null,
    storage_root_name: rootName,
    base_rel_dir: baseRelDir,
    job: ctx.scanSnapshot ? { ...completedJob, job_id: "77" } : null,
    snapshot: ctx.scanSnapshot
      ? {
          ...ctx.scanSnapshot,
          arch_id: null,
          arch_slug: "standalone",
          storage_root_name: rootName,
          weights_base_rel_dir: baseRelDir,
        }
      : null,
  });
}

function handleWeightsCollectionRoute(ctx: WeightRouteCtx): Response {
  if (ctx.method === "POST") {
    const input = ctx.body as {
      arch_id?: number | null;
      storage_root_name?: string | null;
      base_rel_dir?: string | null;
      name: string;
      storage_rel_path: string;
      weight_kind: ModelWeight["weight_kind"];
      dataset_ids: string[];
      description?: string | null;
    };
    const arch =
      input.arch_id != null
        ? (ctx.getArchList().find((a) => a.arch_id === input.arch_id) ?? sampleArchitecture)
        : null;
    const rootName = arch?.storage_root_name ?? input.storage_root_name ?? "nas_weights";
    const baseRelDir = arch
      ? (arch.effective_weights_rel_dir ?? arch.base_rel_dir ?? "")
      : (input.base_rel_dir ?? "");
    const relCombined = baseRelDir
      ? `${baseRelDir}/${input.storage_rel_path}`
      : input.storage_rel_path;
    const created: ModelWeight = {
      ...sampleWeight,
      weight_id: ctx.getWeightList().length + 200,
      arch_id: arch ? arch.arch_id : null,
      arch_slug: arch ? arch.slug : null,
      arch_name: arch ? arch.name : null,
      storage_root_name: rootName,
      base_rel_dir: baseRelDir,
      name: input.name,
      storage_rel_path: input.storage_rel_path,
      full_disk_path: `/mnt/${rootName}/${relCombined}`,
      weight_kind: input.weight_kind,
      dataset_ids: input.dataset_ids,
      description: input.description ?? null,
      disk_status: "unchecked",
      size_bytes: null,
      file_count: null,
    };
    ctx.setWeightList([...ctx.getWeightList(), created]);
    return Response.json(created, { status: 201 });
  }
  const standaloneOnly = ctx.url.searchParams.get("standalone_only") === "true";
  const archParam = ctx.url.searchParams.get("arch_id");
  const items = ctx.getWeightList().filter((item) => {
    if (standaloneOnly) return item.arch_id == null;
    if (archParam !== null) return item.arch_id === Number(archParam);
    return true;
  });
  const totalSize = items.reduce((acc, item) => acc + (item.size_bytes ?? 0), 0);
  return Response.json({ items, total_count: items.length, total_size_bytes: totalSize });
}

function handleSingleWeightRoute(ctx: WeightRouteCtx): Response | null {
  const weightMatch = /^\/api\/models\/weights\/(\d+)(\/status)?$/u.exec(ctx.url.pathname);
  if (!weightMatch) return null;
  const weightId = Number(weightMatch[1]);
  const isStatus = Boolean(weightMatch[2]);
  const existing = ctx.getWeightList().find((item) => item.weight_id === weightId) ?? sampleWeight;

  if (isStatus && ctx.method === "POST") {
    const input = ctx.body as { status: ModelWeight["status"] };
    const updated: ModelWeight = { ...existing, status: input.status };
    ctx.setWeightList(ctx.getWeightList().map((w) => (w.weight_id === weightId ? updated : w)));
    return Response.json(updated);
  }
  if (!isStatus && ctx.method === "PATCH") {
    const input = ctx.body as Partial<ModelWeight>;
    const archPatch = resolveWeightArchPatch(ctx.getArchList(), existing, input);
    const updated: ModelWeight = { ...existing, ...input, ...archPatch };
    ctx.setWeightList(ctx.getWeightList().map((w) => (w.weight_id === weightId ? updated : w)));
    return Response.json(updated);
  }
  return Response.json(existing);
}

function resolveWeightArchPatch(
  archList: readonly ModelArchitecture[],
  existing: ModelWeight,
  input: Partial<ModelWeight>,
): Partial<ModelWeight> {
  if (!("arch_id" in input)) return {};
  if (input.arch_id == null) {
    return { arch_id: null, arch_name: null, arch_slug: null };
  }
  const targetArch = archList.find((a) => a.arch_id === input.arch_id);
  return {
    arch_id: input.arch_id,
    arch_name: targetArch?.name ?? existing.arch_name,
    arch_slug: targetArch?.slug ?? existing.arch_slug,
  };
}
