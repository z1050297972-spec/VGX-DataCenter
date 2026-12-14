# aloha_50hz_to_25hz

面向 **ALOHA / Mobile ALOHA** 8 个 50 Hz LeRobot v3.0 子集的 **25 Hz 精确降采样与格式修复工具**，适配 **LingBot-VLA 2.0** 预训练频率要求。

## 核心修复与特性

1. **精确 2× 偶数帧降采样（50 Hz → 25 Hz）**：保留全部 `frame_index % 2 == 0` 帧，重写连续 `frame_index`、`timestamp = frame_index / 25.0`（`float32`）、全局 `index` 与 `next.done`。
2. **NVENC 零 B 帧重编码**：使用 `h264_nvenc`（`-bf 0 -g 2 -cq 24 -pix_fmt yuv420p -video_track_timescale 12800 +faststart`），每段严格 `ffprobe` 帧数与编码验证。
3. **自动修复上游视频文件边界错位 Bug**：针对 `aloha_mobile_chair`、`aloha_mobile_wash_pan`、`aloha_mobile_wipe_wine` 中元数据分片越界问题，按已校验 `nb_frames` 顺序重建精确时间戳与文件索引。
4. **`aloha_mobile_rigid_multi_pick` 专项清洗**：将 51 个 Parquet 中的 4.01 GiB 内嵌 PNG 图像流式提取编码为标准 MP4（`cam_high` / `cam_left_wrist` / `cam_right_wrist`），剔除内嵌图像列合并单分片 Parquet，并修正任务指令为 `"Pick up rigid objects with the right arm."`。

## 配套配置（`configs/`）

- `configs/aloha_25hz.yaml`（适用于 7 个常规子集）
- `configs/aloha_rigid_multi_pick_25hz.yaml`（适用于 `aloha_mobile_rigid_multi_pick`）

## 常用命令

```bash
T=/mnt/datasets/工具/aloha_50hz_to_25hz/bin/aloha_50hz_to_25hz

# 转换全部 8 个 ALOHA 子集
$T --src-root /mnt/dataset1/aloha --dst-root /mnt/dataset1/aloha_25hz --gpu 0 --workers 3

# 仅转换单个子集
$T --src-root /mnt/dataset1/aloha --dst-root /mnt/dataset1/aloha_25hz --subsets aloha_mobile_cabinet --overwrite
```
