# agibot2lerobot

面向 **AgiBot World Alpha（AgiBot G1 夹爪与任务 475 灵巧手）** 的统一原生数据转换与三层多模态静止帧清洗工具（`v0.4.0`）。
直接将原生 tar 归档 / `proprio_stats.h5` / AV1 视频一步转换为 **LeRobot `v2.1`**（默认，可选 `--format v3.0`），默认**只保留 8 路 RGB 视频与本体状态/动作**（跳过深度图），自动剔除缺 RGB 相机或帧数不符的集，支持**三层漏斗静止帧裁剪**、**`task_info` 子任务标注迁移（`subtask_index` + `meta/subtasks.jsonl`）**、**按 `task_name` 自动命名目录**以及**校验并发布到 NAS**。

| 子命令 | 作用 |
|---|---|
| `inspect` | 只读巡检全部或指定任务的现状：标注集数、观测解压数、RGB 8 路是否齐全、缺相机 episode、本体感知可用数、可转集数与剩余归档 |
| `preview` | 清洗预览（给数据中心用）：逐集体检 + 数值检查（只读，输出 JSON 报告与 `--events` 进度流） |
| `extract` | 按任务断点续跑解压归档（默认只从观测 tar 提取 8 路 RGB 视频、跳过 `depth/*.png`；`proprio_stats/*.tar` 默认按偏移直读不解压） |
| `convert` | 原生格式 → LeRobot `v2.1`（默认）或 `v3.0`：含三层静止帧裁剪、`subtask_index` 与 `action_config` 迁移、真实逐集统计与原始纳秒时间戳另存 |
| `verify` | 校验产物：结构与 `subtask_index` 检查、抽样与原生 H5/RGB 视频逐值比对、以及用对应版本 LeRobot 实际加载取样 |
| `publish` | 带 SHA-256 清单原子复制到目标位置（如 NAS）并读回校验，拒绝覆盖已有数据集 |
| `run` | 一条龙批处理：按任务依次 `extract` → `convert` → `verify` → `publish` → 清理本地产物与已解压观测 |

平台数据中心专用受控入口：`preview`、`check-episodes`、`convert-episodes`。

---

## 运行环境

- 工具目录：`/mnt/datasets/工具/agibot2lerobot`
- 启动器：`bin/agibot2lerobot`（可从任意目录调用，自动设置 `PYTHONDONTWRITEBYTECODE=1` 避免在源码目录生成 `__pycache__`）
- 虚拟环境：`.venv`（基于 conda 环境 `lerobot` 0.6.2，`--system-site-packages`，仅额外安装 `h5py`；不改动系统 conda 环境）

`.venv` 丢失时重建命令：

```bash
cd /mnt/datasets/工具/agibot2lerobot
/home/shawn/miniconda3/envs/lerobot/bin/python -m venv --system-site-packages .venv
.venv/bin/pip install h5py
```

---

## 机器人配置与关节映射

配置文件位于 `configs/`，格式与 `mcap2lerobot` 保持一致，不传 `-c` 时工具会自动按任务 ID 选择：

| 配置 | 适用任务 | `observation.state` | `action` | 相机 |
|---|---|---|---|---|
| `configs/agibot_g1.toml` | 除 `475` 外的全部 35 个夹爪任务 | 20 维（双臂 14 + 双夹爪 2 + 头 2 + 腰 2） | 22 维（同上 + 底盘速度 `x`/`yaw` 2） | 8 路 RGB（深度默认跳过） |
| `configs/agibot_g1_dexhand.toml` | 任务 `475`（`Ironing Clothes`，灵巧手） | 30 维（双臂 14 + 双灵巧手 12 + 头 2 + 腰 2） | 32 维（同上 + 底盘速度 2） | 8 路 RGB（深度默认跳过） |

说明：
- `robot_type = "a2d"`、`fps = 30`、整集任务模板 `"{task_name}.{init_scene_text}"` 均沿用 AgiBot 官方转换脚本约定；
- 源 H5 中 `action/joint/position` 与 `state/joint/position` 逐值相同，工具照原样保留不做平移；
- 转换时使用的配置全文及 SHA-256 会完整写入产物的 `meta/agibot_conversion.json`，供 `verify` 与血缘核对。

---

## 常用命令

```bash
T=/mnt/datasets/工具/agibot2lerobot/bin/agibot2lerobot
RAW=/mnt/dataset2/agibot_world_alpha

# 1. 全库巡检：查看 36 个任务解压进度、RGB 8 路齐全数、缺相机集与可转集数
$T inspect --raw-root $RAW --task-id all

# 2. 本地小样本试跑（例如只转 327 前 2 集到 LeRobot v2.1，RGB-only + 三层裁剪 + subtask_index）
$T run --raw-root $RAW --task-id 327 --no-extract --max-episodes 2 \
  --format v2.1 --skip-depth --naming-mode conflict-id --trim-scope head-tail --with-subtask-index \
  --output-root /tmp/agibot_v21_test

# 3. 单独校验已有产物（结构 + 与原生 H5/RGB 抽样比对 + LeRobot v2 加载）
$T verify --dataset /tmp/agibot_v21_test/pickup_items_in_the_supermarket__task_327 --raw-root $RAW

# 4. NAS 格式化后的一条龙全量转换（按任务：仅提取 RGB → 剔除缺相机集 → 三层裁剪 → 直出 v2.1 → 校验 → 发布 NAS → 清理本机）
$T run --raw-root $RAW --task-id all \
  --format v2.1 --skip-depth \
  --naming-mode conflict-id \
  --trim-scope head-tail \
  --with-subtask-index \
  --extracted-root /tmp/agibot_extract \
  --output-root /tmp/agibot_lerobot \
  --publish-root /mnt/nas_platform/agibot_world_alpha_v21 \
  --remove-local-after-publish --cleanup-extracted
```

---

## 可调参数一览（命令行参数优先于配置文件 `[output]` 段）

### 输出格式、模态与目录命名

| 选项 | 可选值 / 默认值 | 说明 |
|---|---|---|
| `--format` | `v2.1`（默认）、`v3.0` | 一步直写目标 LeRobot 版本，不生成中间版本产物 |
| `--skip-depth` / `--with-depth` | 默认 `--skip-depth` | 默认跳过 `depth/*.png`（解压与转换均跳过），仅保留 8 路 RGB 视频 |
| `--naming-mode` | `conflict-id`（默认）、`always-id`、`plain` | 效仿 `agibot_world_2026`：`conflict-id` 下 27 个唯一 `task_name` 直接用 `<slug>`（如 `take_out_a_usb_drive`），仅 4 组共 9 个重名任务（`327/354`、`356/360/372`、`377/380`、`388/389`）追加 `__task_<ID>` 消歧；`always-id` 全部带 `__task_<ID>`；`plain` 全部只用 `<slug>`（批量同名时提前拦截报错） |
| `--with-subtask-index` / `--no-subtask-index` | 默认开启 | 保持 `task_index` 指向整集任务描述（`meta/tasks.jsonl`），同时新增逐帧标量列 `subtask_index`（`int64`，未覆盖帧为 `-1`）与 `meta/subtasks.jsonl` 词表 |
| `-c / --config` | 自动选择 | 不传时任务 `475` 自动选 `agibot_g1_dexhand.toml`，其余选 `agibot_g1.toml` |
| `--workers` | `min(8, CPU/2)` | 并行体检与暂存进程数 |
| `--stats-frames` | `100` | 每集图像特征统计均匀抽取的最大帧数（数值列始终全量精确统计） |
| `--max-episodes` / `--episodes-file` | 全部可转集 | 试跑前 N 集，或严格只转 JSON 数组里指定的 episode ID |

### 三层漏斗静止帧裁剪参数（对齐 `agibot2026` 双模型共识 v4 规则）

| 选项 | 默认值 | 说明 |
|---|---|---|
| `--trim-scope` / `--no-trim` | `head-tail` | `head-tail`：仅自动裁剪贴着集首或集尾的净静止段，段中静止只报告不删；`all`：同时裁剪段中静止；`none` / `--no-trim`：关闭裁剪 |
| `--long-static-s` | `3.0`（90 步） | 第一/二层连续静止候选段的最短时长（秒） |
| `--min-delete-s` | `3.0`（90 步） | 第三层扣除安全缓冲后，净删除区间仍需满足的最短时长（按步数 `d_b - d_a` 独立复核） |
| `--buffer-frames` | `15`（0.5 秒） | 在靠近动作/视觉交互的一侧保留的安全缓冲帧数 |
| `--visual-global-threshold` | `2.0` | 第二层三路工作区相机（`top_head`、`hand_left`、`hand_right`）`160×96` 缩略图 `0.1s` 帧对全画面平均像素差阈值（0~255） |
| `--visual-patch-threshold` | `6.0` | 第二层三路工作区相机 `8×8` 局部网格最大块平均像素差阈值（0~255，捕捉人/物体进入视野或松手余摆） |
| `--visual-confirm-steps` | `2` | 第二层连续超限确认步数（被两侧通过帧对夹住的单次孤立闪烁不打断静默段，首尾边界不合并） |

三层裁剪漏斗逻辑简述：
1. **第一层（全自由度数值 + 滑窗/段跨度 + 异常保护）**：全自由度 `state`/`action` 单步差 `< 0.001`（G1 夹爪 state 由 mm 折算为 m；底盘速度 `action/robot/velocity` 检查幅值 `< 0.001`；若 H5 含合法单位四元数同时核验底盘位移与最短旋转角）；在连续静止 `≥ 3.0s` 段内进一步检查 **1s（30 步）滑窗极差 `< 0.003`** 与 **整段跨度 `< 0.005`**，拦截慢速蠕动；含 `NaN/Inf` 整集保护不裁。
2. **第二层（三路工作区相机 0.1s 密集 8×8 ROI 视觉门）**：只检查 `top_head`、`hand_left`、`hand_right`（排除拍身后遥操员的背视鱼眼），三路相机在同一采样帧对上须同时通过 `global_mean < 2.0` 与 `max_patch < 6.0`；缺相机或解码异常时只报告不自动删。
3. **第三层（15 帧安全缓冲 + 净删除步数二次核验）**：交互侧留 15 帧后，再次独立核验 `d_b - d_a ≥ 90` 步且剩余集长 `≥ 30` 帧。**未裁剪的集原样硬链接/复制原 MP4（零重编码）；仅发生裁剪的集按 `kept_indices` 重编码 8 路视频并同步重映射 `action_config`。**

---

## 产物结构与元数据约定

输出为标准 LeRobot `v2.1`（或 `v3.0`）数据集目录，附加文件均被 LeRobot 加载器安全忽略：

- `meta/info.json`：标准 LeRobot 元数据，`features` 包含 8 路 RGB 视频、`observation.state`、`action`、`timestamp`、`frame_index`、`episode_index`、`index`、`task_index` 以及新增的 `subtask_index`（`int64`，shape `[1]`）。
- `meta/tasks.jsonl`：整集任务描述词表（`{"task_index": i, "task": "{task_name}.{init_scene_text}"}`）。
- `meta/subtasks.jsonl`：子任务阶段词表（`{"subtask_index": i, "subtask": action_text, "skill": skill}`）；parquet 中不在任何 `action_config` 区间内的帧其 `subtask_index = -1`。
- `meta/episodes.jsonl`（v2.1）：每集元数据，除标准 `episode_index`、`tasks`、`length` 外，完整迁移 `agibot_episode_id`、`task_name`、`init_scene_text`、`subtasks` 以及按裁剪后帧号重映射的 `action_config`（同时保留 `source_start_frame`/`source_end_frame`）。
- `meta/episodes_stats.jsonl` 与 `meta/stats.json`：每集独立真实计算的统计与全局汇总统计（非全局统计复制）。
- `meta/agibot_episodes.jsonl`：逐集血缘与清洗记录（含 `raw_length`、`length`、`trimmed`、`deleted_ranges`、`reported_static_ranges`、原始纳秒首尾时间与 `action_config`）。
- `meta/agibot_timestamps.parquet`：逐帧无损保存 `episode_index`、`agibot_episode_id`、`frame_index`、`source_frame_index` 与原始 H5 `int64` 纳秒 `timestamp_ns`；data parquet 内的标准 `timestamp` 保持 `frame_index / 30` 与视频帧严格对齐。
- `meta/agibot_conversion.json`：工具版本、全部运行参数、配置全文/SHA-256、裁剪统计与被剔除 episode 原因。
- `meta/agibot_manifest.sha256`：`publish` 发布时写入的全量文件校验和清单。

---

## 安全与幂等

- **源数据严格只读**：尽量使用 `O_NOATIME`，绝不改写 `/mnt/dataset2` 或任何原始归档。
- **原子提交**：解压 `.part`、转换 `.<名>.partial`、发布 `.<名>.incoming`，组装自检通过后才原子改名为正式目录。
- **可断点续跑**：逐集写入暂存完成标记（含配置与裁剪指纹），中断后重跑只补未完成集；已存在数据集绝不静默覆盖。
- **空间保护**：解压、转换、发布前均预检剩余空间；`--cleanup-extracted` 仅删除本工具解压且原归档仍存在的观测目录。

---

## 在数据平台（robot-data-platform）中的接入方式

本机平台的部署登记为 `v0.4.0`，取代该部署里的旧版 `v0.2.0`。截至 2026-11-20，部署登记与本机工具指纹匹配；平台 Git 主线提交仍记录旧登记，不能仅靠拉取仓库复现本机工具。

- **登记名**：`agibot2lerobot`
- **工具本体**：`/mnt/datasets/工具/agibot2lerobot/`（启动器 `bin/agibot2lerobot`，源码目录 `agibot2lerobot/`）
- **平台登记包**：开发工作区为 `tools/agibot2lerobot/`，当前实际部署读取 `~/.local/opt/rdp/tools/agibot2lerobot/`。登记包含 `tool.toml`、型号配置副本 `configs/agibot_g1*.toml` 与预览清洗规则副本 `cleaning/agibot_g1*.toml`；工具源码不在登记包中。
- **支持输出版本**：`output_versions = ["v2.1", "v3.0"]`（默认 `v2.1`）。
- **沙箱受控调用**：

```bash
# 清洗预览（只读）
$T --events /dev/stderr preview -c configs/agibot_g1.toml --rules configs/agibot_g1.cleaning.toml \
  --index-cache 缓存目录 --result 结果.json --task-dir $RAW/observations/327

# 转换前快速核对
$T check-episodes -c configs/agibot_g1.toml --index-cache 缓存目录 <episode 目录>...

# 受控转换（默认 v2.1，也支持 --format v3.0）
$T --events /dev/stderr convert-episodes -c configs/agibot_g1.toml -o 产物目录 --format v2.1 \
  --index-cache 缓存目录 <episode 目录>...
```

- **指纹锁定**：`tool.toml` 锁定了 `bin/agibot2lerobot` 的 `size`/`sha256` 与 `agibot2lerobot/` Python 源码树的 `tree_sha256`；更新工具源码后需同步刷新登记包指纹与配置副本。
- **网页查看**：在平台 Web 页面「数据 → 工具库」点击 `agibot2lerobot` 行即可查看配置与命令模板，点击「说明」直接渲染本 `README.md`。

---

## 测试

```bash
PYTHONPATH=/mnt/datasets/工具/agibot2lerobot \
  AGIBOT_SAMPLE_DATASET=<样本数据集路径> \
  /mnt/datasets/工具/agibot2lerobot/.venv/bin/python -m pytest -v /mnt/datasets/工具/agibot2lerobot/tests
```
