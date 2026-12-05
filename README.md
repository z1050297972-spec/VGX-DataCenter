# VGX-DataCenter — `tool-ensemble`（自研数据转换与清洗工具集合分支）

本分支是 `VGX-DataCenter` 仓库下的**独立孤儿分支（orphan branch，与 `main` 无公共提交历史，互不合并）**，专门存放非实验、自研的正式数据转换/清洗/开源下载工具源码及 RDP 主线 `main`（本机 8601 单实例部署）动态声明式清单。

## 包含内容

### 一、原始数据入库、归档转换与开源下载工具（通过 `_manifests/*.toml` 接入平台）

| 目录 | 用途 | 启动器 / 说明 |
| --- | --- | --- |
| `agibot2026/` | AgiBot World 2026（G2 / LeRobot v2.1）解压、去深度、重命名与三层多模态清洗 | `agibot2026/bin/agibot2026`（详见 `agibot2026/README.md`） |
| `agibot2lerobot/` | AgiBot World Alpha（G1）原生归档逐集流式转换与三层清洗（支持 v2.1 / v3.0） | `agibot2lerobot/bin/agibot2lerobot`（详见 `agibot2lerobot/README.md`） |
| `egopro2lerobot/` | 光轮 EgoSuite（EgoProStandard / EgoProDemo）MCAP 单遍无损转单集官方 LeRobot v3.0 | `egopro2lerobot/bin/egopro2lerobot`（详见 `egopro2lerobot/README.md`） |
| `rdp-dl/` | 面向 Hugging Face / `hf-mirror.com` 的零依赖开源数据集与模型权重 CLI 下载器（并发断点续传、流式 SHA-256/SHA-1 校验、多子目录与相机过滤、`.download_receipt.json` 自动血缘回执） | `rdp-dl/bin/rdp-dl`（详见 `rdp-dl/README.md`） |
| `_manifests/` | 平台动态发现用的 5 份外置声明式清单（`*.toml`） | `agibot2026.toml`、`agibot2lerobot.toml`、`egopro2lerobot.toml`、`mcap2lerobot.toml`、`rdp-dl.toml` |

### 二、通用格式转换、重打包、原位清洗与 L4 管线工具（内置 `<工具名>/rdp-tool.toml`，接入 8601 `/tools`）

| 目录 | 用途 | 启动器 / 说明 |
| --- | --- | --- |
| `wanda_v21_to_v30/` | `[格式转换]` LeCAR-Lab/Wanda v2.1 → LingBot LeRobot v3.0（双卡 NVENC 去 B 帧、6 项元数据修复、事务 `--in-place`） | `wanda_v21_to_v30/bin/wanda_v21_to_v30` |
| `robocoin_v21_to_v30/` | `[格式转换]` RoboCOIN（Cobot_Magic / RMC-AIDA-L / Galbot G1）v2.1 → v3.0（无损 AV1 / NVENC + NFSv3 容错 + `fix-subtasks` 细粒度子任务原位升级） | `robocoin_v21_to_v30/bin/robocoin_v21_to_v30` |
| `robodesk_robomind_v21_to_v30/` | `[格式转换]` 美团 RoboDesk RoboMIND v1.2 (v2.1) → LingBot v3.0（去 B 帧 + `joint_gripper` 合成 + `fix-tasks` 原位指令列清洗） | `robodesk_robomind_v21_to_v30/bin/robodesk_robomind_v21_to_v30` |
| `egosuite_to_lingbot/` | `[重打包]` EgoSuite-LightWheel 单集 v3.0 → 3 视角 480p 合并分片（NVDEC+CPU 混合解码 + 本地 NVMe `faststart` + Eq. 1 相机系补丁与 `norm-stats`） | `egosuite_to_lingbot/bin/egosuite_to_lingbot` |
| `lerobot_lingbot_adapters/` | `[原位清洗]` 开源多本体零冗余原位清洗：`habit`（v2.0→v3.0 纯 CPU）、`molmoact2`（零视频拷贝重排）、`rw-rl`（元数据修复）、`fix-scalar`（通用 `shape:[1]` 列表拍平） | `lerobot_lingbot_adapters/bin/lerobot_lingbot_adapters` |
| `lingbot_pretrain_utils/` | `[L4管线]` 紧接 8601 `/models` L1–L3 静态准入：支持直读其导出的 `PassedManifestExport` JSON 或 `.txt`，执行 L4 真训练管线验收（`verify-group`/`smoke-test`）、高速 `norm-stats`、`export-txt`、`rewrite-root` 与双路 `upload` | `lingbot_pretrain_utils/bin/lingbot_pretrain_utils` |

### 三、特定数据集专项清洗工具（纯 CLI 归档，不挂 `rdp-tool.toml`）

以下 3 个工具针对特定已完成清洗的单体数据集设计，完整保留源码、启动器、配置与文档，但不暴露到 8601 `/tools` 页面以保持工具栏清爽（仍可直接 CLI 调用）：

| 目录 | 用途 | 启动器 / 说明 |
| --- | --- | --- |
| `hiw500_cleaner/` | BitRobot `HIW-500-LeRobot` (Unitree G1) 原位子任务重构（234 类细粒度标签）与 1280×480 双目左目裁切重编 | `hiw500_cleaner/bin/hiw500_cleaner` |
| `aloha_50hz_to_25hz/` | ALOHA 8 子集 50Hz → 25Hz 精确偶数帧降采样、零 B 帧重编、视频边界错位修复与内嵌 PNG 转 MP4 | `aloha_50hz_to_25hz/bin/aloha_50hz_to_25hz` |
| `droid_pika_cleaner/` | DROID 100 空指令过滤 + AV1→H.264 零 B 帧裁剪重编；Pika 剔除 16-bit TIFF 深度列 + 6D→16D 规范四元数转换 | `droid_pika_cleaner/bin/droid_pika_cleaner` |

### 未放入本分支的其他工具
- **`mcap2lerobot`**（R1 Lite ROS 2 MCAP → LeRobot Rust CLI）：已有独立上游仓库 [`ShawnRZ/mcap2lerobot`](https://github.com/ShawnRZ/mcap2lerobot.git)，本分支仅在 `_manifests/mcap2lerobot.toml` 保留接入清单。
- **松灵 Pika 采集工具**：旧版 `pika2lerobot` / `pika2lerobot-managed` 已停用移除，原生采集转换使用官方工作台命令 `pika`（`pika-studio`）；已转出的 LeRobot v3.0 预训练清洗由 `droid_pika_cleaner/` 提供。
- **实验性目录**（人体/手部重建脚本与 `LW-Egosuite-DevKit` 等）：仅保留在数据工作站 `/mnt/datasets/工具/实验/人体重建/`，不纳入本分支。

## 工具与平台的解耦方式（对接主分支 `main` / 本机 8601 部署）

1. **目录与运行环境隔离**：平台代码部署在 `~/.local/opt/rdp-8601`（或默认 `~/.local/opt/rdp`），工具本体独立部署在导航层非数据集目录 `<nav_root>/工具/<工具名>/`。平台绝不 `import` 工具源码或 `torch`/`lerobot` 等重型 ML 依赖；各工具通过各自 `bin/<工具名>` 启动器显式调用指定解释器或 `.venv`（支持环境变量覆盖）。
2. **纯 CLI 子进程 + 声明式清单契约（ADR 0012 / ADR 0013）**：
   - 平台每次打开/刷新 `/tools` 页面动态扫描 `<nav_root>/工具/<工具名>/rdp-tool.toml` 与 `<nav_root>/工具/_manifests/*.toml`（共 11 个高频通用工具，含开源下载 CLI `rdp-dl`），自动渲染多模式与分组参数表单、以参数数组启动受控子进程并流式展示 stdout/stderr。新增或更新工具无需改平台代码或重启服务。
   - **开源下载方案 A 闭环（`rdp-dl`）**：`_manifests/rdp-dl.toml` 声明 `requires_input = false` 与 `allow_network = true`，供平台 `/downloads` 终端工作台实时生成终端命令或一键后台运行（受限仓库由平台仅经子进程 `HF_TOKEN` 环境变量安全注入）；校验通过后自动写出 `.download_receipt.json`，由平台 `tool_ingest` 与存储根一键扫描自动归类为「开源下载」并记入 `来源.json` 血缘。
   - **L1–L3 → L4 分层闭环**：平台内置的 `/models` 准入检测（`dataset_arch_check`）负责无 ML 依赖的 **L1–L3 静态普筛与 ACL 门控**，并导出「通过子集清单 JSON（`PassedManifestExport`）」；`lingbot_pretrain_utils` 直接读取该 JSON（或 `.txt`），在隔离 `lingbotvla` 环境内完成 **L4 真训练管线验收（`VLADataset` + `torchcodec 0.6.0` + `FeatureTransform`）与高速 `norm_stats`**，也可通过 `export-txt` 转换为下游 `.txt` 列表，消除跨阶段手工拼接。
3. **数据写入边界**：新产出类工具写向暂存/指定输出目录，退出码 0 后由平台 `worker` 负责同盘 O(1) 改名入库与血缘记录；原位清洗/校验类工具默认声明 `default_ingest_mode = "none"`，均采用原子临时文件 + `fsync` + `os.replace` 保障断电安全。

## 单独拉取与部署说明

仅拉取本分支（不含平台源码历史）：

```bash
git clone --branch tool-ensemble --single-branch https://github.com/Wanggcong/VGX-DataCenter.git vgx-tools
```

部署到数据工作站 `<nav_root>/工具/`（默认 `/mnt/datasets/工具/`）时，将各工具目录与 `_manifests/` 同步到目标工具库根目录，并准备好对应 Python 环境（本分支不包含 `.venv/`）：

- `rdp-dl`：仅使用系统 Python 3 标准库（零第三方依赖），推荐软链 `rdp-dl/bin/rdp-dl` 至 `~/.local/bin/rdp-dl`。
- `agibot2026` / `wanda_v21_to_v30` / `robocoin_v21_to_v30`：默认调用 `lerobot` conda 环境（均支持 `*_PYTHON` 环境变量覆盖）。
- `agibot2lerobot`：在工具目录下基于 `lerobot` 环境建立 `.venv` 并安装 `h5py`。
- `egopro2lerobot`：默认调用 `lerobot_conv` 环境（支持 `EGOPRO2LEROBOT_PYTHON` 覆盖）。
- `robodesk_robomind_v21_to_v30`、`hiw500_cleaner`、`egosuite_to_lingbot`、`aloha_50hz_to_25hz`、`droid_pika_cleaner`、`lerobot_lingbot_adapters`、`lingbot_pretrain_utils`：默认调用 `lingbotvla` conda 环境（均支持对应 `*_PYTHON` 环境变量覆盖）。

> **分支维护约定**：请勿将 `tool-ensemble` 与 `main` 互相 merge；本分支只记录正式自研工具源码与声明式清单的演进。
