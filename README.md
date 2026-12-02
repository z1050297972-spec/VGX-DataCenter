# VGX-DataCenter — `tool-ensemble`（自研数据转换工具集合分支）

本分支是 `VGX-DataCenter` 仓库下的**独立孤儿分支（orphan branch，与 `main`、`rdp-tools-optimization` 无公共提交历史，互不合并）**，专门存放非实验、自研的正式数据转换工具源码与 RDP 8601 动态清单。

## 包含内容

| 目录 | 用途 | 启动器 / 说明 |
| --- | --- | --- |
| `agibot2026/` | AgiBot World 2026（G2 / LeRobot v2.1）解压、去深度、重命名与三层多模态清洗 | `agibot2026/bin/agibot2026`（详见 `agibot2026/README.md`） |
| `agibot2lerobot/` | AgiBot World Alpha（G1）原生归档逐集流式转换与三层清洗（支持 v2.1 / v3.0） | `agibot2lerobot/bin/agibot2lerobot`（详见 `agibot2lerobot/README.md`） |
| `egopro2lerobot/` | 光轮 EgoSuite（EgoProStandard / EgoProDemo）MCAP 单遍无损转官方 LeRobot v3.0 | `egopro2lerobot/bin/egopro2lerobot`（详见 `egopro2lerobot/README.md`） |
| `_manifests/` | RDP `rdp-tools-optimization`（8601）动态发现用的 4 份外置声明式清单（`*.toml`） | `agibot2026.toml`、`agibot2lerobot.toml`、`egopro2lerobot.toml`、`mcap2lerobot.toml` |

### 未放入本分支的其他工具
- **`mcap2lerobot`**（R1 Lite ROS 2 MCAP → LeRobot Rust CLI）：已有独立上游仓库 [`ShawnRZ/mcap2lerobot`](https://github.com/ShawnRZ/mcap2lerobot.git)，本分支仅在 `_manifests/mcap2lerobot.toml` 保留接入清单。
- **松灵 Pika 工具**：旧版 `pika2lerobot` / `pika2lerobot-managed` 已于 2026-12-02 停用移除，现改用本机集成的官方终端工作台命令 `pika`（`pika-studio`）。
- **实验性目录**（人体/手部重建脚本与 `LW-Egosuite-DevKit` 等）：仅保留在数据工作站 `/mnt/datasets/工具/实验/人体重建/`，不纳入本分支。

## 工具与平台的解耦方式

1. **目录与运行环境隔离**：平台代码部署在 `~/.local/opt/rdp*`，工具本体独立部署在导航层非数据集目录 `<nav_root>/工具/<工具名>/`。平台绝不 `import` 工具源码，也不共享 Python 虚拟环境；各工具通过各自 `bin/<工具名>` 启动器显式调用指定解释器或 `.venv`。
2. **纯 CLI 子进程 + 声明式清单契约**：
   - **`rdp-tools-optimization`（8601，ADR 0012 / ADR 0013）**：平台动态扫描 `<nav_root>/工具/<工具名>/rdp-tool.toml` 或 `<nav_root>/工具/_manifests/*.toml`，自动渲染参数表单、以参数数组启动普通受控子进程并流式展示 stdout/stderr，退出码 0 后同盘 O(1) 改名入库。新增或更新工具无需改平台代码或重启服务。
   - **`main`（8600）**：通过平台仓库 `tools/<工具名>/tool.toml`（含程序与源码树 SHA-256 校验）对接工具；`egopro2lerobot` 以 `standalone-cli` 模式仅展示说明与推荐命令。
3. **数据写入边界**：原始数据盘只读，工具只向暂存/指定输出目录写产物；导航层更新、血缘记录（`来源.json`）与暂存清理统一由平台 `worker` 负责。

## 单独拉取与部署说明

仅拉取本分支（不含平台源码历史，体积不足 1 MB）：

```bash
git clone --branch tool-ensemble --single-branch https://github.com/Wanggcong/VGX-DataCenter.git vgx-tools
```

部署到数据工作站 `<nav_root>/工具/`（默认 `/mnt/datasets/工具/`）时，将 `agibot2026/`、`agibot2lerobot/`、`egopro2lerobot/` 与 `_manifests/` 复制或同步到目标工具库根目录，并按各工具 `README.md` 准备好对应 Python 环境（本分支不包含 `.venv/`）：

- `agibot2026`：启动器默认调用 `lerobot` conda 环境解释器（可按目标机路径调整 `bin/agibot2026`）。
- `agibot2lerobot`：在工具目录下基于 `lerobot` 环境建立 `.venv` 并安装 `h5py`（详见 `agibot2lerobot/README.md`）。
- `egopro2lerobot`：复用 `lerobot_conv` 环境，亦可通过环境变量 `EGOPRO2LEROBOT_PYTHON` 覆盖解释器路径。

> **分支维护约定**：请勿将 `tool-ensemble` 与 `main` 或 `rdp-tools-optimization` 互相 merge；本分支只记录工具源码与 `_manifests/` 的演进。
