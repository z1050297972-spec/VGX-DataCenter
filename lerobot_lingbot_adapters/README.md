# lerobot_lingbot_adapters

工具库**类 B（已有 LeRobot v2/v3 → 标准/LingBot v3.0）统一收敛入口**。面向任意开源/存量 LeRobot（`v2.0` / `v2.1` / `v3.0`）提供通用的只读预检、非破坏新目录标准化、安全原位升级与纯 CPU 元数据修复，同时向后兼容保留 `habit` / `molmoact2` / `rw-rl` / `fix-scalar` 专项子命令。

## 通用子命令（新数据集默认入口）

| 子命令 | 脚本 | 用途与特点 |
| --- | --- | --- |
| `inspect <input_path>` | `normalize_lerobot_v3.py` | **只读预检（无 GPU、不写盘）**：输出 LeRobot 版本、源指纹 `F`、相机、FPS、parquet/mp4 配对完整度、全量待保留集源时钟两档硬闸门、空白/`"valid"` 指令、`shape:[1]`/`struct` 列、B 帧与 `>900s` 长分片概况及推荐模式；`--strict` 在 `preflight_ok=false` 时非零退出 |
| `normalize <input_path> --output <dir>` | `normalize_lerobot_v3.py` | **默认非破坏输出到新目录**：写表/转码前先对全部待保留 episode 与相机执行**源时钟两档硬闸门**（Tier 1 仅在公共前缀 PTS 偏离 `<=0.5` 帧时允许尾部裁补 `<=2` 帧并记入 `.lingbot_adapted.json` 的 `adjusted_episodes`/`max_frame_delta`；Tier 2 错钟或缺证据直接非零中止、目标目录零污染）；实际删集即以 **FP64 Welford/Chan** 重建 `meta/stats.json`；完工自动封版 `.dataset_seal.json`，复用跳过严格核验 `(source_F, effective_options_digest, tool_version, output_F)` |
| `normalize <input_path> --in-place` | `normalize_lerobot_v3.py` | **显式原位零副本模式**：开始修改或删源前**强制跑完完整只读 preflight 与源时钟硬闸门**——若发现错钟、缺漏或孤儿超限，直接非零报错并保持源目录原封不动 |
| `normalize <input_path> --in-place --meta-only` | `normalize_lerobot_v3.py` | **纯 CPU 仅修元数据（v3.0）**：不占 GPU、不重编码视频，修复 `meta/tasks.parquet` 索引、空白/`"valid"` 指令、剔除 `struct`/多余相机特征并拍平 `shape:[1]` 列表列；实际删集（`drop_orphans`/`drop_episodes`）同样强制 FP64 重建 `meta/stats.json` 并更新 `.dataset_seal.json` |

## 轻量可选 `--recipe <file.toml>`

绝大多数标准 LeRobot v2/v3 数据集无需 recipe；极少数特殊数据集需要裁剪/一对一重命名相机或列、覆盖统一任务描述或版本绑定剔除坏集时，可传入白名单扁平 TOML（参考 [configs/recipe_example.toml](configs/recipe_example.toml)，严禁加入 `resample_fps` 或单帧毛刺插值）：

```toml
keep_cameras = []          # 留空保留全部非 depth/mask RGB 相机
drop_cameras = []          # 额外剔除相机名
drop_columns = []          # 额外剔除 Parquet 列名
default_task = ""          # 原任务全为空白/"valid" 时的兜底指令
override_task = ""         # 非空时强制覆盖所有任务为统一描述
robot_type = ""            # 非空时覆盖 meta/info.json 的 robot_type
drop_orphans = false       # true 允许丢弃缺视频/parquet 的孤儿集
max_orphan_ratio = 0.05    # 孤儿比例上限（默认 5%）

# [rename_cameras]
# "observation.images.cam_high" = "observation.images.top"

# [rename_columns]
# "observation.qpos" = "observation.state"

# [drop_episodes]
# source_fingerprint = "<64-hex source F>"
# episode_indices = [3, 17]
# reason = "corrupted telemetry"
```

## 保留的专项子命令（向后兼容）

| 子命令 | 脚本 | 适用数据集 / 用途 |
| --- | --- | --- |
| `habit` | `adapt_habit_v20_to_v30_inplace.py` | **`configinc/HABIT`**（v2.0 → v3.0）：纯 CPU `libx264` 零 B 帧流式重编、逐分片清理旧源片 |
| `molmoact2` | `adapt_molmoact2_inplace.py` | **`allenai/MolmoAct2-BimanualYAM-Dataset`**：零视频拷贝原位重排并融合 `tasks_annotated.parquet` |
| `rw-rl` | `adapt_rw_rl_inplace.py` | **`MINT-SJTU/RW-RL-Dataset`**：修复 `tasks.parquet` 索引 Bug 与清理未下载第 4 相机元数据 |
| `fix-scalar` | `fix_lerobot_scalar_shape1_inplace.py` | **通用 v3.0 修复**：原位并行拍平 `shape:[1]` 列表列为标量 `float32`/`int64` |

## 常用命令

```bash
T=/mnt/datasets/工具/lerobot_lingbot_adapters/bin/lerobot_lingbot_adapters

# 1. 只读预检（不占 GPU、不写磁盘）
$T inspect /path/to/lerobot_dataset

# 2. 默认非破坏标准化到新目录（自动沿用 CUDA_VISIBLE_DEVICES 或全部 GPU；纯 CPU 可加 --gpus none）
$T normalize /path/to/lerobot_dataset --output /path/to/output_v30 --workers 6

# 3. 显式原位升级（删源前自动跑只读 preflight 校验配对完整性）
$T normalize /path/to/lerobot_dataset --in-place --gpus 0,1 --workers 6

# 4. 仅修 v3.0 元数据与 Parquet（无 GPU、零视频重编码）
$T normalize /path/to/lerobot_v3_dataset --in-place --meta-only

# 5. 带轻量 recipe 或指定剔除相机
$T normalize /path/to/dataset --output /path/to/out --drop-cameras observation.images.wrist_extra --recipe configs/recipe_example.toml

# 6. 既有专项子命令（保持兼容）
$T habit /path/to/habit_dataset --workers 8 --ffmpeg-threads 2
$T molmoact2 /path/to/molmoact2_dataset
$T rw-rl /path/to/rw_rl_task
$T fix-scalar /path/to/lerobot_v3_dataset --workers 8
```
