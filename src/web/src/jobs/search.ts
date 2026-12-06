// 作业筛选的 Router 边界（08、规范 10.6），不自行解析 URLSearchParams。
import { JOB_PAGE_LIMIT, JOB_CURSOR_MAX_CHARS } from "../api/jobs";
import type { JobSearch } from "../api/jobs";

const JOB_TYPE_MAX_CHARS = 64;
const JOB_QUERY_MAX_CHARS = 200;

/**
 * 校验 TanStack Router 提供的未信任筛选值。
 * @param _search - Router 已解析的键值；数字 limit 可为安全整数 number 或规范十进制字符串。
 * @returns 类型化 JobSearch；支持 state、type_name、q（空白归一化为 undefined）、limit（1-100）与 cursor（最长 512 字符）。
 * @throws Error 已知字段类型、枚举、范围、数组或游标长度非法；固定文案“作业筛选参数不合法”，不包含原值。
 */
export function validateJobSearch(_search: Record<string, unknown>): JobSearch {
  return {
    state: stateField(_search.state),
    type_name: typeNameField(_search.type_name),
    q: queryField(_search.q),
    exclude_subjobs: excludeSubjobsField(_search.exclude_subjobs),
    limit: limitField(_search.limit),
    cursor: cursorField(_search.cursor),
  };
}

function excludeSubjobsField(value: unknown): JobSearch["exclude_subjobs"] {
  if (value === undefined || value === false || value === "false") return undefined;
  if (value === true || value === "true" || value === 1 || value === "1") return true;
  throw new Error("作业筛选参数不合法");
}

function stateField(value: unknown): JobSearch["state"] {
  if (value === undefined) return undefined;
  switch (value) {
    case "queued":
      return "queued";
    case "running":
      return "running";
    case "cancelling":
      return "cancelling";
    case "completed":
      return "completed";
    case "cancelled":
      return "cancelled";
    case "interrupted":
      return "interrupted";
    default:
      throw new Error("作业筛选参数不合法");
  }
}

function typeNameField(value: unknown): JobSearch["type_name"] {
  if (value === undefined) return undefined;
  if (
    typeof value !== "string" ||
    !value.trim() ||
    value.trim() !== value ||
    value.length > JOB_TYPE_MAX_CHARS
  ) {
    throw new Error("作业筛选参数不合法");
  }
  return value;
}

// 关键词只接受字符串，空串与纯空白归一化为 undefined；数组或非字符串触发非法筛选。
function queryField(value: unknown): JobSearch["q"] {
  if (value === undefined) return undefined;
  if (typeof value !== "string") {
    throw new Error("作业筛选参数不合法");
  }
  const normalized = value.trim();
  if (normalized.length > JOB_QUERY_MAX_CHARS) {
    throw new Error("作业筛选参数不合法");
  }
  return normalized ? normalized : undefined;
}

function limitField(value: unknown): JobSearch["limit"] {
  if (value === undefined) return undefined;
  const number = typeof value === "string" && /^[1-9][0-9]*$/.test(value) ? Number(value) : value;
  if (
    typeof number !== "number" ||
    !Number.isSafeInteger(number) ||
    number < 1 ||
    number > JOB_PAGE_LIMIT
  ) {
    throw new Error("作业筛选参数不合法");
  }
  return number;
}

function cursorField(value: unknown): JobSearch["cursor"] {
  if (value === undefined) return undefined;
  if (typeof value !== "string" || !value || value.length > JOB_CURSOR_MAX_CHARS) {
    throw new Error("作业筛选参数不合法");
  }
  return value;
}
