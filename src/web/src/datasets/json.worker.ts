// 数据集 JSON 的 Worker 入口（M1-04），用标准 JSON 解析器，不访问网络或文件系统。
// 保留原文而不 stringify 解析结果，避免改变未知字段、空白或超过 JS 安全整数的数值表示。
import { JSON_PAGE_CHARS, type JsonPage, type JsonRequest } from "./jsonProtocol";

/** 2 MiB 及以下文档保持原有 pretty() 词法重排路径，确保中小文档体验与数值精度零变化。 */
const PRETTY_INLINE_MAX_CHARS = 2 * 1024 * 1024;
/** 2 MiB 至 4 MiB 文档使用流式正则逐词分段格式化；超过 4 MiB 在校验语法后直接分页原文，避免千万级词法数组引发 V8 内存尖峰。 */
const PRETTY_STREAM_MAX_CHARS = 4 * 1024 * 1024;
/** 流式格式化缓冲区每累积 4096 片段归并一次，限制中间小字符串数组长度。 */
const STREAM_CHUNK_CAPACITY = 4096;
/** 流式格式化结果长度保护上限（8 MiB），防止极端深层缩进膨胀导致内存激增。 */
const PRETTY_OUTPUT_MAX_CHARS = 8 * 1024 * 1024;

const workerGlobal = self;
let text = "";
let valid = false;
workerGlobal.onmessage = (event: MessageEvent<JsonRequest>) => {
  const request = event.data;
  if (request.type === "load") {
    if (request.jsonl) {
      const parsed = parseJsonl(request.text, request.format);
      valid = parsed.valid;
      text = parsed.text;
    } else {
      try {
        JSON.parse(request.text);
        valid = true;
      } catch {
        valid = false;
      }
      text = request.format && valid ? formatVerifiedJson(request.text) : request.text;
    }
  }
  const totalPages = Math.max(1, Math.ceil(text.length / JSON_PAGE_CHARS));
  const page = request.type === "load" ? 0 : Math.max(0, Math.min(totalPages - 1, request.page));
  const response: JsonPage = {
    text: text.slice(page * JSON_PAGE_CHARS, (page + 1) * JSON_PAGE_CHARS),
    page,
    totalPages,
    valid,
  };
  workerGlobal.postMessage(response);
};

// JSON.stringify会舍入超过JS安全整数范围的数字；只重排已通过JSON.parse验证的原始词法，
// 保留数值、转义和键顺序。这里不解析业务内容，也不代替JSON.parse验证。
const opening = new Set<string | undefined>(["{", "["]);
const closing = new Set<string | undefined>(["}", "]"]);

function formatVerifiedJson(raw: string): string {
  if (raw.length <= PRETTY_INLINE_MAX_CHARS) {
    return pretty(raw);
  }
  if (raw.length <= PRETTY_STREAM_MAX_CHARS) {
    return streamPretty(raw);
  }
  return raw;
}

function pretty(raw: string): string {
  const tokens = raw.match(/"(?:\\.|[^"\\])*"|[{}\[\],:]|[^\s{}\[\],:"]+/g) ?? [];
  let depth = 0;
  let result = "";
  for (const [index, token] of tokens.entries()) {
    const previous = tokens[index - 1];
    const next = tokens[index + 1];
    if (opening.has(token)) {
      result += token;
      depth++;
      if (!closing.has(next)) result += "\n" + "  ".repeat(depth);
    } else if (closing.has(token)) {
      depth--;
      if (!opening.has(previous)) result += "\n" + "  ".repeat(depth);
      result += token;
    } else if (token === ",") result += ",\n" + "  ".repeat(depth);
    else if (token === ":") result += ": ";
    else result += token;
  }
  return result;
}

function formatJsonToken(
  token: string,
  previous: string | undefined,
  next: string | undefined,
  depth: number,
): { piece: string; nextDepth: number } {
  if (opening.has(token)) {
    const nextDepth = depth + 1;
    const piece = closing.has(next) ? token : `${token}\n${"  ".repeat(nextDepth)}`;
    return { piece, nextDepth };
  }
  if (closing.has(token)) {
    const nextDepth = depth - 1;
    const piece = opening.has(previous) ? token : `\n${"  ".repeat(nextDepth)}${token}`;
    return { piece, nextDepth };
  }
  if (token === ",") return { piece: `,\n${"  ".repeat(depth)}`, nextDepth: depth };
  if (token === ":") return { piece: ": ", nextDepth: depth };
  return { piece: token, nextDepth: depth };
}

function streamPretty(raw: string): string {
  const tokenRe = /"(?:\\.|[^"\\])*"|[{}\[\],:]|[^\s{}\[\],:"]+/g;
  let current = tokenRe.exec(raw)?.[0];
  if (current === undefined) return "";
  let previous: string | undefined;
  let depth = 0;
  let totalLength = 0;
  const segments: string[] = [];
  let chunkBuffer: string[] = [];
  while (current !== undefined) {
    const next = tokenRe.exec(raw)?.[0];
    const formatted = formatJsonToken(current, previous, next, depth);
    depth = formatted.nextDepth;
    totalLength += formatted.piece.length;
    if (totalLength > PRETTY_OUTPUT_MAX_CHARS) {
      return raw;
    }
    chunkBuffer.push(formatted.piece);
    if (chunkBuffer.length >= STREAM_CHUNK_CAPACITY) {
      segments.push(chunkBuffer.join(""));
      chunkBuffer = [];
    }
    previous = current;
    current = next;
  }
  if (chunkBuffer.length > 0) {
    segments.push(chunkBuffer.join(""));
  }
  return segments.join("");
}

// JSONL 按非空行逐行校验，保留 1 基行号与原始数值词法；超过安全阈值时校验后直接分页原文，任一非空行非法则整份回退原文。
function parseJsonl(raw: string, format: boolean | undefined): { text: string; valid: boolean } {
  const shouldFormat = Boolean(format) && raw.length <= PRETTY_STREAM_MAX_CHARS;
  const formattedEntries: string[] = [];
  let lineNumber = 0;
  let cursor = 0;
  while (cursor <= raw.length) {
    const newlineAt = raw.indexOf("\n", cursor);
    const end = newlineAt === -1 ? raw.length : newlineAt;
    lineNumber += 1;
    const trimmed = raw.slice(cursor, end).trim();
    if (trimmed) {
      try {
        JSON.parse(trimmed);
      } catch {
        return { text: raw, valid: false };
      }
      if (shouldFormat) {
        formattedEntries.push(`// #${String(lineNumber)}\n${formatVerifiedJson(trimmed)}`);
      }
    }
    if (newlineAt === -1) break;
    cursor = newlineAt + 1;
  }
  if (!formattedEntries.length) {
    return { text: raw, valid: true };
  }
  return { text: formattedEntries.join("\n\n"), valid: true };
}
