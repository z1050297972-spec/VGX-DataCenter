// 通过子集清单导出辅助：JSON 下载、5 列 release-input.tsv 按需生成（不猜测 robot_config）与 200 条分批重检切片。
import type { DatasetArchCheck, PassedManifestExport } from "../api/models";

/** 后端 POST /checks 单次提交数据集编号上限；前端按此上限顺序分批提交，避免 422 拒收。 */
export const ARCH_CHECK_BATCH_LIMIT = 200;

const SAFE_GROUP_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/u;
const RELEASE_INPUT_HEADER = "source_group\trobot_config\tstorage_root\tsource_rel\ttarget_rel";

function triggerTextDownload(filename: string, content: string, mimeType: string): void {
  const blob = new Blob([content], { type: mimeType });
  if (typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return;
  const href = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = href;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  if (typeof URL.revokeObjectURL === "function") {
    URL.revokeObjectURL(href);
  }
}

/** 只导出已按当前账号权限裁剪的自动报告，保留所有可见子集及失败、抽样和离线信息。 */
export function downloadValidationReport(check: DatasetArchCheck): void {
  if (!check.auto_report) return;
  const report = {
    ...check.auto_report,
    dataset_id: check.dataset_id,
    dataset_name: check.dataset_name,
    arch_slug: check.arch_slug,
    job_id: check.last_job_id,
    verdict: check.auto_verdict,
  };
  const id = check.dataset_id.replace(/[^A-Za-z0-9._-]/gu, "_");
  triggerTextDownload(
    `${id}-validation-${String(check.last_job_id ?? check.check_id)}.json`,
    JSON.stringify(report, null, 2),
    "application/json;charset=utf-8",
  );
}

/** 将后端返回的 PassedManifestExport 下载为格式化 JSON 文件。 */
export function downloadManifestJson(manifest: PassedManifestExport): void {
  const safeTimestamp = manifest.exported_at.replace(/[:.]/gu, "-");
  const filename = `${manifest.arch_slug}-v${String(manifest.spec_version)}-manifest-${safeTimestamp}.json`;
  triggerTextDownload(
    filename,
    JSON.stringify(manifest, null, 2),
    "application/json;charset=utf-8",
  );
}

/** 从数据集名称推导符合 build-release 规范的 source_group，非 ASCII 时安全回退 dataset_id。 */
export function deriveSafeSourceGroup(
  datasetName: string | null | undefined,
  datasetId: string,
): string {
  const trimmed = (datasetName ?? "").trim();
  if (SAFE_GROUP_RE.test(trimmed)) return trimmed;
  const ascii = trimmed
    .replace(/[^A-Za-z0-9._-]+/gu, "_")
    .replace(/^[^A-Za-z0-9]+/u, "")
    .slice(0, 128);
  if (ascii && SAFE_GROUP_RE.test(ascii)) return ascii;
  return datasetId;
}

function sanitizeTsvCell(raw: string | null | undefined): string {
  return (raw ?? "").replace(/[\t\r\n]+/gu, " ").trim();
}

export interface ReleaseInputTsvResult {
  readonly content: string;
  readonly rowCount: number;
  readonly missingRelPathCount: number;
}

/**
 * 基于已导出清单按需拼装 5 列 `release-input.tsv`：
 * - `source_group` / `storage_root` / `source_rel` / `target_rel` 来自既有映射；
 * - `robot_config` 刻意留空，绝不猜测训练侧 YAML 文件名，由操作者按实际配置补填。
 */
export function buildReleaseInputTsv(manifest: PassedManifestExport): ReleaseInputTsvResult {
  const rows: {
    sourceGroup: string;
    storageRoot: string;
    sourceRel: string;
    targetRel: string;
  }[] = [];
  let missingRelPathCount = 0;

  for (const ds of manifest.datasets) {
    const sourceGroup = deriveSafeSourceGroup(ds.dataset_name, ds.dataset_id);
    for (const sub of ds.passed_subsets) {
      const storageRoot = sanitizeTsvCell(sub.storage_root_name);
      const sourceRel = sanitizeTsvCell(sub.subset_rel_path);
      if (!sourceRel) missingRelPathCount += 1;
      rows.push({
        sourceGroup: sanitizeTsvCell(sourceGroup),
        storageRoot,
        sourceRel,
        targetRel: sourceRel,
      });
    }
  }

  rows.sort((a, b) => {
    if (a.targetRel !== b.targetRel) return a.targetRel < b.targetRel ? -1 : 1;
    if (a.storageRoot !== b.storageRoot) return a.storageRoot < b.storageRoot ? -1 : 1;
    return a.sourceRel < b.sourceRel ? -1 : a.sourceRel > b.sourceRel ? 1 : 0;
  });

  const lines = [
    RELEASE_INPUT_HEADER,
    ...rows.map(
      (row) => `${row.sourceGroup}\t\t${row.storageRoot}\t${row.sourceRel}\t${row.targetRel}`,
    ),
  ];
  return {
    content: `${lines.join("\n")}\n`,
    rowCount: rows.length,
    missingRelPathCount,
  };
}

/** 将 PassedManifestExport 转为 5 列 release-input.tsv 并触发浏览器下载。 */
export function downloadReleaseInputTsv(manifest: PassedManifestExport): ReleaseInputTsvResult {
  const built = buildReleaseInputTsv(manifest);
  const safeTimestamp = manifest.exported_at.replace(/[:.]/gu, "-");
  const filename = `${manifest.arch_slug}-v${String(manifest.spec_version)}-release-input-${safeTimestamp}.tsv`;
  triggerTextDownload(filename, built.content, "text/tab-separated-values;charset=utf-8");
  return built;
}

/** 按指定上限切分去重后的数据集编号数组（默认 200 条/批）。 */
export function chunkDatasetIds(
  datasetIds: readonly string[],
  chunkSize: number = ARCH_CHECK_BATCH_LIMIT,
): string[][] {
  const unique = [...new Set(datasetIds.filter((id) => id.trim().length > 0))];
  const size = Math.max(1, chunkSize);
  const chunks: string[][] = [];
  for (let idx = 0; idx < unique.length; idx += size) {
    chunks.push(unique.slice(idx, idx + size));
  }
  return chunks;
}
