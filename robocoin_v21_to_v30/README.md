# robocoin_v21_to_v30

面向 **RoboCOIN**（`Cobot_Magic_desktop_organization`、`RMC-AIDA-L_desktop_organization`、`Galbot G1` 等 LeRobot v2.1 数据集）的标准 LeRobot v3.0 转换、NFSv3 容错与细粒度子任务清洗工具，同时兼容：

- **LingBot-VLA 2.0 训练管线**（`lingbotvla` 环境：`lerobot 0.4.2` + `torchcodec 0.6.0` `seek_mode="approximate"` + `use_future_image=True` + `tolerance_s=1e-4`）
- **LeRobot 0.6.2**（`lerobot` 环境：`lerobot 0.6.2` + `torchcodec 0.10.0` + 严格 `DatasetInfo` schema）

## 核心修复与设计

1. **Parquet schema 与 `meta/info.json` 严格对齐**：保留 `meta/info.json` 声明的全部特征及其精确 `dtype`（`float32` 向量与 `int32` 语义标注列），剥离未声明的冗余 Parquet 列（如 `gripper_activity_action`、`subtask_indices`、`state_eef_pos_and_rot_euler`、`action_eef_pos_and_rot_euler`）。
2. **修复 v2.1 元数据偏差**：
   - 修正 `splits` 少 1 问题（`0:1287 → 0:1288`、`0:1659 → 0:1660`）；
   - 规范标量列 `shape: [1]`、`timestamp: float32`、连续全局 `index`；
   - 按 Parquet 实际 `task_index` 与 `meta/tasks.jsonl` 严格对齐 `meta/tasks.parquet` 与 `meta/episodes`（修复 `Cobot_Magic` 中 `episodes.jsonl` 与 `tasks.jsonl` 在 task 0/4 的文案差异）。
3. **无损 AV1 流式分片拼接（默认 `--video-mode copy`）**：
   - 实测 RoboCOIN 源视频为 `av1 / yuv420p / 30fps / GOP=2 / has_b_frames=0`，无损 `-c:v copy` 按 500 MB 分片即可直接通过 `torchcodec 0.6.0` 与 `torchcodec 0.10.0`，不膨胀体积、零画质损失；
   - 每个分片生成后自动做 `ffprobe` 帧数/零 B 帧校验 + `torchcodec 0.6.0` 跨集边界 `approximate seek`（`tolerance_s=1e-4`）校验；如遇含 B 帧数据集可切换 `--video-mode h264-nvenc`。
4. **事务级 staging + 双环境验收后原子发布 + NFSv3 冷缓存容错**：全部先写入同级隐藏目录 `.<目标名>.incoming`，内置绿联 NAS NFSv3 `_warm_nfs_dir` 目录刷新与 `ffprobe`/`ffmpeg` 重试，通过 `lerobot 0.6.2` + `lingbot-vla-v2`（含 `FeatureTransform` 55D 槽位）验收后再原子重命名发布，支持 `--resume` 断点续跑、`--in-place` 事务原地切换、`--override-task` 与 `--video-size-multiplier`。
5. **Plan A 细粒度子任务原位升级（`fix-subtasks` / `fix_robocoin_subtasks.py`）**：读取 `annotations/subtask_annotations.jsonl` 按帧重写 `task_index`（过滤 `null`/`End`/`Discard.`/`Static`/`abnormal` 回退到修复拼写的全局任务），同步原子更新 `meta/tasks.parquet`、`meta/episodes`、`meta/stats.json` 与 `meta/info.json`，零视频/状态改动。

## 包含的 LingBot-VLA 2.0 配置文件

- `lingbot_robocoin_cobot_magic_desktop_org.yaml`
- `lingbot_robocoin_rmc_aida_l_desktop_org.yaml`
- `lingbot_robocoin_galbot_g1.yaml`

## 两个目标数据集的 LingBot-VLA 2.0 映射要点

- **共同点**：全量 2,948 集 Parquet 实测 `max|action[t] - observation.state[t]| == 0.0`（同帧拷贝），因此两份 `robot_config` 均开启 `convert_from_state: true`（由框架自动取 `state[t+1..t+50]` 为 50 步动作目标）；`arm.position` 设 `subtract_state: true` + `relative_type: linear`，`effector.position` 设 `subtract_state: false`。
- **`robocoin_cobot_magic_desktop_org`**（26D，原始**先左后右**）：`arm.position` 12D（`[0:6] + [13:19]`），`effector.position` 2D（`[6:7] + [19:20]`，量程 `[-0.025, 0.69]`）。注：原数据中发现 46 帧孤立 AgileX CAN 通信尖峰（28 个关节读数 `+33071.62` / `-292.67 rad` + 18 个 EEF 位置尖峰 `+1895.83` / `-16.78 m`，占总帧数 `0.002%`），已对 v3.0 Parquet 按集内相邻正常帧线性插值修复并同步重算 `meta/episodes`、`meta/stats.json` 与 `norm_stats`，防止归一化标准差畸变与训练梯度爆炸。
- **`robocoin_rmc_aida_l_desktop_org`**（28D，原始**先右后左**）：重排为**先左后右**，`arm.position` 14D（`[14:21] + [0:7]`），`effector.position` 2D（`[21:22] + [7:8]`，量程 `[-2, 877]`）；全量 2,647,489 帧实测零尖峰异常。

## 常用命令

```bash
T=/mnt/datasets/工具/robocoin_v21_to_v30/bin/robocoin_v21_to_v30

# 只读巡检
$T inspect /mnt/nas_platform/hotel_table_cleanup_extra/RoboCOIN/Cobot_Magic_desktop_organization

# 全量转换到同级 *_v30 目录（保留原 v2.1），或传 --in-place 事务原地切换
$T convert \
  /mnt/nas_platform/hotel_table_cleanup_extra/RoboCOIN/Cobot_Magic_desktop_organization \
  /mnt/nas_platform/hotel_table_cleanup_extra/RoboCOIN/Cobot_Magic_desktop_organization_v30 \
  --repo-id RoboCOIN/Cobot_Magic_desktop_organization \
  --robot-config /mnt/datasets/工具/robocoin_v21_to_v30/lingbot_robocoin_cobot_magic_desktop_org.yaml \
  --workers 2

# 细粒度子任务原位升级（零视频/状态改动）
$T fix-subtasks /mnt/nas_platform/Cobot_Magic_desktop_organization /mnt/nas_platform/RMC-AIDA-L_desktop_organization
```

## 接入 LingBot-VLA 2.0 训练管线

已按与 `wanda_drop_trash` 完全一致的结构在 `/home/shawn/桌面/lingbot-vla-v2` 完成 4 件套配置：
- `configs/robot_configs/robocoin_{cobot_magic,rmc_aida_l}_desktop_org.yaml`
- `assets/training_data/robocoin_{cobot_magic,rmc_aida_l}_desktop_org.txt`
- `configs/vla/real_robot/robocoin_{cobot_magic,rmc_aida_l}_desktop_org.yaml`
- `assets/norm_stats/robocoin_{cobot_magic,rmc_aida_l}_desktop_org.json`

## 测试

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /home/shawn/miniconda3/envs/lerobot_conv/bin/python -m pytest -v /mnt/datasets/工具/robocoin_v21_to_v30/tests
```
