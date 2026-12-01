// 与后端 manifest.build_command_argv 对齐的纯前端命令行预览工具（ADR 0013）。
import type { ToolParam } from "../api/tools";

/** 构造工具命令行实时预览所需的显式输入。 */
export interface CommandPreviewInput {
  /** 可执行文件绝对路径或展示名。 */
  executable: string;
  /** 工具根目录绝对路径。 */
  toolDir: string;
  /** 当前模式或工具的命令参数模板列表。 */
  args: readonly string[];
  /** 当前模式适用的参数定义列表。 */
  params: readonly ToolParam[];
  /** 表单当前填写的参数键值映射。 */
  values: Record<string, string | number | boolean | undefined>;
  /** 展示用的输入路径占位说明。 */
  inputPlaceholder: string;
  /** 展示用的输出目录占位说明。 */
  outputPlaceholder: string;
  /** 是否自动追加未在 args 中显式引用的 flag/false_flag 参数。 */
  appendFlags: boolean;
}

const PLACEHOLDER_RE = /\{([a-zA-Z0-9_.]+)\}/g;
const EXACT_PLACEHOLDER_RE = /^\{param\.([a-zA-Z0-9_]+)\}$/;
const SAFE_SHELL_TOKEN_RE = /^[a-zA-Z0-9_./:=,@+-]+$/;

/**
 * 按工具清单模板与当前表单值即时拼出可核对的 CLI 命令行预览文本。
 *
 * @param input - 命令模板、参数定义、表单值与占位路径。
 * @returns shell 安全引号转义后的完整命令行预览字符串。
 * @throws 无。
 * @sideEffects 无。
 * @timeSemantics 同步纯函数，随表单输入实时计算。
 */
export function buildCommandPreview(input: CommandPreviewInput): string {
  const vars = buildTemplateVars(input);
  const byKey = new Map(input.params.map((spec) => [spec.key, spec]));
  const used = new Set<string>();
  const argv: string[] = [input.executable];
  for (const token of input.args) {
    argv.push(...expandToken(token, vars, byKey, used));
  }
  if (input.appendFlags) {
    appendFlagParams(argv, input.params, input.values, used);
  }
  return argv.map(quoteShellToken).join(" ");
}

function buildTemplateVars(input: CommandPreviewInput): Map<string, string> {
  const vars = new Map<string, string>([
    ["tool_dir", input.toolDir],
    ["input_path", input.inputPlaceholder],
    ["output_dir", input.outputPlaceholder],
    ["scratch_dir", "<本机临时目录>"],
  ]);
  for (const spec of input.params) {
    const raw = effectiveValue(spec, input.values[spec.key]);
    if (raw !== undefined && raw !== "") {
      vars.set(`param.${spec.key}`, String(raw));
    }
  }
  return vars;
}

function effectiveValue(
  spec: ToolParam,
  raw: string | number | boolean | undefined,
): string | number | boolean | undefined {
  if (raw !== undefined) return raw;
  if (spec.default !== null && spec.default !== undefined) return spec.default;
  return spec.kind === "bool" ? false : undefined;
}

function expandToken(
  token: string,
  vars: Map<string, string>,
  byKey: Map<string, ToolParam>,
  used: Set<string>,
): string[] {
  const exact = EXACT_PLACEHOLDER_RE.exec(token);
  if (exact) {
    const key = exact[1] ?? "";
    const spec = byKey.get(key);
    if (spec?.kind === "tokens") {
      used.add(key);
      const raw = vars.get(`param.${key}`);
      return raw ? splitShellTokens(raw) : [`<未填:${key}>`];
    }
  }
  const rendered = token.replace(PLACEHOLDER_RE, (_all, name: string) => {
    if (name.startsWith("param.")) used.add(name.slice("param.".length));
    return vars.get(name) ?? `<未填:${name}>`;
  });
  return [rendered];
}

function appendFlagParams(
  argv: string[],
  specs: readonly ToolParam[],
  values: Record<string, string | number | boolean | undefined>,
  used: Set<string>,
): void {
  for (const spec of specs) {
    if (used.has(spec.key)) continue;
    const value = effectiveValue(spec, values[spec.key]);
    if (value === undefined || value === "") continue;
    if (spec.kind === "bool") {
      appendBoolFlag(argv, spec, value === true);
      continue;
    }
    if (!spec.flag) continue;
    if (spec.kind === "tokens") {
      const tokens = splitShellTokens(String(value));
      if (tokens.length > 0) argv.push(spec.flag, ...tokens);
      continue;
    }
    argv.push(spec.flag, String(value));
  }
}

function appendBoolFlag(argv: string[], spec: ToolParam, enabled: boolean): void {
  if (enabled && spec.flag) {
    argv.push(spec.flag);
  } else if (!enabled && spec.false_flag) {
    argv.push(spec.false_flag);
  }
}

function splitShellTokens(raw: string): string[] {
  const result: string[] = [];
  const tokenRe = /"([^"]*)"|'([^']*)'|(\S+)/g;
  let match = tokenRe.exec(raw);
  while (match !== null) {
    const piece = match[1] ?? match[2] ?? match[3] ?? "";
    if (piece) result.push(piece);
    match = tokenRe.exec(raw);
  }
  return result;
}

function quoteShellToken(token: string): string {
  if (!token) return "''";
  if (SAFE_SHELL_TOKEN_RE.test(token)) return token;
  return `'${token.replaceAll("'", "'\"'\"'")}'`;
}
