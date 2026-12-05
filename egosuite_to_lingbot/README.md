# egosuite_to_lingbot

面向 **光轮 EgoSuite-LightWheel**（已由 `egopro2lerobot` 转为单集 LeRobot v3.0）的 **LingBot-VLA 2.0 预训练下游重打包与 Eq. 1 相机坐标系适配工具**。

> 注意：本工具位于 `egopro2lerobot` 下游，不修改 `egopro2lerobot` 源码。

## 核心能力

1. **3 视角 1/4 分辨率零 B 帧合并分片（`repack_egosuite_lingbot.py`）**：
   - 仅保留 3 路相机：`head_left`（`480×364`）、`left_wrist`（`480×384`）、`right_wrist`（`480×384`），按整数帧率分桶（`30hz` / `25hz` / `36hz`），精确验证每片 `nb_frames == sum(ep_lens)` 与零 PTS 漂移；
   - **NVDEC + CPU 软解混合调度共用 NVENC**（`--workers` + `--cpu-workers` + `--cpu-threads`）：在两张 RTX 3090 + i9-14900KF 上突破单卡 NVDEC 硬解封顶（330 → 580+ dataset-fps）；
   - **本地 NVMe `concat + -movflags +faststart` + 顺序写回 NAS**：减少 2/3 回写 NFS/Wi-Fi 流量，内置绿联 NAS NFSv3 冷缓存目录刷新与断点续跑恢复；
   - **21D 规范四元数状态 + 纯英逐帧指令**：世界系 `[head_cam(7), left_wrist(7), right_wrist(7)]`，完成 `wxyz → xyzw` 与 `qw >= 0` 规范化，按 `annotation.json` 时间区间生成纯英文逐帧 `task_index`。
2. **Eq. 1 相机坐标系流式归一化统计（`compute_ego_norm_stats.py`）**：
   - 按锚定相机系变换 $p^{C_t}_{t+\tau} = R_{C_t}^\top (p^W_{t+\tau} - t_{C_t})$ 流式计算 `norm_stats`，与 `FeatureTransform` 逐比特对齐。
3. **配套补丁与配置**：
   - `patches/lingbotvla_ego_camera_frame.patch`：LingBot-VLA 2.0 Eq. 1 相机系 `FeatureTransform` 统一补丁；
   - `configs/egosuite_human_30hz.yaml`：EgoSuite 预训练 robot_config。

## 常用命令

```bash
T=/mnt/datasets/工具/egosuite_to_lingbot/bin/egosuite_to_lingbot

# 双卡 RTX 3090 + 4 路 CPU 软解混合重打包（支持 shard 级断点续跑）
$T repack \
  --src-root /mnt/nas_platform/EgoSuite-LightWheel \
  --out-root /mnt/nas_platform/EgoSuite-LightWheel-LingBot-3cam \
  --work-dir /var/tmp/egosuite_repack_work \
  --buckets 30hz,25hz,36hz --gpus 0,1 --workers 4 --cpu-workers 4 --cpu-threads 4

# 重打包完成后计算 Eq. 1 相机系 norm_stats
$T norm-stats \
  --dataset-path /mnt/nas_platform/EgoSuite-LightWheel-LingBot-3cam/egosuite_30hz \
  --robot-config /mnt/datasets/工具/egosuite_to_lingbot/configs/egosuite_human_30hz.yaml \
  --norm-path /mnt/pretrain_datasets/norm_stats/egosuite_human_30hz.json \
  --ratio 0.1
```
