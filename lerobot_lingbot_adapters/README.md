# lerobot_lingbot_adapters

面向 Hugging Face 开源多本体操作数据集（**InternW0-Delta 第一梯队**及通用 LeRobot v3.0）的**零冗余原位清洗与 LingBot-VLA 2.0 适配工具集**。所有子工具均内置绿联 NAS NFSv3 容错、原子写盘替换与 `torchcodec 0.6.0`（`tolerance_s=1e-4`, `use_future_image=True`）校验，全程零重复副本拷贝。

## 包含的 4 个子工具

| 子命令 | 脚本 | 适用数据集 / 用途 |
| --- | --- | --- |
| `habit` | `adapt_habit_v20_to_v30_inplace.py` | **`configinc/HABIT`**（LeRobot v2.0 → v3.0）：纯 CPU `libx264` 零 B 帧重编码（10 Hz）、过滤非数值列、逐分片验收后即时删除旧 v2.0 源片（额外空间 < 2 GiB） |
| `molmoact2` | `adapt_molmoact2_inplace.py` | **`allenai/MolmoAct2-BimanualYAM-Dataset`**：零视频拷贝原位重排，融合 `meta/tasks_annotated.parquet` 精细语言标注、重排连续 `episode_index`/`index`/`task_index` 并聚合精确 `stats.json` |
| `rw-rl` | `adapt_rw_rl_inplace.py` | **`MINT-SJTU/RW-RL-Dataset`**（R1-Lite / Bi-SO101）：修复上游 `meta/tasks.parquet` 缺少字符串索引 Bug、清理未下载第 4 相机元数据并执行全量完整性 + `torchcodec` 边界校验 |
| `fix-scalar` | `fix_lerobot_scalar_shape1_inplace.py` | **通用 LeRobot v3.0 修复**：针对 `lerobot==0.4.2` 将 `shape: [1]` 映射为标量导致的 `TypeError`，原位并行将 1 元素 `list` 列拍平为标量 `float32`/`int64` |

## 配套配置（`configs/`）

- `habit_fr3_dual_10hz.yaml`
- `molmoact2_yam_30hz.yaml`
- `rw_rl_biso101_30hz.yaml`
- `rw_rl_r1lite_15hz.yaml`
- `rw_rl_r1lite_30hz.yaml`

## 常用命令

```bash
T=/mnt/datasets/工具/lerobot_lingbot_adapters/bin/lerobot_lingbot_adapters

# 1. HABIT v2.0 -> v3.0 原位流式转换（不占 GPU）
$T habit /mnt/nas_platform/internw0_delta_datasets/habit_hotel_pnp --workers 8 --ffmpeg-threads 2

# 2. MolmoAct2-BimanualYAM 零视频拷贝原位适配
$T molmoact2 /mnt/nas_platform/internw0_delta_datasets/molmoact2_hotel_pnp

# 3. RW-RL 元数据原位修复与校验（支持一次传多个任务目录）
$T rw-rl /mnt/nas_platform/internw0_delta_datasets/rw_rl/so101_*

# 4. 通用 shape:[1] 标量列原位拍平
$T fix-scalar /path/to/lerobot_v3_dataset --workers 8
```
