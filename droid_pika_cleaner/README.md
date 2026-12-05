# droid_pika_cleaner

纯 CPU、低内存（峰值 < 500 MB）的 **DROID 100** 与 **Pika Grab Tube v3.0** 清洗转换及 LingBot-VLA 2.0 端到端验证工具。

## 两个转换任务

1. **Task A — DROID 100（`--task droid`）**：
   - 过滤掉 54 条空指令轨迹（`task_index=5`），保留 46 条有效轨迹 / 15,898 帧；
   - 重排连续 `episode_index` / `index` / `task_index`；
   - 将 3 路 AV1 视频精确裁剪并重编码为 15 fps 零 B 帧 H.264 CFR（`-bf 0 -g 2 -crf 20 -video_track_timescale 15360 +faststart`，零 PTS 漂移），输出标准 LeRobot v3.0（443 MB → 243 MB）。
2. **Task B — Pika Grab Tube v3.0（`--task pika`）**：
   - 剔除 4.4 GB 内嵌 16-bit TIFF 深度图列；
   - 将双臂末端列主序 6D 旋转转为规范单位四元数 `xyzw`（`qw >= 0`），生成 16D `float32` `observation.state` / `action`（`end 14D + effector 2D`）；
   - 同盘零拷贝硬链 4 路 RGB H.264 MP4（4.6 GB → 266 MB，增量仅 2.5 MB）。
3. **端到端验证（`--task verify`）**：通过 `lingbot-vla-v2` `VLADataset` + `FeatureTransform` + `Normalizer` + `pad_and_concat` + `unapply` 抽检首/中/尾集。

## 配套配置（`configs/`）

- `configs/droid_franka_15hz.yaml`
- `configs/pika_bimanual_30hz.yaml`

## 常用命令

```bash
T=/mnt/datasets/工具/droid_pika_cleaner/bin/droid_pika_cleaner

# 清洗 DROID 100
$T --task droid --droid-src /mnt/dataset1/droid_100 --droid-dst /mnt/dataset1/droid_100_clean

# 清洗 Pika Grab Tube
$T --task pika --pika-src /mnt/dataset1/pika_grab_tube_v30 --pika-dst /mnt/dataset1/pika_grab_tube_v30_lingbot

# 端到端 LingBot-VLA 2.0 验证
$T --task verify
```
