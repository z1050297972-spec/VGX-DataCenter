// `/models` 路由 URL 查询参数校验，独立小文件以保证 ModelsPage 保持按需分包懒加载。

/** `/models` 路由允许的三页签标识。 */
export type ModelsTabKey = "architectures" | "admission" | "weights";

/** `/models` 路由的类型化 URL 查询参数（字段均为可选，便于无参导航直接进入默认页签）。 */
export interface ModelsSearch {
  readonly tab?: ModelsTabKey;
  readonly archId?: number;
  readonly datasetId?: string;
  readonly jobId?: string;
}

/** 校验 `/models` 路由查询参数；非法值静默忽略并回退到默认页签。 */
export function validateModelsSearch(input: Record<string, unknown>): ModelsSearch {
  const result: { tab?: ModelsTabKey; archId?: number } = {};
  if (input.tab === "architectures" || input.tab === "admission" || input.tab === "weights") {
    result.tab = input.tab;
  }
  if (result.tab === "admission") {
    const datasetId = typeof input.datasetId === "string" ? input.datasetId : undefined;
    const jobId =
      datasetId && /^[1-9]\d*$/u.test(String(input.jobId)) ? String(input.jobId) : undefined;
    return { tab: result.tab, datasetId, jobId };
  }
  const rawArch = input.archId;
  if (typeof rawArch === "number" && Number.isSafeInteger(rawArch) && rawArch > 0) {
    result.archId = rawArch;
  } else if (typeof rawArch === "string" && /^[1-9]\d*$/u.test(rawArch)) {
    result.archId = Number(rawArch);
  }
  return result;
}
