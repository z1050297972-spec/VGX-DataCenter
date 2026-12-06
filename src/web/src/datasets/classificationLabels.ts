// 分类名称是服务端词表的纯投影；不复制编码表，不从 Markdown 推测分类（M1.5-03）。
import type { components } from "../api/schema";

type Term = components["schemas"]["VocabularyTerm"];
type CandidateOption = components["schemas"]["FilterOption"];
/** 筛选协议的空标注专用值，区别于词表编码 unknown；不能写成数据集标注。 */
export const UNLABELED_FILTER = "unlabeled";

/**
 * 将场景或单个任务的编码投影为中文名。
 */
export function classificationName(
  value: unknown,
  terms: readonly Term[] | undefined,
  candidates?: readonly CandidateOption[],
): string {
  if (typeof value !== "string" || !value) return "未标注";
  return (
    terms?.find((term) => term.code === value)?.name ??
    candidates?.find((opt) => opt.value === value && opt.value !== UNLABELED_FILTER)?.label ??
    value
  );
}

/**
 * 将场景或任务数组按保存顺序显示为中文名称。
 */
export function classificationTasks(
  value: unknown,
  terms: readonly Term[] | undefined,
  candidates?: readonly CandidateOption[],
): string {
  if (!Array.isArray(value)) return "未标注";
  const values: unknown[] = value;
  const codes = values.filter(
    (item): item is string => typeof item === "string" && item.length > 0,
  );
  return (
    [...new Set(codes)].map((code) => classificationName(code, terms, candidates)).join("、") ||
    "未标注"
  );
}

/**
 * 显示多个场景，并兼容尚未保存为数组的旧导航原文。
 */
export function classificationScenes(
  value: unknown,
  terms: readonly Term[] | undefined,
  candidates?: readonly CandidateOption[],
): string {
  return classificationTasks(typeof value === "string" ? [value.trim()] : value, terms, candidates);
}
