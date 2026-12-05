# RoboDesk RoboMIND v1.2 (LeRobot v2.1) → LingBot LeRobot v3.0 转换与清洗工具

面向 **LingBot-VLA 2.0**（`lerobot==0.4.2` + `torchcodec==0.6.0` `seek_mode="approximate"` `tolerance_s=1e-4` + `use_future_image=True`）及 **LeRobot 0.6.2** 的转换与后处理清洗工具，覆盖 `MeituanRobotics/RoboDesk` 下的全部 158 个 RoboMIND v1.2 任务（`agilex_3rgb` / `franka_fr3_dual` / `franka_3rgb` / `franka_1rgb`）。

## 核心处理规则

1. **视频去 B 帧重编码（双 RTX 3090 NVENC）**：源视频为 `has_b_frames=2` 长 GOP H.264，直接拼接会导致 `torchcodec 0.6.0` 近似定位报时间戳偏差。工具自动用 `h264_nvenc`（`-bf 0 -g 4 -cq 28 -pix_fmt yuv420p`）重编码并逐分片验证 `nb_frames`、`has_b_frames==0` 以及跨 episode 边界的 `torchcodec 0.6.0` 解码。
2. **LingBot 55D 统一槽位兼容向量（`joint_gripper`）**：单臂 Franka 原始 `gripper_position` 为 `shape: [1]`，会被 `lerobot` 转为 0-D 标量导致 LingBot `FeatureTransform` 切片报错。转换器在完整保留所有原始列的同时，自动合成连续 1D 向量 `observation.state.joint_gripper` 与 `action.joint_gripper`（`agilex_3rgb` 14D、`franka_fr3_dual` 16D、`franka_3rgb`/`franka_1rgb` 8D）。
3. **任务指令对齐与冗余字符串列剥离（`fix-tasks` / `fix_robomind_tasks_and_cols.py`）**：
   - 将每个 task 内所有 Parquet 的 `task_index` 从硬编码 `0` 重写为真实的逐集 `global_instruction` 索引；
   - 原子剥离 `global_instruction`、`global_instruction_dense`、`current_instruction`、`scene_description` 4 个冗余字符串列，同步重建 `meta/tasks.parquet`、`meta/episodes`、`meta/stats.json` 与 `meta/info.json`。
4. **NFSv3 容错与原子发布**：所有读写与目录扫描均内置瞬态 `EACCES/ESTALE/EAGAIN/EINTR` 重试，先写入暂存文件并 `fsync` 校验后执行原子重命名。

## 配套配置（`robot_configs/`）

- `robodesk_robomind_agilex_3rgb.yaml`
- `robodesk_robomind_franka_3rgb.yaml`
- `robodesk_robomind_franka_1rgb.yaml`
- `robodesk_robomind_franka_fr3_dual.yaml`

## 常用命令

```bash
T=/mnt/datasets/工具/robodesk_robomind_v21_to_v30/bin/robodesk_robomind_v21_to_v30

# 单任务转换与双环境验证
$T convert <src_v21_dir> <dst_v30_dir> --cq 28 --gop 4 --workers 3 --verify-lerobot06

# 批量流水线转换
$T batch --help

# 原位修复 task_index 并剥离 4 个冗余字符串列（零视频改动）
$T fix-tasks --root /mnt/nas_platform/robomind_v1.2 --workers 8
```
