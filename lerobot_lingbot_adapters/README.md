# lerobot_lingbot_adapters

工具库**类 B（已有 LeRobot v2/v3 → 标准/LingBot v3.0）统一收敛入口**。面向任意开源/存量 LeRobot（`v2.0` / `v2.1` / `v3.0`）提供通用的只读预检、非破坏新目录标准化、安全原位升级与纯 CPU 元数据修复，同时向后兼容保留 `habit` / `molmoact2` / `rw-rl` / `fix-scalar` 专项子命令。

## 通用子命令（新数据集默认入口）

| 子命令 | 脚本 | 用途与特点 |
| --- | --- | --- |
| `inspect <input_path>` | `normalize_lerobot_v3.py` | **只读预检（无 GPU、不写盘）**：输出 LeRobot 版本、数据根、相机、FPS、parquet/mp4 配对完整度、空白/`"valid"` 指令、`shape:[1]`/`struct` 列、B 帧与 `>900s` 长分片概况及推荐模式（支持 `--strict` / `--json`） |
| `normalize <input_path> --output <dir>` | `normalize_lerobot_v3.py` | **默认非破坏输出到新目录**：支持单数据集与多子集容器目录，自动继承保留 `.download_receipt.json`；内置 PyAV 进程内探测、`<5 MiB` CPU `libx264` + `>=5 MiB` NVENC 混合转码、NVDEC+NVENC `-f segment` 长分片切分（`>900s → <=600s`）、16 线程单趟元数据读、6/8 位路径模板识别、空白/`"valid"` 指令清洗与 `shape:[1]` 标量拍平 |
| `normalize <input_path> --in-place` | `normalize_lerobot_v3.py` | **显式原位零副本模式**：开始修改或删源前**强制跑完完整只读 preflight**——若发现 parquet/mp4 缺漏且未开启 `--drop-orphans`，或孤儿比例超过阈值（默认 `5%`），直接非零报错并保持源目录原封不动 |
| `normalize <input_path> --in-place --meta-only` | `normalize_lerobot_v3.py` | **纯 CPU 仅修元数据（v3.0）**：不占 GPU、不重编码视频，仅修复 `meta/tasks.parquet` 索引、空白/`"valid"` 指令、剔除 `struct`/多余相机特征并拍平 `shape:[1]` 列表列 |

## 轻量可选 `--recipe <file.toml>`

绝大多数标准 LeRobot v2/v3 数据集无需 recipe；极少数特殊数据集需要裁剪相机/列或覆盖统一任务描述时，可传入十几行扁平 TOML（参考 [configs/recipe_example.toml](configs/recipe_example.toml)）：

```toml
keep_cameras = []          # 留空保留全部非 depth/mask RGB 相机
drop_cameras = []          # 额外剔除相机名
drop_columns = []          # 额外剔除 Parquet 列名
default_task = ""          # 原任务全为空白/"valid" 时的兜底指令
override_task = ""         # 非空时强制覆盖所有任务为统一描述
robot_type = ""            # 非空时覆盖 meta/info.json 的 robot_type
drop_orphans = false       # true 允许丢弃缺视频/parquet 的孤儿集
max_orphan_ratio = 0.05    # 孤儿比例上限（默认 5%）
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
