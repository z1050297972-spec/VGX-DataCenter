# lingbot_pretrain_utils

**LingBot-VLA 2.0 预训练数据仓（`/mnt/pretrain_datasets`）统一封版、FP64 归一化统计、L4 真训练管线验收、单源发布构建与集群迁移工具箱**。

## 与 RDP 平台内置「模型架构准入检测」的分工与复用关系

- **RDP 平台内置 `dataset_arch_check`（L1–L3 静态准入，无 ML 依赖）**：严格禁止导入 `torch` / `lerobot` / `torchcodec`，仅用 `pyarrow` + `PyAV`/`ffprobe` 完成版本、路径、零 B 帧、NaN/Inf、同帧拷贝、相机数与人工复核摘要，适合入库前快速普筛。
- **本工具箱（L4 运行时训练管线验证 + 发布构建，隔离 `lingbotvla` 环境）**：在通过平台 L1–L3 准入之后，执行统一 `.dataset_seal.json` 封版（契约 C4）、FP64 Chan/Welford 精确 `norm_stats`（带 `provenance`）、真实 `VLADataset.__getitem__` + `FeatureTransform.apply`/`unapply` + `VLADataCollatorWithPacking` 验收、单源确定性发布构建与全检路径重写。
- **复用方式**：
  1. `verify-group`、`norm-stats` 已内置 [rdp_manifest.py](rdp_manifest.py)，**可直接消费 8601 `/models` 导出的 `PassedManifestExport` JSON（v1.0+）**（支持 `--dataset-id`、`--robot-type`、`--robot-model`、`--pass-only`、`--only-ready`、`--exclude-stale`、`--fail-on-stale` 过滤，以及 `export-txt` 中的 `--state-dim`/`--action-dim` 维度过滤），同时完全兼容传统 `<robot_name> <path>` `.txt` 清单；
  2. `seal` 直接调用 [dataset_seal.py](dataset_seal.py)，保证封版指纹 `F` 路径/mtime 无关且有界头读取；
  3. `build-release` 从唯一 5 列意图清单 `release-input.tsv` 原子生成 4 类确定性发布产物，由 `rewrite-root --check-only` 做零写入全量漂移校验。

## 包含的 11 个子工具

| 子命令 | 脚本 | 核心能力 |
| --- | --- | --- |
| `seal` | `dataset_seal.py` | 计算、核验或有界头读取子集 `.dataset_seal.json`（契约 C4：支持 `seal`/`verify`/`read-header`、`--dry-run`、`--check`、`--legacy-size-only-videos`） |
| `norm-stats` | `compute_norm_stats.py` | 统一 CPU/CUDA FP64 Chan/Welford 总体归一化统计（默认 `--ratio 1.0`，支持四元数相对变换、数学硬断言、流式极值坐标与极端 z-score 精确报告、完整 `provenance` 及内容寻址 `--skip-existing`） |
| `verify-group` | `verify_lingbot_group.py` | 单 `robot_config` 组 L4 真训练链路验收（直调 `smoke_test.py` 统一内核，支持 `.txt` 与 8601 `.json`）：全子集首/中/尾帧 `VLADataset.__getitem__` → `FeatureTransform.apply`/`unapply` → `VLADataCollatorWithPacking` + 全量去重任务截断报告 |
| `smoke-test` | `smoke_test.py` | 全仓 L4 真训练链路端到端冒烟验证：默认开启发布防假绿门禁（空清单/空过滤/0 样本/跳过 Collator/缺真实 tokenizer 均非零失败，`--allow-dummy-tokenizer` 仅测试并标 `release_ready=false`），支持 `--cache-dir` 默认落 `TMPDIR` 用完即清 |
| `build-release` | `build_release.py` | 单源确定性发布构建：从 5 列 `release-input.tsv` + `--root-map` 校验安全路径/无重复嵌套/seal 一致，按 `target_rel` 排序原子生成 `manifests/pretrain_all.txt`、互斥 `manifests/by_source/*.txt`、`scripts/upload_manifest.tsv` 与 `manifests/release_manifest.json`（自动清理上版旧分表） |
| `rewrite-root` | `rewrite_root.py` | 全量根路径检查（`--check-only` 零写入，逐行核对清单、分表互斥/并集、upload TSV、`release_manifest.json`、`robot_configs/*.yaml` + `norm_stats` provenance `F` 及 `pretrain.yaml` 两节点）与重写（`pretrain.yaml` 仅精确更新 `data.train_path` 与 `data.robot_config_root`，完整保留 7 项自定义权重/输出路径） |
| `publish-nas` | `publish_nas.py` | 本地冻结源核验封版 + RDP deep 全检后经同盘 `.incoming/` 原子 `rename` 落定 NAS 正式目录并幂等入队；同路径异版本默认冲突，显式 `--maintenance-replace` 需排空持锁执行可恢复两步交换 |
| `nas-upload` | `nas_cluster_uploader.py` | 纯标准库加固版 NAS→集群并行上传守护：直读 `.dataset_seal.json`（NAS 端 0 次 `os.walk`）、相机/finalize 严格互斥、安全 `rsync` 与 `--ignore-times`、无 `exit 23` 定点权限修复、集群实读后原子写 `verified` 回执，并内置 `check-release-verified` |
| `cluster-verify` | `verify.py` | 纯标准库集群端实读签收器（由训练账号执行，stdin 流式清单 → 真实 `open/fstat/read` + 强摘要 + 缺失/多余/软链/垃圾全检 JSON 报告） |
| `export-txt` | `rdp_manifest.py` | 将 8601 `/models` 导出的 `PassedManifestExport` JSON 转为 LingBot `<robot_name> <path>` `.txt` 清单 |
| `upload` | `upload_to_cluster.py` | 历史兼容双机并行断点续传 SSH/rsync 上云（`--part local|nas|all`），默认**排除 `train_configs/`**（仅显式 `--include-train-configs` 才同步），内置 NFSv3 预热 |

## 常用命令

```bash
T=/mnt/datasets/工具/lingbot_pretrain_utils/bin/lingbot_pretrain_utils

# 1. 为子集生成或只读核验 .dataset_seal.json
$T seal /mnt/dataset1/aloha_25hz/cabinet
$T seal verify /mnt/dataset1/aloha_25hz/cabinet --json

# 2. 单源确定性构建 4 类发布产物
$T build-release \
  --input /mnt/pretrain_datasets/release-input.tsv \
  --root-map dataset1=/mnt/dataset1 --root-map nas=/mnt/nas_platform \
  --target-root /mnt/pretrain_datasets \
  --robot-config-root /mnt/pretrain_datasets/robot_configs \
  --out-dir /mnt/pretrain_datasets

# 3. 高速 FP64 实算某本体组 100% 真实 norm_stats（含 provenance 与极端 z-score 定位）
$T norm-stats \
  --robot-name aloha_25hz \
  --manifest /mnt/pretrain_datasets/manifests/pretrain_all.txt \
  --robot-config-root /mnt/pretrain_datasets/robot_configs \
  --norm-path /mnt/pretrain_datasets/norm_stats/aloha_25hz.json \
  --ratio 1.0 --skip-existing --require-seal

# 4. 单本体组 L4 真训练链路验收（支持 .txt 或 8601 导出 JSON）
$T verify-group \
  --robot-name molmoact2_yam_30hz \
  --manifest /path/to/rdp_passed_manifest.json \
  --tokenizer-path /path/to/Qwen3-VL-4B-Instruct \
  --pass-only --only-ready --exclude-stale

# 5. 全仓 L4 冒烟验收（发布模式需提供 --processor-path 或 --tokenizer-path）
$T smoke-test \
  --pretrain-root /mnt/pretrain_datasets \
  --tokenizer-path /path/to/Qwen3-VL-4B-Instruct \
  --strict-fp64-bounds

# 6. 集群路径全量只读检查 / 重写（pretrain.yaml 仅改 data.train_path 与 data.robot_config_root）
$T rewrite-root --base-dir /cluster/pretrain_datasets --check-only /cluster/pretrain_datasets
$T rewrite-root --base-dir /cluster/pretrain_datasets /cluster/pretrain_datasets

# 7. 双路并行断点续传集群（默认不同步 train_configs/）
$T upload --dest user@cluster:/cluster/pretrain_datasets --part local --workers 4
```
