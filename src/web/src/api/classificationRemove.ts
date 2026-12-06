// M1.5-16 分类删除预览的 HTTP 边界；计划由 worker 生成，确认复用通用导航写入接口。
import type { AccountCall } from "./accounts";
import { requestData } from "./_request";
import { JOB_REQUEST_TIMEOUT_MS, type Job } from "./jobs";
import type { DatasetFilters } from "./datasets";
import type { components } from "./schema";

/** 删除或重命名分类请求直接引用生成契约，字段种类和取值约束由服务端定义。 */
export type ClassificationRemoveParameters =
  components["schemas"]["ClassificationRemoveParameters"];
export type ClassificationRenameParameters =
  components["schemas"]["ClassificationRenameParameters"];
export type CustomClassificationTermInput =
  components["schemas"]["CustomClassificationTermRequest"];

export function previewClassificationRemoval(
  input: AccountCall<ClassificationRemoveParameters>,
): Promise<Job> {
  return requestData(input.signal, JOB_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/navigation/classification/remove/preview", {
      body: input.payload,
      signal,
    }),
  );
}

export function previewClassificationRename(
  input: AccountCall<ClassificationRenameParameters>,
): Promise<Job> {
  return requestData(input.signal, JOB_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/navigation/classification/rename/preview", {
      body: input.payload,
      signal,
    }),
  );
}

export function upsertClassificationTerm(
  input: AccountCall<CustomClassificationTermInput>,
): Promise<DatasetFilters> {
  return requestData(input.signal, JOB_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.POST("/api/datasets/classification-vocabulary", {
      body: input.payload,
      signal,
    }),
  );
}

export function deleteClassificationTerm(
  input: AccountCall<{ kind: "scene" | "tasks"; code: string }>,
): Promise<DatasetFilters> {
  return requestData(input.signal, JOB_REQUEST_TIMEOUT_MS, (signal) =>
    input.client.DELETE("/api/datasets/classification-vocabulary", {
      params: { query: input.payload },
      signal,
    }),
  );
}
