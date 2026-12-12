// 模型架构准入与权重仓库页面测试夹具：纯内存 HTTP 替身，覆盖三页签、审核抽屉、扫描防呆与数据集嵌入卡片。
import type { FetchImplementation } from "../api/client";
import type { Account } from "../api/accounts";
import type {
  AdmissionMatrixItem,
  CheckSpec,
  DatasetArchCheck,
  ModelArchitecture,
  ModelSettings,
  ModelTemplate,
  ModelWeight,
  PassedManifestExport,
  SaveManifestInput,
  SavedManifestResult,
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

export const sampleMatrixItems: AdmissionMatrixItem[] = [
  {
    dataset_id: "dataset-14",
    dataset_name: "libero_10",
    data_origin: "open_source",
    robot_model: "franka",
    fps: 20,
    current_data_signature: "sig-libero-1",
    check_id: 10,
    last_job_id: 88,
    checked_data_signature: "sig-libero-1",
    checked_spec_version: 2,
    auto_verdict: "partial_pass",
    subset_total: 4,
    subset_passed: 2,
    subset_warned: 1,
    subset_failed: 0,
    subset_skipped_offline: 1,
    pipeline_decision: "pending_review",
    decision_note: null,
    freshness: "fresh",
    checked_at: "2026-12-05T09:00:00Z",
    reviewed_by_name: null,
    reviewed_at: null,
    dataset_removed: false,
  },
  {
    dataset_id: "dataset-20",
    dataset_name: "kitchen_stale",
    data_origin: "real",
    robot_model: "g2a",
    fps: 30,
    current_data_signature: "sig-new",
    check_id: 11,
    last_job_id: 89,
    checked_data_signature: "sig-old",
    checked_spec_version: 1,
    auto_verdict: "pass",
    subset_total: 2,
    subset_passed: 2,
    subset_warned: 0,
    subset_failed: 0,
    subset_skipped_offline: 0,
    pipeline_decision: "ready",
    decision_note: "旧版本已核验",
    freshness: "stale_both",
    checked_at: "2026-12-04T09:00:00Z",
    reviewed_by_name: "管理员",
    reviewed_at: "2026-12-04T10:00:00Z",
    dataset_removed: false,
  },
];

export const sampleCheckDetail: DatasetArchCheck = {
  check_id: 10,
  dataset_id: "dataset-14",
  dataset_name: "libero_10",
  arch_id: 1,
  arch_slug: "lingbot_vla_v2",
  arch_name: "LingBot-VLA v2",
  current_spec_version: 2,
  current_data_signature: "sig-libero-1",
  last_job_id: 88,
  checked_data_signature: "sig-libero-1",
  checked_spec_version: 2,
  auto_verdict: "partial_pass",
  subset_total: 2,
  subset_passed: 1,
  subset_warned: 0,
  subset_failed: 0,
  subset_skipped_offline: 1,
  auto_report: {
    version: 1,
    deep: false,
    spec_version: 2,
    checked_at: "2026-12-05T09:00:00Z",
    subsets: [
      {
        subset_path: "/mnt/dataset1/lerobot/libero_10_sub1",
        storage_root_name: "dataset1",
        source_label: "sub1",
        status: "pass",
        verdict: "pass",
        offline_reason: null,
        shallow: {
          codebase_version: "v2.1",
          normalized_version: "2.1",
          robot_type: "franka",
          fps: 20,
          total_episodes: 100,
          total_frames: 24000,
          total_tasks: 2,
        },
        l1_checks: [
          {
            layer: "L1",
            code: "l1.version_allowed",
            status: "pass",
            title: "LeRobot 版本允许",
            detail: "检测到 v2.1 符合允许列表",
          },
          {
            layer: "L1",
            code: "l1.zero_b_frames",
            status: "pass",
            title: "视频零 B 帧校验",
            detail: "抽样视频均为 0 B 帧",
          },
        ],
        l2_checks: [
          {
            layer: "L2",
            code: "l2.camera_count",
            status: "warn",
            title: "相机路数告警",
            detail: "当前仅 2 路相机，低于建议 3 路",
          },
        ],
        evidence: {
          state_names: ["left_joint_0", "gripper"],
          action_names: ["act_joint_0", "act_gripper"],
          state_dim_ranges: [
            {
              index: 0,
              name: "left_joint_0",
              min_value: -1.5,
              p50_value: 0.1,
              max_value: 1.5,
              std_value: 0.42,
            },
            {
              index: 1,
              name: "gripper",
              min_value: 0,
              p50_value: 0.5,
              max_value: 1,
              std_value: 0.35,
            },
          ],
          action_dim_ranges: [
            {
              index: 0,
              name: "act_joint_0",
              min_value: -1.4,
              p50_value: 0.12,
              max_value: 1.4,
              std_value: 0.41,
            },
          ],
          video_keys: [
            {
              key: "observation.images.top",
              declared_shape: [480, 640, 3],
              declared_height: 480,
              declared_width: 640,
              declared_codec: "h264",
              declared_fps: 20,
              is_depth_map: false,
              aspect_ratio: 1.333,
              probed_files: 3,
              probed_codec: "h264",
              probed_height: 480,
              probed_width: 640,
              has_b_frames: false,
              probe_errors: [],
            },
          ],
          sample_tasks: ["pick up the red block", "place cup on tray"],
          sampled_episode_indices: [0, 1, 2],
          sampled_frame_count: 600,
        },
        l1_fail_count: 0,
        l2_warn_count: 1,
      },
      {
        subset_path: "/mnt/offline_nas/libero_10_sub2",
        storage_root_name: "offline_nas",
        source_label: "sub2",
        status: "skipped_offline",
        verdict: "skipped_offline",
        offline_reason: "not_mounted",
        offline_detail: "存储根「offline_nas」离线：没挂载",
        shallow: null,
        l1_checks: [],
        l2_checks: [],
        evidence: null,
        l1_fail_count: 0,
        l2_warn_count: 0,
      },
    ],
  },
  manual_checklist: {
    items: [{ key: "state_action_semantics", status: "pass", note: "左臂顺序正确" }],
  },
  pipeline_decision: "pending_review",
  decision_note: null,
  freshness: "fresh",
  checked_at: "2026-12-05T09:00:00Z",
  reviewed_by_id: null,
  reviewed_by_name: null,
  reviewed_at: null,
  dataset_links: [],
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

export const sampleManifest: PassedManifestExport = {
  schema_version: "1.0",
  arch_id: 1,
  arch_slug: "lingbot_vla_v2",
  arch_name: "LingBot-VLA v2",
  spec_version: 2,
  exported_at: "2026-12-05T10:15:00Z",
  export_filters: {
    include_warn: true,
    only_ready: false,
    exclude_stale: false,
    dataset_ids: [],
    subset_paths: [],
  },
  dataset_count: 1,
  subset_count: 1,
  datasets: [
    {
      dataset_id: "dataset-14",
      dataset_name: "libero_10",
      data_signature: "sig-libero-1",
      freshness: "fresh",
      auto_verdict: "partial_pass",
      pipeline_decision: "ready",
      passed_subsets: [
        {
          subset_path: "/mnt/dataset1/lerobot/libero_10_sub1",
          subset_rel_path: "lerobot/libero_10_sub1",
          storage_root_name: "dataset1",
          verdict: "pass",
          codebase_version: "v2.1",
          normalized_version: "2.1",
          robot_type: "franka",
          fps: 20,
          total_episodes: 100,
          total_frames: 24000,
          camera_keys: ["observation.images.top"],
        },
      ],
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
  readonly matrixItems?: AdmissionMatrixItem[];
  readonly checkDetail?: DatasetArchCheck;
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
  let checkDetail: DatasetArchCheck = options.checkDetail ?? sampleCheckDetail;
  const matrixItems: AdmissionMatrixItem[] = options.matrixItems
    ? [...options.matrixItems]
    : [...sampleMatrixItems];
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
      getCheckDetail: () => checkDetail,
      setCheckDetail: (next) => {
        checkDetail = next;
      },
      matrixItems,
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
  readonly getCheckDetail: () => DatasetArchCheck;
  readonly setCheckDetail: (next: DatasetArchCheck) => void;
  readonly matrixItems: readonly AdmissionMatrixItem[];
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
      checks: [ctx.getCheckDetail()],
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
  readonly getCheckDetail: () => DatasetArchCheck;
  readonly setCheckDetail: (next: DatasetArchCheck) => void;
  readonly matrixItems: readonly AdmissionMatrixItem[];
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
  if (suffix === "/ensure-dir" || suffix === "/checks" || suffix === "/weights/scan") {
    return Response.json({ ...completedJob, job_id: "501" }, { status: 202 });
  }
  if (suffix === "/weights/scan/latest") {
    return Response.json({
      arch_id: archId,
      job: ctx.scanSnapshot ? { ...completedJob, job_id: "77" } : null,
      snapshot: ctx.scanSnapshot,
    });
  }
  if (suffix === "/manifest") return Response.json(sampleManifest);
  if (suffix === "/manifest/save" && ctx.method === "POST") {
    return handleManifestSaveRoute(ctx, archId, arch);
  }
  if (suffix === "/admission-matrix") return handleMatrixRoute(ctx, archId, arch);
  if (suffix.startsWith("/checks/")) return handleCheckDetailRoute(ctx, suffix);
  return null;
}

function handleManifestSaveRoute(
  ctx: ArchRouteCtx,
  archId: number,
  arch: ModelArchitecture,
): Response {
  const body = (ctx.body ?? {}) as Partial<SaveManifestInput>;
  const filters = {
    include_warn: body.include_warn ?? true,
    only_ready: body.only_ready ?? false,
    exclude_stale: body.exclude_stale ?? false,
    dataset_ids: body.dataset_ids ?? [],
    subset_paths: body.subset_paths ?? [],
  };
  const saved: SavedManifestResult = {
    file_path: `/var/lib/rdp/state/manifests/${arch.slug}-v${String(arch.spec_version)}-manifest.json`,
    filename: `${arch.slug}-v${String(arch.spec_version)}-manifest.json`,
    size_bytes: 1024,
    exported_at: sampleManifest.exported_at,
    manifest: {
      ...sampleManifest,
      arch_id: archId,
      arch_slug: arch.slug,
      arch_name: arch.name,
      spec_version: arch.spec_version,
      export_filters: filters,
    },
  };
  return Response.json(saved);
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

function handleMatrixRoute(ctx: ArchRouteCtx, archId: number, arch: ModelArchitecture): Response {
  const onlyStale = ctx.url.searchParams.get("only_stale") === "true";
  const search = ctx.url.searchParams.get("search")?.toLowerCase() ?? "";
  const filtered = ctx.matrixItems.filter(
    (item) =>
      (!onlyStale || item.freshness !== "fresh") &&
      (!search ||
        item.dataset_name.toLowerCase().includes(search) ||
        item.dataset_id.toLowerCase().includes(search)),
  );
  return Response.json({
    arch_id: archId,
    arch_slug: arch.slug,
    arch_name: arch.name,
    spec_version: arch.spec_version,
    total_count: filtered.length,
    verdict_counts: { pass: 1, partial_pass: 1 },
    freshness_counts: { fresh: 1, stale_both: 1 },
    decision_counts: { pending_review: 1, ready: 1 },
    items: filtered,
  });
}

function handleCheckDetailRoute(ctx: ArchRouteCtx, suffix: string): Response {
  if (suffix.endsWith("/review") && ctx.method === "PUT") {
    const payload = ctx.body as {
      pipeline_decision: DatasetArchCheck["pipeline_decision"];
      decision_note?: string | null;
      manual_checklist?: { key: string; status: string; note: string }[];
    };
    const updated: DatasetArchCheck = {
      ...ctx.getCheckDetail(),
      pipeline_decision: payload.pipeline_decision,
      decision_note: payload.decision_note ?? null,
      manual_checklist: { items: payload.manual_checklist ?? [] },
      reviewed_by_name: "管理员",
      reviewed_at: "2026-12-05T10:30:00Z",
    };
    ctx.setCheckDetail(updated);
    return Response.json(updated);
  }
  return Response.json(ctx.getCheckDetail());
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
