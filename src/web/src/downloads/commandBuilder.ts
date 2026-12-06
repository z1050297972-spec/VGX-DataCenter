// 方案 A（终端优先）rdp-dl 命令行构造器与 Hugging Face URL 解析纯函数。
/** 远端 Hugging Face 仓库类型。 */
export type DownloadRepoType = "dataset" | "model";

/** 解析用户输入链接或 org/repo 后的结构化结果。 */
export interface ParsedRepoInput {
  /** 规范化的 org/repo；用户输入不完整时原样返回去首尾空白后的文本。 */
  repo: string;
  /** 识别或回退得到的仓库类型。 */
  repoType: DownloadRepoType;
  /** 从链接 /tree/<rev> 提取的分支或 commit；未出现时为 undefined。 */
  revision?: string;
  /** 从链接 /tree/<rev>/<subdir> 提取的子目录；未出现时为 undefined。 */
  subdir?: string;
  /** 是否识别为完整 huggingface.co / hf-mirror.com 链接。 */
  detectedFromUrl: boolean;
}

/** 生成 rdp-dl 终端命令与平台工具参数所需的完整表单状态。 */
export interface RdpDlCommandInput {
  /** 用户输入的仓库标识或链接。 */
  repoInput: string;
  /** 仓库类型（dataset 或 model）。 */
  repoType: DownloadRepoType;
  /** 分支、标签或 commit，默认 main。 */
  revision: string;
  /** 目标可写存储根的绝对路径（未选时为空）。 */
  rootPath?: string;
  /** 相对分类目录（如 开源下载、模型权重）。 */
  targetDir: string;
  /** 目标目录名 / 新数据集名（留空时自动推导）。 */
  folderName: string;
  /** 空格分隔的指定子目录列表。 */
  subdir: string;
  /** 单子目录时是否剥离顶层目录前缀。 */
  stripSubdir: boolean;
  /** 是否跳过全部视频文件。 */
  excludeVideo: boolean;
  /** 空格分隔的排除相机列表。 */
  excludeCamera: string;
  /** 空格分隔的包含 Glob 规则。 */
  include: string;
  /** 空格分隔的排除 Glob 规则。 */
  exclude: string;
  /** 并发下载线程数。 */
  workers: number;
  /** 全局限速（MiB/s），0 表示不限速。 */
  limitRate: number;
  /** 镜像或官方站地址。 */
  endpoint: string;
  /** 代理策略（none / auto / 自定义 URL）。 */
  proxy: string;
  /** 是否套用 systemd-run --user 防断连包装。 */
  useSystemd: boolean;
}

/** 生成的三条 rdp-dl 终端命令与平台工具参数映射。 */
export interface BuiltRdpDlCommands {
  /** 解析后的标准仓库标识（可为空串）。 */
  repo: string;
  /** 最终落盘目录绝对路径（或含占位符的预览路径）。 */
  targetPath: string;
  /** 自动推导的目录名 / 数据集名。 */
  derivedFolderName: string;
  /** 终端下载命令（含可选 systemd-run 包装）。 */
  downloadCmd: string;
  /** 终端只读探测命令（rdp-dl inspect）。 */
  inspectCmd: string;
  /** 终端离线完整性校验命令（rdp-dl verify --hash）。 */
  verifyCmd: string;
  /** 与 docs/tools/examples/rdp-dl.toml 对齐的平台工具参数。 */
  toolParams: Record<string, string | number | boolean>;
}

const HF_HOSTS = new Set(["huggingface.co", "www.huggingface.co", "hf-mirror.com"]);
const SAFE_SHELL_TOKEN_RE = /^[a-zA-Z0-9_./:=,@+-]+$/;
const SAFE_NAME_REPLACE_RE = /[^a-zA-Z0-9._\u4e00-\u9fff-]+/g;
// 数据集内部结构目录名集合：单结构目录下载时不替代仓库名，避免多个仓库均被命名为 meta/data。
const STRUCTURAL_SUBDIR_NAMES = new Set([
  "meta",
  "data",
  "videos",
  "video",
  "images",
  "episodes",
  "annotations",
  "lerobot",
]);

/**
 * 解析 Hugging Face / hf-mirror.com 链接或 org/repo 简写。
 * @param raw - 原始用户输入。
 * @param fallbackType - 无法从链接推断类型时的默认类型。
 * @returns 规范化的仓库标识、类型以及可选 revision/subdir。
 */
export function parseRepoInput(raw: string, fallbackType: DownloadRepoType): ParsedRepoInput {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { repo: "", repoType: fallbackType, detectedFromUrl: false };
  }
  const urlParsed = tryParseHfUrl(trimmed);
  if (urlParsed) return urlParsed;
  const cleaned = trimmed.replace(/^\/+|\/+$/g, "");
  if (cleaned.startsWith("datasets/")) {
    return {
      repo: cleaned.slice("datasets/".length),
      repoType: "dataset",
      detectedFromUrl: false,
    };
  }
  if (cleaned.startsWith("models/")) {
    return {
      repo: cleaned.slice("models/".length),
      repoType: "model",
      detectedFromUrl: false,
    };
  }
  return { repo: cleaned, repoType: fallbackType, detectedFromUrl: false };
}

function tryParseHfUrl(trimmed: string): ParsedRepoInput | null {
  const candidate = /^(https?:)?\/\//i.test(trimmed)
    ? trimmed
    : /^(huggingface\.co|www\.huggingface\.co|hf-mirror\.com)\//i.test(trimmed)
      ? `https://${trimmed}`
      : null;
  if (!candidate) return null;
  let parsed: URL;
  try {
    parsed = new URL(candidate.startsWith("//") ? `https:${candidate}` : candidate);
  } catch {
    return null;
  }
  if (!HF_HOSTS.has(parsed.hostname.toLowerCase())) return null;
  const segments = parsed.pathname
    .split("/")
    .filter(Boolean)
    .map((item) => safeDecodeSegment(item));
  return extractHfPathParts(segments);
}

function extractHfPathParts(segments: readonly string[]): ParsedRepoInput | null {
  if (segments.length < 2) return null;
  let idx = 0;
  let repoType: DownloadRepoType = "model";
  if (segments[0] === "datasets") {
    repoType = "dataset";
    idx = 1;
  } else if (segments[0] === "models") {
    repoType = "model";
    idx = 1;
  }
  const org = segments[idx];
  const name = segments[idx + 1];
  if (!org || !name) return null;
  const repo = `${org}/${name}`;
  const rest = segments.slice(idx + 2);
  let revision: string | undefined;
  let subdir: string | undefined;
  if ((rest[0] === "tree" || rest[0] === "blob") && rest[1]) {
    revision = rest[1];
    if (rest[0] === "tree" && rest.length > 2) {
      subdir = rest.slice(2).join("/");
    } else if (rest[0] === "blob" && rest.length > 3) {
      subdir = rest.slice(2, -1).join("/");
    }
  }
  return { repo, repoType, revision, subdir, detectedFromUrl: true };
}

function safeDecodeSegment(segment: string): string {
  try {
    return decodeURIComponent(segment);
  } catch {
    return segment;
  }
}

/**
 * 切分用户以空格或引号分隔的多值参数（如子目录、相机名、Glob 规则）。
 * @param raw - 原始输入框文本。
 * @returns 非空词元列表。
 */
export function splitShellTokens(raw: string): string[] {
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

/**
 * 按仓库标识与可选子目录推导安全、简短的默认落盘目录名。
 * @param repo - 仓库标识（如 lerobot/svla_so101_pickplace）。
 * @param subdir - 可选子目录参数字符串。
 * @param stripSubdir - 是否启用单子目录剥离。
 * @returns 清理后的目录名。
 */
export function deriveDefaultFolderName(repo: string, subdir = "", stripSubdir = false): string {
  const subdirs = splitShellTokens(subdir);
  const subLeaf = subdirs[0]?.split("/").filter(Boolean).at(-1) ?? "";
  const repoLeaf = repo.split("/").filter(Boolean).at(-1) ?? "";
  const candidate =
    stripSubdir &&
    subdirs.length === 1 &&
    subLeaf &&
    !STRUCTURAL_SUBDIR_NAMES.has(subLeaf.toLowerCase())
      ? subLeaf
      : repoLeaf;
  const cleaned = candidate.replace(SAFE_NAME_REPLACE_RE, "_").replace(/^[._]+|[._]+$/g, "");
  return cleaned || "downloaded_dataset";
}

/**
 * 组合可写存储根、相对分类目录与目标目录名，得到规范落盘路径。
 * @param rootPath - 存储根绝对路径；未选时输出占位提示。
 * @param targetDir - 相对分类目录（如 开源下载）。
 * @param folderName - 最终目录名。
 * @returns 规范路径字符串。
 */
export function joinStoragePath(
  rootPath: string | undefined,
  targetDir: string,
  folderName: string,
): string {
  const base = rootPath?.trim().replace(/\/+$/g, "") || "<可写存储根>";
  const parts = [targetDir, folderName]
    .map((part) => part.trim().replace(/^\/+|\/+$/g, ""))
    .filter(Boolean);
  return parts.length > 0 ? `${base}/${parts.join("/")}` : base;
}

/**
 * 根据表单状态同步构造 rdp-dl download / inspect / verify 命令及平台工具参数。
 * @param input - 下载工作台表单状态。
 * @returns 三条可直接复制的终端命令与提交给 /api/tools/rdp-dl/* 的参数对象。
 */
export function buildRdpDlCommands(input: RdpDlCommandInput): BuiltRdpDlCommands {
  const parsed = parseRepoInput(input.repoInput, input.repoType);
  const repo = parsed.repo;
  const displayRepo = repo || "<org/repo>";
  const derivedFolderName = deriveDefaultFolderName(repo, input.subdir, input.stripSubdir);
  const finalFolderName = input.folderName.trim() || derivedFolderName;
  const targetPath = joinStoragePath(input.rootPath, input.targetDir, finalFolderName);
  const sharedFlags = buildSharedFilterFlags(input);
  const downloadArgv = buildDownloadArgv(displayRepo, targetPath, input, sharedFlags);
  const inspectArgv = ["rdp-dl", "inspect", displayRepo, "--type", input.repoType, ...sharedFlags];
  const verifyArgv = ["rdp-dl", "verify", targetPath, "--hash"];
  const downloadCmd = input.useSystemd
    ? wrapSystemdCommand(finalFolderName, downloadArgv)
    : formatShellCommand(downloadArgv);
  return {
    repo,
    targetPath,
    derivedFolderName,
    downloadCmd,
    inspectCmd: formatShellCommand(inspectArgv),
    verifyCmd: formatShellCommand(verifyArgv),
    toolParams: buildToolParams(repo, input),
  };
}

function buildSharedFilterFlags(input: RdpDlCommandInput): string[] {
  const flags: string[] = [];
  const rev = input.revision.trim();
  if (rev && rev !== "main") flags.push("--revision", rev);
  const subdirs = splitShellTokens(input.subdir);
  if (subdirs.length > 0) flags.push("--subdir", ...subdirs);
  if (input.excludeVideo) flags.push("--exclude-video");
  const cameras = splitShellTokens(input.excludeCamera);
  if (cameras.length > 0) flags.push("--exclude-camera", ...cameras);
  const includes = splitShellTokens(input.include);
  if (includes.length > 0) flags.push("--include", ...includes);
  const excludes = splitShellTokens(input.exclude);
  if (excludes.length > 0) flags.push("--exclude", ...excludes);
  const endpoint = input.endpoint.trim();
  if (endpoint && endpoint !== "https://hf-mirror.com") flags.push("--endpoint", endpoint);
  const proxy = input.proxy.trim();
  if (proxy && proxy !== "none") flags.push("--proxy", proxy);
  return flags;
}

function buildDownloadArgv(
  displayRepo: string,
  targetPath: string,
  input: RdpDlCommandInput,
  sharedFlags: readonly string[],
): string[] {
  const argv = ["rdp-dl", "download", displayRepo, "--type", input.repoType, "-o", targetPath];
  const subdirs = splitShellTokens(input.subdir);
  if (input.stripSubdir && subdirs.length === 1) argv.push("--strip-subdir");
  if (Number.isFinite(input.workers) && input.workers > 0 && input.workers !== 8) {
    argv.push("--workers", String(Math.round(input.workers)));
  }
  if (Number.isFinite(input.limitRate) && input.limitRate > 0) {
    argv.push("--limit-rate", String(input.limitRate));
  }
  argv.push(...sharedFlags);
  return argv;
}

function wrapSystemdCommand(folderName: string, argv: readonly string[]): string {
  const slug =
    folderName
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 36) || "job";
  const prefix = ["systemd-run", "--user", `--unit=rdp-dl-${slug}`, "--collect"];
  return formatShellCommand([...prefix, ...argv]);
}

function buildToolParams(
  repo: string,
  input: RdpDlCommandInput,
): Record<string, string | number | boolean> {
  const params: Record<string, string | number | boolean> = {
    repo,
    repo_type: input.repoType,
    revision: input.revision.trim() || "main",
    endpoint: input.endpoint.trim() || "https://hf-mirror.com",
    proxy: input.proxy.trim() || "none",
  };
  if (input.subdir.trim()) params.subdir = input.subdir.trim();
  if (input.stripSubdir) params.strip_subdir = true;
  if (input.excludeVideo) params.exclude_video = true;
  if (input.excludeCamera.trim()) params.exclude_camera = input.excludeCamera.trim();
  if (input.include.trim()) params.include = input.include.trim();
  if (input.exclude.trim()) params.exclude = input.exclude.trim();
  if (Number.isFinite(input.workers) && input.workers > 0) {
    params.workers = Math.round(input.workers);
  }
  if (Number.isFinite(input.limitRate) && input.limitRate > 0) {
    params.limit_rate = input.limitRate;
  }
  return params;
}

function formatShellCommand(argv: readonly string[]): string {
  return argv.map(quoteShellToken).join(" ");
}

function quoteShellToken(token: string): string {
  if (!token) return "''";
  if (SAFE_SHELL_TOKEN_RE.test(token)) return token;
  return `'${token.replaceAll("'", "'\"'\"'")}'`;
}
