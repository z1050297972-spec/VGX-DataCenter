# VGX-DataCenter — `tool-ensemble`（自研数据转换与清洗工具集合分支）

本分支是 `VGX-DataCenter` 仓库下的**独立孤儿分支（orphan branch，与 `main` 无公共提交历史，互不合并）**，专门存放非实验、自研的正式数据转换/清洗/开源下载工具源码及 RDP 主线 `main`（本机 8601 单实例部署）动态声明式清单。

## 工具体系组织规范（类 A / 类 B）

为避免工具目录无限膨胀或硬造脆弱的“万能大一统脚本”，`/mnt/datasets/工具/` 统一遵循 **类 A / 类 B** 两层收敛原则：

### 类 A：原生非 LeRobot 格式 → 直接产 LeRobot v3.0
- **组织方式**：按原始数据来源/采集生态独立建顶层目录 `<来源>2lerobot/`（如 `mcap2lerobot`、`egopro2lerobot`、`agibot2lerobot`）。
- **设计约定**：
  - **一步直出 LeRobot v3.0**（含零 B 帧视频与规范元数据），不再产中间过渡格式；
  - **默认写新目录 `{output_dir}`**，退出码 0 后由 8601 平台同盘 O(1) 入库登记；
  - **不硬造万能原生读取器**：不同采集生态（ROS 2 MCAP、光轮 EgoPro MCAP、AgiBot 归档等）保持各自独立演进，互不耦合。

### 类 B：已有 LeRobot v2/v3 → 标准 / LingBot v3.0
- **组织方式**：面向开源/存量 LeRobot v2.0/v2.1/v3.0 的通用升级、清洗与 LingBot-VLA 2.0 适配，统一收敛到 **`lerobot_lingbot_adapters/`**（新数据集默认走通用 `inspect` / `normalize`，不再为每个新开源数据集新开顶层目录）。
- **双模式与特例约定**：
  - **默认非破坏输出到新目录**（`normalize <input> --output <output_dir>`，自动保留 `.download_receipt.json`）；
  - **显式保留原位模式**（`normalize <input> --in-place`），并在删源前强制跑完只读 preflight，确保 parquet/mp4 对齐无致命缺漏（发现孤儿未开 `--drop-orphans` 或孤儿占比超过阈值如 `>5%` 直接非零报错并保留现场）；
  - **转换前源时钟硬闸门与删集 FP64 重算**：`inspect --strict` 与 `normalize` 在第一次写 Parquet 或转码前核验全部保留集与相机的源表跨度 `(N-1)/f` 和视频时长 `M/f`（仅当 `|M-N|<=2` 且公共前缀 PTS 偏离 `<=0.5` 帧时允许尾部裁补并记入 `.lingbot_adapted.json`；宏观错钟或证据不足直接非零中止）；凡发生删集（含 `--meta-only` / `drop_orphans` / 版本绑定 `drop_episodes`）必用 FP64 重算 `meta/stats.json`，并在成功输出后自动封版 `.dataset_seal.json`（复跑严格核对 `source_F`、recipe/选项摘要、工具版本与 `output_F`）；
  - **按需拆分 GPU / 无 GPU 模式**：纯元数据与 Parquet 修复走 `--meta-only`（无 GPU、零视频重编码）；`normalize` / `normalize_inplace` 声明 `gpu_count = 2` 用满双卡；
  - **轻量特例出口**：极少数特殊数据集需要相机/字段裁剪、显式一对一重命名、版本绑定 `drop_episodes` 或统一指令覆盖时，使用十几行扁平 TOML `--recipe <file.toml>`（参考 `lerobot_lingbot_adapters/configs/recipe_example.toml`），绝不塞入重型重采样或毛刺插值 DSL。
- **历史专项工具**：既有针对特定本体/批次的转换与清洗工具（`wanda_v21_to_v30`、`robocoin_v21_to_v30`、`robodesk_robomind_v21_to_v30`、`egosuite_to_lingbot`、`hiw500_cleaner`、`aloha_50hz_to_25hz`、`droid_pika_cleaner`）全部保留并已补齐 `rdp-tool.toml`，供 8601 `/tools` 统一展示与复现调用。

### 新工具最小接入标准

新增一个正式工具（通常为类 A 原生格式转换器或独立通用工具）只需满足以下 5 项最小契约，无需改动平台源码或重启 8601 服务：
1. **`bin/<tool>`**：具备可执行权限的入口脚本，内部显式绑定对应 Python/.venv（支持 `*_PYTHON` 环境变量覆盖）并隔离 `PYTHONPATH`；
2. **`--help`**：参数清晰、退出码规范；
3. **可选 `inspect` 子命令**：只读预检，供人工排查与 `rdp-tool.toml` 的 `[modes.preflight]` 复用；
4. **`<分类>/<tool>/rdp-tool.toml`**：按四大分类（`下载工具/`、`数据集处理/`、`检验工具/`、`预训练与发布/`）放置，严格匹配 `rdp.jobs.tool_runner.manifest` schema，明确标注 `category`、`tool_dir = "."`、`requires_gpu`、`default_ingest_mode`、`modifies_input` 与真实 CLI 参数；
5. **半页 `README.md`**：说明输入/输出形态、关键模式与 2–3 条典型命令。

---

## 四分类目录与全部 15 个已登记工具总览

工具库根目录按四大业务分类组织（另有 `实验/` 目录仅保留在数据工作站、平台扫描自动跳过；历史 `_manifests/` 外置清单目录已退役，各工具清单统一内聚为 `<分类>/<工具>/rdp-tool.toml`）：

| # | 分类 | 工具 ID | 定位 | 清单路径 | 主要用途 | 默认输出策略 | 启动器 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `下载工具` | `rdp-dl` | 开源下载 | `下载工具/rdp-dl/rdp-tool.toml` | Hugging Face / `hf-mirror.com` 零依赖断点续传下载、Keep-Alive 复用、流式校验与 `.download_receipt.json` + `.download_files.jsonl` 血缘回执（`v0.2.3`） | 新目录 `{output_dir}`（`开源下载`） | `下载工具/rdp-dl/bin/rdp-dl` |
| 2 | `数据集处理` | `mcap2lerobot` | 类 A（原生入库） | `数据集处理/mcap2lerobot/rdp-tool.toml` | R1 Lite ROS 2 MCAP → LeRobot v3.0 / v2.1（Rust CLI，独立上游仓） | 新目录 `{output_dir}` | `数据集处理/mcap2lerobot/target/release/mcap2lerobot` |
| 3 | `数据集处理` | `egopro2lerobot` | 类 A（原生入库） | `数据集处理/egopro2lerobot/rdp-tool.toml` | 光轮 EgoSuite（EgoProStandard / EgoProDemo）MCAP 单遍无损直出 LeRobot v3.0 | 新目录 `{output_dir}` | `数据集处理/egopro2lerobot/bin/egopro2lerobot` |
| 4 | `数据集处理` | `agibot2lerobot` | 类 A（原生入库） | `数据集处理/agibot2lerobot/rdp-tool.toml` | AgiBot World Alpha（G1）原生归档逐集流式转换与三层静止帧清洗（v2.1 / v3.0） | 新目录 `{output_dir}` | `数据集处理/agibot2lerobot/bin/agibot2lerobot` |
| 5 | `数据集处理` | `agibot2026` | 类 A / 归档清洗 | `数据集处理/agibot2026/rdp-tool.toml` | AgiBot World 2026（G2 / LeRobot v2.1）解压、去深度、重命名与三层多模态清洗 | 新目录 `{output_dir}` | `数据集处理/agibot2026/bin/agibot2026` |
| 6 | `数据集处理` | `lerobot_lingbot_adapters` | **类 B（通用入口）** | `数据集处理/lerobot_lingbot_adapters/rdp-tool.toml` | **通用 LeRobot v2/v3 → LingBot v3.0 标准化**（`inspect --strict` / `normalize` / `normalize_inplace` / `normalize_meta`，`2×GPU`，含源时钟两档硬闸门、删集 FP64 重建与自动封版 `.dataset_seal.json`），兼容 `habit` / `molmoact2` / `rw-rl` / `fix-scalar` | 默认新目录 `{output_dir}`；显式支持安全 `--in-place` | `数据集处理/lerobot_lingbot_adapters/bin/lerobot_lingbot_adapters` |
| 7 | `数据集处理` | `wanda_v21_to_v30` | 类 B（专项转换） | `数据集处理/wanda_v21_to_v30/rdp-tool.toml` | LeCAR-Lab/Wanda v2.1 → LingBot LeRobot v3.0（双卡 NVENC 去 B 帧、6 项元数据修复） | 新目录 `{output_dir}` | `数据集处理/wanda_v21_to_v30/bin/wanda_v21_to_v30` |
| 8 | `数据集处理` | `robocoin_v21_to_v30` | 类 B（专项转换） | `数据集处理/robocoin_v21_to_v30/rdp-tool.toml` | RoboCOIN（Cobot_Magic / RMC-AIDA-L / Galbot G1）v2.1 → v3.0 与 `fix-subtasks` 原位子任务升级 | 新目录 `{output_dir}`（`fix-subtasks` 原位） | `数据集处理/robocoin_v21_to_v30/bin/robocoin_v21_to_v30` |
| 9 | `数据集处理` | `robodesk_robomind_v21_to_v30` | 类 B（专项转换） | `数据集处理/robodesk_robomind_v21_to_v30/rdp-tool.toml` | 美团 RoboDesk RoboMIND v1.2 (v2.1) → LingBot v3.0（去 B 帧 + `joint_gripper` 合成 + `fix-tasks`） | 新目录 `{output_dir}`（`fix-tasks` 原位） | `数据集处理/robodesk_robomind_v21_to_v30/bin/robodesk_robomind_v21_to_v30` |
| 10 | `数据集处理` | `egosuite_to_lingbot` | 类 B（重打包） | `数据集处理/egosuite_to_lingbot/rdp-tool.toml` | EgoSuite-LightWheel 单集 v3.0 → 3 视角 480p 合并分片 + Eq. 1 相机系 `norm-stats` | 新目录 `{output_dir}` | `数据集处理/egosuite_to_lingbot/bin/egosuite_to_lingbot` |
| 11 | `数据集处理` | `hiw500_cleaner` | 类 B（专项清洗） | `数据集处理/hiw500_cleaner/rdp-tool.toml` | BitRobot `HIW-500-LeRobot` (Unitree G1) 原位 234 类子任务重构与 1280×480 双目左目裁切重编 | 原位（`modifies_input = true`） | `数据集处理/hiw500_cleaner/bin/hiw500_cleaner` |
| 12 | `数据集处理` | `aloha_50hz_to_25hz` | 类 B（专项清洗） | `数据集处理/aloha_50hz_to_25hz/rdp-tool.toml` | ALOHA 8 子集 50Hz → 25Hz 精确偶数帧降采样、零 B 帧重编、视频越界修复与内嵌 PNG 转 MP4 | 新目录 `{output_dir}` | `数据集处理/aloha_50hz_to_25hz/bin/aloha_50hz_to_25hz` |
| 13 | `数据集处理` | `droid_pika_cleaner` | 类 B（专项清洗） | `数据集处理/droid_pika_cleaner/rdp-tool.toml` | DROID 100 空指令过滤 + AV1→H.264 零 B 帧裁剪；Pika 去 16-bit TIFF 深度列 + 6D→16D 规范四元数 | 新目录 `{output_dir}` | `数据集处理/droid_pika_cleaner/bin/droid_pika_cleaner` |
| 14 | `检验工具` | `lerobot_validator` | LeRobot 11 项统一校验 | `检验工具/lerobot_validator/rdp-tool.toml` | 校验 LeRobot v2/v3 子集的目录、分片、索引、任务、列结构、划分和时序，在子集根目录原子写入 `report.json` | 原位写 `report.json`（只读原始数据） | `检验工具/lerobot_validator/bin/lerobot_validator` |
| 15 | `预训练与发布` | `lingbot_pretrain_utils` | L4 预训练与交付管线 | `预训练与发布/lingbot_pretrain_utils/rdp-tool.toml` | 紧接 8601 `/models` 与 `rdp inspect-lerobot --deep`：提供统一封版（`seal`）、FP64 `norm-stats`（默认 100% + `provenance`）、真链路 `verify-group`/`smoke-test`、5 列单源 `build-release`、全检 `rewrite-root`、原子归档 `publish-nas`、纯标准库加固 `nas-upload` 与集群实读签收 `cluster-verify`（`v0.5.0`，11 子命令 / 9 模式） | 只读/原位元数据/原子归档 | `预训练与发布/lingbot_pretrain_utils/bin/lingbot_pretrain_utils` |

### 未放入本分支源码的其他工具
- **`mcap2lerobot`**（R1 Lite ROS 2 MCAP → LeRobot Rust CLI）：已有独立上游仓库 [`ShawnRZ/mcap2lerobot`](https://github.com/ShawnRZ/mcap2lerobot.git)，本分支仅在 `数据集处理/mcap2lerobot/rdp-tool.toml` 保留接入清单。
- **松灵 Pika 采集工具**：旧版 `pika2lerobot` / `pika2lerobot-managed` 已停用移除，原生采集转换使用官方工作台命令 `pika`（`pika-studio`）；已转出的 LeRobot v3.0 预训练清洗由 `数据集处理/droid_pika_cleaner/` 提供。
- **实验性目录**（人体/手部重建脚本与 `LW-Egosuite-DevKit` 等）：仅保留在数据工作站 `/mnt/datasets/工具/实验/人体重建/`，不纳入本分支。

---

## 工具与平台的解耦方式（对接主分支 `main` / 本机 8601 部署）

1. **目录与运行环境隔离**：平台代码部署在 `~/.local/opt/rdp-8601`（或默认 `~/.local/opt/rdp`），工具本体独立部署在导航层非数据集目录 `<nav_root>/工具/<分类>/<工具名>/`。平台绝不 `import` 工具源码或 `torch`/`lerobot` 等重型 ML 依赖；各工具通过各自 `bin/<工具名>` 启动器显式调用指定解释器或 `.venv`（支持环境变量覆盖）。
2. **纯 CLI 子进程 + 声明式清单契约（ADR 0012 / ADR 0013）**：
   - 平台每次打开/刷新 `/tools` 页面递归扫描 `<nav_root>/工具/` 下所有 `rdp-tool.toml`（跳过隐藏目录、`实验/` 与历史 `_manifests/`，共 15 个正式已登记工具），自动渲染多模式与分组参数表单、以参数数组启动受控子进程并流式展示 stdout/stderr，并支持管理员在 `/tools` 动态调整工具分类及目录迁移。新增或更新工具无需改平台代码或重启服务。
   - **开源下载闭环（`rdp-dl`）**：`下载工具/rdp-dl/rdp-tool.toml` 声明 `requires_input = false` 与 `allow_network = true`，供平台 `/downloads` 终端工作台实时生成终端命令或一键后台运行；校验通过后自动写出 `.download_receipt.json`（及 `.download_files.jsonl`），在后续 `lerobot_lingbot_adapters normalize --output` 中自动继承保留。
   - **L1–L3 → 封版 → L4 → 交付闭环**：平台 `/models` 准入检测调用 `检验工具/lerobot_validator`（及本地 CLI `rdp inspect-lerobot --deep <dir>`）完成零 `torch`/`lerobot` 依赖的 **L1–L3 全量静态普筛与 ACL 门控**并导出 `PassedManifestExport` JSON；`lerobot_lingbot_adapters` 与 `lingbot_pretrain_utils/dataset_seal.py` 统一产出 5 字段有界头 `.dataset_seal.json`（确定性指纹 `F`）；`lingbot_pretrain_utils` 在隔离 `lingbotvla` 环境完成 **FP64 `norm-stats`、真链路 `verify-group`/`smoke-test`、单源 `build-release`、原子归档 `publish-nas`**，并配套纯标准库 `nas_cluster_uploader.py` 与 `verify.py` 实现零 `os.walk` 有线上传和集群训练账号实读签收 `verified`。
3. **数据写入边界**：新产出类工具写向暂存/指定输出目录（隐藏暂存目录 `.incoming*` / `.rdp-staging` 不被平台扫描，完成后原子正名入库）；原位清洗/校验类工具声明 `default_ingest_mode = "none"` 与 `modifies_input = true`，采用原子临时文件 + `os.replace` 保障断电安全。

## 单独拉取与部署说明

仅拉取本分支（不含平台源码历史）：

```bash
git clone --branch tool-ensemble --single-branch https://github.com/Wanggcong/VGX-DataCenter.git vgx-tools
```

部署到数据工作站 `<nav_root>/工具/`（默认 `/mnt/datasets/工具/`）时，将四大分类目录同步到目标工具库根目录，并准备好对应 Python 环境（本分支不包含 `.venv/`）：

- `下载工具/rdp-dl`：仅使用系统 Python 3 标准库（零第三方依赖），推荐将启动器或封装脚本置于 `~/.local/bin/rdp-dl`。
- `数据集处理/agibot2026`、`wanda_v21_to_v30`、`robocoin_v21_to_v30`：默认调用 `lerobot` conda 环境（均支持 `*_PYTHON` 环境变量覆盖）。
- `数据集处理/agibot2lerobot`：在工具目录下基于 `lerobot` 环境建立 `.venv` 并安装 `h5py`。
- `数据集处理/egopro2lerobot`：默认调用 `lerobot_conv` 环境（支持 `EGOPRO2LEROBOT_PYTHON` 覆盖）。
- `数据集处理/robodesk_robomind_v21_to_v30`、`hiw500_cleaner`、`egosuite_to_lingbot`、`aloha_50hz_to_25hz`、`droid_pika_cleaner`、`lerobot_lingbot_adapters`，`预训练与发布/lingbot_pretrain_utils`，以及 `检验工具/lerobot_validator`（优先使用工具目录 `.venv`，否则调用 `lingbotvla`）：默认调用 `lingbotvla` conda 环境（均支持对应 `*_PYTHON` 环境变量覆盖）。

> **分支维护约定**：请勿将 `tool-ensemble` 与 `main` 互相 merge；本分支只记录正式自研工具源码与声明式清单的演进。
