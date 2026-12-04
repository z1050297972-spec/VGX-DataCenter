// 调度 HTTP 契约：复用账号感知客户端和生成类型，不从浏览器探测硬件或拼服务器地址。
import { requestData } from "./_request";
import { JOB_REQUEST_TIMEOUT_MS } from "./jobs";
import type { AccountCall } from "./accounts";
import type { components } from "./schema";

/** 只读资源与每日计划快照，全部编号保持十进制文本。 */
export type Scheduling = components["schemas"]["SchedulingResponse"];

export function getScheduling(_input: AccountCall): Promise<Scheduling> {
  return requestData(_input.signal, JOB_REQUEST_TIMEOUT_MS, (signal) =>
    _input.client.GET("/api/worker/scheduling", { signal }),
  );
}
