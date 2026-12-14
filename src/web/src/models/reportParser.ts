// 将后端 auto_report / manual_checklist 的通用 JsonValue 安全解析为强类型渲染视图。
// 为什么独立成模块：后端该两列存储版本化 JSON 快照，集中防御字段缺失与类型异常可避免 UI 渲染崩溃。
import type { ManualCheckStatus, ManualChecklistAnswer } from "../api/models";

export type CheckItemStatus = "pass" | "warn" | "fail" | "skipped" | "incomplete";

export interface CheckRepairTarget {
  readonly toolId: string;
  readonly mode: string;
}

export interface ParsedCheckItem {
  readonly layer: "L1" | "L2";
  readonly code: string;
  readonly status: CheckItemStatus;
  readonly title: string;
  readonly detail: string;
  /** 单条检查项附带的诊断证据（含可选的 recommended_tool_id / recommended_mode 快捷修复建议）。 */
  readonly evidence: Readonly<Record<string, unknown>> | null;
}

export interface ParsedDimRange {
  readonly index: number;
  readonly name: string | null;
  readonly minValue: number;
  readonly p50Value: number;
  readonly maxValue: number;
  readonly stdValue: number;
}

export interface ParsedVideoKey {
  readonly key: string;
  readonly declaredShape: readonly number[];
  readonly declaredHeight: number | null;
  readonly declaredWidth: number | null;
  readonly declaredCodec: string | null;
  readonly declaredFps: number | null;
  readonly isDepthMap: boolean;
  readonly aspectRatio: number | null;
  readonly probedFiles: number;
  readonly probedCodec: string | null;
  readonly probedHeight: number | null;
  readonly probedWidth: number | null;
  readonly hasBFrames: boolean | null;
  readonly probeErrors: readonly string[];
}

export interface ParsedEvidence {
  readonly stateNames: readonly string[];
  readonly actionNames: readonly string[];
  readonly stateDimRanges: readonly ParsedDimRange[];
  readonly actionDimRanges: readonly ParsedDimRange[];
  readonly videoKeys: readonly ParsedVideoKey[];
  readonly sampleTasks: readonly string[];
  readonly sampledEpisodeIndices: readonly number[];
  readonly sampledFrameCount: number;
}

export interface ParsedShallowSummary {
  readonly codebaseVersion: string | null;
  readonly normalizedVersion: string | null;
  readonly robotType: string | null;
  readonly fps: number | null;
  readonly totalEpisodes: number | null;
  readonly totalFrames: number | null;
  readonly totalTasks: number | null;
}

export interface ParsedSubsetReport {
  readonly subsetPath: string;
  readonly storageRootName: string | null;
  readonly sourceLabel: string | null;
  readonly verdict: "pass" | "warn" | "fail" | "skipped_offline" | "error";
  readonly offlineReason: string | null;
  readonly offlineDetail: string | null;
  readonly error: string | null;
  readonly shallow: ParsedShallowSummary | null;
  readonly l1Checks: readonly ParsedCheckItem[];
  readonly l2Checks: readonly ParsedCheckItem[];
  readonly evidence: ParsedEvidence | null;
  readonly l1FailCount: number;
  readonly l2WarnCount: number;
}

export interface ParsedAutoReport {
  readonly version: number;
  readonly deep: boolean;
  readonly specVersion: number | null;
  readonly checkedAt: string | null;
  readonly error: string | null;
  readonly subsets: readonly ParsedSubsetReport[];
}

type JsonRecord = Readonly<Record<string, unknown>>;

function asRecord(value: unknown): JsonRecord | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as JsonRecord)
    : null;
}

function asString(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function asNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function asBoolean(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

function asStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === "string");
}

function asNumberArray(value: unknown): number[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is number => typeof item === "number" && Number.isFinite(item));
}

function parseCheckStatus(raw: unknown): CheckItemStatus {
  if (
    raw === "pass" ||
    raw === "warn" ||
    raw === "fail" ||
    raw === "incomplete" ||
    raw === "skipped"
  )
    return raw;
  return "skipped";
}

// L1 失败项与 /tools 修复模式的内置兜底映射，兼容旧报告或未显式下发 evidence 推荐目标的场景。
const BUILTIN_CHECK_REPAIR_TARGETS: Readonly<Record<string, CheckRepairTarget>> = {
  l1_scalar_column_list_type: { toolId: "lerobot_lingbot_adapters", mode: "fix_scalar" },
  l1_v3_tasks_parquet_index: { toolId: "lerobot_lingbot_adapters", mode: "rw_rl" },
};

/**
 * 解析单条 L1/L2 检查项对应的 /tools 快捷修复目标。
 * 仅对 status === "fail" 的失败项生效，优先采信 evidence.recommended_tool_id / recommended_mode。
 */
export function resolveCheckRepairTarget(item: ParsedCheckItem): CheckRepairTarget | null {
  if (item.status !== "fail") return null;
  if (item.evidence) {
    const toolId = asString(item.evidence.recommended_tool_id)?.trim();
    const mode = asString(item.evidence.recommended_mode)?.trim();
    if (toolId && mode) {
      return { toolId, mode };
    }
  }
  return BUILTIN_CHECK_REPAIR_TARGETS[item.code] ?? null;
}

function parseCheckItem(raw: unknown, fallbackLayer: "L1" | "L2"): ParsedCheckItem | null {
  const rec = asRecord(raw);
  if (!rec) return null;
  const code = asString(rec.code) ?? "";
  const title = asString(rec.title) ?? code;
  if (!title) return null;
  return {
    layer: rec.layer === "L1" || rec.layer === "L2" ? rec.layer : fallbackLayer,
    code,
    status: parseCheckStatus(rec.status),
    title,
    detail: asString(rec.detail) ?? "",
    evidence: asRecord(rec.evidence),
  };
}

function parseDimRange(raw: unknown): ParsedDimRange | null {
  const rec = asRecord(raw);
  if (!rec) return null;
  const index = asNumber(rec.index);
  const minValue = asNumber(rec.min_value);
  const p50Value = asNumber(rec.p50_value);
  const maxValue = asNumber(rec.max_value);
  const stdValue = asNumber(rec.std_value);
  if (index === null || minValue === null || p50Value === null || maxValue === null) return null;
  return {
    index,
    name: asString(rec.name),
    minValue,
    p50Value,
    maxValue,
    stdValue: stdValue ?? 0,
  };
}

function parseVideoKey(raw: unknown): ParsedVideoKey | null {
  const rec = asRecord(raw);
  if (!rec) return null;
  const key = asString(rec.key);
  if (!key) return null;
  return {
    key,
    declaredShape: asNumberArray(rec.declared_shape),
    declaredHeight: asNumber(rec.declared_height),
    declaredWidth: asNumber(rec.declared_width),
    declaredCodec: asString(rec.declared_codec),
    declaredFps: asNumber(rec.declared_fps),
    isDepthMap: asBoolean(rec.is_depth_map) ?? false,
    aspectRatio: asNumber(rec.aspect_ratio),
    probedFiles: asNumber(rec.probed_files) ?? 0,
    probedCodec: asString(rec.probed_codec),
    probedHeight: asNumber(rec.probed_height),
    probedWidth: asNumber(rec.probed_width),
    hasBFrames: asBoolean(rec.has_b_frames),
    probeErrors: asStringArray(rec.probe_errors),
  };
}

function parseEvidence(raw: unknown): ParsedEvidence | null {
  const rec = asRecord(raw);
  if (!rec) return null;
  const stateRanges = Array.isArray(rec.state_dim_ranges)
    ? rec.state_dim_ranges
        .map(parseDimRange)
        .filter((item): item is ParsedDimRange => item !== null)
    : [];
  const actionRanges = Array.isArray(rec.action_dim_ranges)
    ? rec.action_dim_ranges
        .map(parseDimRange)
        .filter((item): item is ParsedDimRange => item !== null)
    : [];
  const videoKeys = Array.isArray(rec.video_keys)
    ? rec.video_keys.map(parseVideoKey).filter((item): item is ParsedVideoKey => item !== null)
    : [];
  return {
    stateNames: asStringArray(rec.state_names),
    actionNames: asStringArray(rec.action_names),
    stateDimRanges: stateRanges,
    actionDimRanges: actionRanges,
    videoKeys,
    sampleTasks: asStringArray(rec.sample_tasks),
    sampledEpisodeIndices: asNumberArray(rec.sampled_episode_indices),
    sampledFrameCount: asNumber(rec.sampled_frame_count) ?? 0,
  };
}

function parseShallow(raw: unknown): ParsedShallowSummary | null {
  const rec = asRecord(raw);
  if (!rec) return null;
  return {
    codebaseVersion: asString(rec.codebase_version),
    normalizedVersion: asString(rec.normalized_version),
    robotType: asString(rec.robot_type),
    fps: asNumber(rec.fps),
    totalEpisodes: asNumber(rec.total_episodes),
    totalFrames: asNumber(rec.total_frames),
    totalTasks: asNumber(rec.total_tasks),
  };
}

function parseSubsetVerdict(raw: unknown): ParsedSubsetReport["verdict"] {
  if (
    raw === "pass" ||
    raw === "warn" ||
    raw === "fail" ||
    raw === "skipped_offline" ||
    raw === "error"
  ) {
    return raw;
  }
  return "error";
}

function parseSubset(raw: unknown): ParsedSubsetReport | null {
  const rec = asRecord(raw);
  if (!rec) return null;
  const subsetPath = asString(rec.subset_path) ?? "";
  const l1Checks = Array.isArray(rec.l1_checks)
    ? rec.l1_checks
        .map((item) => parseCheckItem(item, "L1"))
        .filter((item): item is ParsedCheckItem => item !== null)
    : [];
  const l2Checks = Array.isArray(rec.l2_checks)
    ? rec.l2_checks
        .map((item) => parseCheckItem(item, "L2"))
        .filter((item): item is ParsedCheckItem => item !== null)
    : [];
  return {
    subsetPath,
    storageRootName: asString(rec.storage_root_name),
    sourceLabel: asString(rec.source_label),
    verdict: parseSubsetVerdict(rec.verdict ?? rec.status),
    offlineReason: asString(rec.offline_reason),
    offlineDetail: asString(rec.offline_detail),
    error: asString(rec.error),
    shallow: parseShallow(rec.shallow),
    l1Checks,
    l2Checks,
    evidence: parseEvidence(rec.evidence),
    l1FailCount: asNumber(rec.l1_fail_count) ?? 0,
    l2WarnCount: asNumber(rec.l2_warn_count) ?? 0,
  };
}

/** 解析 auto_report_json 为强类型结构；空或非法载荷返回 null。 */
export function parseAutoReport(raw: unknown): ParsedAutoReport | null {
  const rec = asRecord(raw);
  if (!rec) return null;
  const subsets = Array.isArray(rec.subsets)
    ? rec.subsets.map(parseSubset).filter((item): item is ParsedSubsetReport => item !== null)
    : [];
  return {
    version: asNumber(rec.version) ?? 1,
    deep: asBoolean(rec.deep) ?? false,
    specVersion: asNumber(rec.spec_version),
    checkedAt: asString(rec.checked_at),
    error: asString(rec.error),
    subsets,
  };
}

function parseManualStatus(raw: unknown): ManualCheckStatus {
  if (raw === "pending" || raw === "pass" || raw === "warn" || raw === "fail" || raw === "na") {
    return raw;
  }
  return "pending";
}

/** 解析 manual_checklist_json（支持 `{ items: [...] }` 或 `{ key: { status, note } }`）。 */
export function parseManualChecklist(raw: unknown): ManualChecklistAnswer[] {
  const rec = asRecord(raw);
  if (!rec) return [];
  if (Array.isArray(rec.items)) {
    const out: ManualChecklistAnswer[] = [];
    for (const entry of rec.items) {
      const item = asRecord(entry);
      const key = item ? asString(item.key) : null;
      if (item && key) {
        out.push({
          key,
          status: parseManualStatus(item.status),
          note: asString(item.note) ?? "",
        });
      }
    }
    return out;
  }
  const out: ManualChecklistAnswer[] = [];
  for (const [key, value] of Object.entries(rec)) {
    const entry = asRecord(value);
    if (entry) {
      out.push({
        key,
        status: parseManualStatus(entry.status),
        note: asString(entry.note) ?? "",
      });
    } else if (typeof value === "string") {
      out.push({ key, status: parseManualStatus(value), note: "" });
    }
  }
  return out;
}
