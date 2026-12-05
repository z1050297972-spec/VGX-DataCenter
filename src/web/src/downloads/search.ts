// 下载页 URL 查询参数仅允许非敏感的仓库标识与类型预填，不存放 Token 或凭据。
/** 开源下载页允许的 URL 查询参数。 */
export interface DownloadSearch {
  /** 可选预填的 Hugging Face 仓库标识或链接。 */
  repo?: string;
  /** 可选预填的仓库类型。 */
  type?: "dataset" | "model";
}

/**
 * 校验 /downloads 路由的 URL 查询参数。
 * @param input - 路由解析得到的原始查询对象。
 * @returns 安全的 DownloadSearch 对象，忽略未知或非法字段。
 */
export function validateDownloadSearch(input: Record<string, unknown>): DownloadSearch {
  const rawRepo = typeof input.repo === "string" ? input.repo.trim() : "";
  const rawType = input.type === "dataset" || input.type === "model" ? input.type : undefined;
  return {
    ...(rawRepo ? { repo: rawRepo } : {}),
    ...(rawType ? { type: rawType } : {}),
  };
}
