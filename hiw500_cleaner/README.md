# hiw500_cleaner

面向 **BitRobot `HIW-500-LeRobot`**（Unitree G1 双臂 + 腰部 + 23D WBC，LeRobot v3.0）的原位、原子、幂等清洗与视频裁切工具，使其满足 **LingBot-VLA 2.0** 预训练要求（无标签泄漏、单目 640×480 零 B 帧 H.264）。

## 核心处理阶段

1. **Phase 1（`--phase parquet`）**：
   - 扫描全部 165 个 Parquet 分片，将 11 个粗粒度全局任务与 `language_persistent` 中的 161 条时间戳子任务融合为确定性词表（234 条 `"<global_task>: <subtask>"`）；
   - 按时间戳为每帧对齐 `task_index`（94.3% 帧获得细粒度子任务标签），剔除 BitRobot 自定义列 `language_persistent` / `language_events`；
   - 原子重写 Parquet 分片并同步更新 `meta/tasks.parquet` 与 `meta/info.json`。
2. **Phase 2（`--phase videos`）**：
   - 将全部 6,666 个 `videos/observation.images.head` 头部双目 SBS 视频（`1280×480 AV1`）原位左目裁切并重编码为 `640×480 H.264 NVENC`（`-bf 0 -cq 26 -g 30 +faststart`），保持精确帧数与零 PTS 漂移，约节省 952 GB 存储；
   - 先写本地临时目录校验后再原子替换回 NAS，全程支持中断续跑。

## 配套配置（`configs/`）

- `configs/hiw500_unitree_g1.yaml`：防泄漏 29D 状态反馈（`arm 14D + waist 3D + end 12D`）+ 23D WBC 动作映射。

## 常用命令

```bash
T=/mnt/datasets/工具/hiw500_cleaner/bin/hiw500_cleaner

# 仅执行 Phase 1 Parquet 清洗
$T --root /mnt/nas_platform/HIW-500-LeRobot --phase parquet --parquet-workers 6

# 仅执行 Phase 2 双卡头部双目左目裁切
$T --root /mnt/nas_platform/HIW-500-LeRobot --phase videos --gpus 0,1 --video-workers 6 --tmp-dir /var/tmp/hiw500_work

# 全流程
$T --root /mnt/nas_platform/HIW-500-LeRobot --phase all --gpus 0,1 --video-workers 6
```
