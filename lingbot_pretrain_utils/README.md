# lingbot_pretrain_utils

**LingBot-VLA 2.0 预训练数据仓（`/mnt/pretrain_datasets`）L4 运行时验收、高速归一化统计与集群迁移工具箱**。

## 与 RDP 平台内置「模型架构准入检测」的分工与复用关系

- **RDP 平台内置 `dataset_arch_check`（L1–L3 静态准入，无 ML 依赖）**：严格禁止导入 `torch` / `lerobot` / `torchcodec`，仅用 `pyarrow` + `ffprobe` 完成版本、路径、零 B 帧、NaN/Inf、同帧拷贝、相机数与人工复核摘要，适合入库前快速普筛。
- **本工具箱（L4 运行时训练管线验证，隔离 `lingbotvla` 环境）**：在通过平台 L1–L3 准入之后，直接实例化 `lingbot-vla-v2` 的 `VLADataset` + `torchcodec 0.6.0`（`use_future_image=True`, `tolerance_s=1e-4`）+ `FeatureTransform` + `Normalizer` + `unapply` 执行真实训练链路验收，并完成高速 `norm_stats` 实算与集群迁移。
- **复用方式**：
  1. `verify-group`、`norm-stats` 已内置 [rdp_manifest.py](rdp_manifest.py)，**可直接消费 8601 `/models` 导出的 `PassedManifestExport` JSON（v1.0+）**（自动解析 `datasets[].passed_subsets[].subset_path`，支持 `--dataset-id`、`--robot-type`、`--robot-model`、`--pass-only`、`--only-ready`、`--exclude-stale`、`--fail-on-stale` 过滤，以及 `export-txt` 中的 `--state-dim`/`--action-dim` 维度过滤），同时完全兼容传统 `<robot_name> <path>` `.txt` 清单；
  2. 提供 `export-txt` 子命令，一键将 8601 导出 JSON 转为标准 LingBot `.txt` 训练清单；
  3. 后续也可作为 `model_registry` 的可选 L4 外部子进程钩子直接复用，不破坏平台零 ML 依赖边界。

## 包含的 6 个子工具

| 子命令 | 脚本 | 核心能力 |
| --- | --- | --- |
| `norm-stats` | `compute_norm_stats.py` | 向量化 PyArrow + `RunningStats` 流式归一化统计（支持 `.txt` 与 8601 导出 `.json`），提速 100–500×，支持 NFSv3 容错与低内存分片流式计算 |
| `verify-group` | `verify_lingbot_group.py` | 单 `robot_config` 组 L4 端到端验证（支持 `.txt` 与 8601 导出 `.json`）：检查所有子集首/中/尾帧、`task` 文本、`torchcodec` `use_future_image=True` 解码、`FeatureTransform` 与 `unapply` 闭环 |
| `export-txt` | `rdp_manifest.py` | 将 8601 `/models` 导出的 `PassedManifestExport` JSON 转为 LingBot `<robot_name> <path>` `.txt` 清单 |
| `smoke-test` | `smoke_test.py` | 全仓所有 `robot_configs` 端到端冒烟验证（支持 `--require-real-json` 严禁 dummy 回退） |
| `rewrite-root` | `rewrite_root.py` | 数据仓迁移至集群后一键重写 `robot_configs/`、`manifests/`、`train_configs/` 中的绝对路径前缀（支持 `--base-dir`） |
| `upload` | `upload_to_cluster.py` | 支持 `--part local`（本机盘 + 配置）与 `--part nas`（NAS 直传，避免经 Wi-Fi 绕行）双机并行断点续传 SSH/rsync 上云，内置 NFSv3 冷缓存预热 |

## 常用命令

```bash
T=/mnt/datasets/工具/lingbot_pretrain_utils/bin/lingbot_pretrain_utils

# 1. 高速计算某本体组的 100% 真实 norm_stats
$T norm-stats \
  --robot-name aloha_25hz \
  --manifest /mnt/pretrain_datasets/manifests/pretrain_all.txt \
  --robot-config-root /mnt/pretrain_datasets/robot_configs \
  --norm-path /mnt/pretrain_datasets/norm_stats/aloha_25hz.json \
  --ratio 1.0

# 2. 单本体组 L4 端到端验收（支持直接传 8601 /models 导出的 JSON 或 .txt）
$T verify-group \
  --robot-name molmoact2_yam_30hz \
  --manifest /path/to/rdp_passed_manifest.json --pass-only --only-ready --exclude-stale

# 2b. 将 8601 导出 JSON 转为传统 LingBot .txt 清单
$T export-txt \
  --input /path/to/rdp_passed_manifest.json \
  --robot-name molmoact2_yam_30hz \
  --output /mnt/pretrain_datasets/manifests/by_source/molmoact2.txt --pass-only --only-ready --exclude-stale

# 3. 全仓所有配置端到端冒烟测试
$T smoke-test --pretrain-root /mnt/pretrain_datasets --require-real-json

# 4. 集群路径重写
$T rewrite-root --base-dir /cluster/pretrain_datasets /cluster/pretrain_datasets

# 5. 双路并行断点续传集群（CLI 联网运行）
$T upload --dest user@cluster:/cluster/pretrain_datasets --part local --workers 4
```
