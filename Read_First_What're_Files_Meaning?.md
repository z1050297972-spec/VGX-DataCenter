# Read First：项目目录与阅读指南

> 更新于 2026-12-12（初版日期：2026-10-23）。本文帮你快速摸清仓库里每个目录和文件是干什么的。项目能力、安装与示例见 [README](README.md)，具体进度以各工单的 `Status:` 与合并记录为准。

先记住一句话：**`docs/` 看说明，`.scratch/` 看任务和进度，`src/` 看代码，`tests/` 看测试。**

不用一口气读完所有文档——先想清楚手头要解决什么问题，再按下面这张表直接找入口。AI 辅助开发迭代很快，但每一项需求、实现和验收都留有可追溯的记录。

---

## 按问题找入口

| 你想了解什么 | 去哪里看 |
|---|---|
| 项目能做什么、怎么安装、怎么跑起来？ | [README](README.md) |
| 不知道某类文档应该放在哪里？ | [文档地图](docs/README.md) |
| 最早的需求是什么？运行环境后来改过什么？ | [需求与环境事实](docs/brief/)（同类事实冲突时以日期较新的为准） |
| 调研过哪些方案，选型依据是什么？ | [技术调研](docs/research/) |
| 整体规划里哪些已经敲定、哪些还没定？ | [平台规划总览](.scratch/platform-v1/map.md) · [决策票](.scratch/platform-v1/issues/) |
| 重要且难以逆转的架构决定是什么？ | [ADR 架构决策记录](docs/adr/) |
| 某个阶段具体做完了哪些任务？ | 对应阶段的 `issues/`，看工单的 `Status:`、范围与 `Comments` |
| 网页怎么操作？怎么安装、升级、排错？ | [使用手册](docs/manual/使用手册.md) · [运维手册](docs/manual/运维手册.md) |
| 导航层的目录、软链接和 JSON 分别是什么意思？ | [导航层手册](docs/manual/导航层手册.md) |
| 平台整体架构、7 大模块划分与数据流转是什么？ | [架构与数据流手册](docs/manual/架构与数据流手册.md)（含全景与各模块三合一矢量图及载荷说明） |
| 后端 HTTP API 怎么调用、参数和报错格式是什么？ | [API 参考手册](docs/manual/API参考手册.md)（基于 [openapi.json](src/web/src/api/openapi.json) 核对） |
| 某个项目术语的具体含义是什么？ | [术语表](GLOSSARY.md) |

---

## 当前主线阶段快照

以下为截至 **2026-12-12** 核对的主线状态（不代表每一台部署机器都已经完成升级）：

- **双分支结构**：平台唯一主分支为 **`main`**（整合单目录数据集架构、分类导览与分布表工作台、独立模型权重、纯 CLI 动态清单工具接口、Platform v2 与开源下载方案 A，本机单实例运行在 `8601` 端口，数据库迁移头 **`0026_single_root_datasets`**）；仓库另维护独立孤儿分支 **`tool-ensemble`** 存放自研外部工具源码，与 `main` 互不合并。
- **关键基线文档**：[0022 Platform v2 交付基线](docs/brief/0022-环境事实更新-Platform-v2三功能交付.md) · [0023 主分支收口与方案 A 下载基线](docs/brief/0023-环境事实更新-主分支收口与方案A开源下载.md) · [0024 单目录数据集架构与独立模型权重基线](docs/brief/0024-环境事实更新-单目录数据集架构与独立模型权重.md)。

| 阶段 | 内容与当前进度 |
|---|---|
| **M0** | 基础平台；01–11、13、14 号工单完成。第 12 张「本地备份与恢复」尚未开工 |
| **M1** | 数据集扫描、浏览、目录体检与受控导航层写入；10 张工单全部完成 |
| **M1.5** | 查看与就地编辑、统一筛选、多场景、手动排查、分类值管理、大小同步及 Episode 同步回放；全部完成并合并 |
| **M2 → 开源下载方案 A** | 退役旧版内置 `aria2c` 引擎，切换为零依赖 `rdp-dl` 终端工作台（`/downloads`）、可展开下载保护与在线预检说明、一键纯 CLI 后台执行与 `.download_receipt.json` 自动溯源；保留网络、镜像与资源监控 |
| **界面优化与单目录重构** | 浅色「暖色有机」主题（顶部 `VGX / DATA` + 底部珊瑚红悬浮胶囊主菜单）、深色跟随系统、9 宫格首页工作台；2026-12-12 退役 `按任务 / 按格式` 双目录与目录树，升级为单目录 `数据集/<数据集名>/` +「分类导览 / 场景 × 任务分布表」双视角 + 右侧宽幅详情抽屉（[ADR 0017](docs/adr/0017-单目录数据集登记与格式解耦.md)） |
| **M3** | 机器人登记、采集词表、数据集采集信息与人工转换血缘；第 01–06 张完成 |
| **M4–M4.7 → 极简工具接口** | 按 ADR 0012 / 0013 统一为 `rdp-tool.toml` / `_manifests/*.toml` 动态清单、3×3 九宫格目录、多卡 `gpu_count` 调度（`0024_job_gpu_indices`）与纯 CLI 流式执行；旧版 `pika2lerobot` 已停用，Pika 改用系统终端命令 `pika` |
| **Platform v2 与独立权重** | 存储盘动态热管理与用户级权限隔离（ADR 0014）、管理员扫描存储盘与两阶段同步（ADR 0015）、多版本模型架构准入检测与权重仓库 `/models`（ADR 0016，`0025_standalone_model_weights` 支持 Qwen/FLUX/SAM 等独立模型权重登记与误建架构清理） |
| **M5** | R1 Lite 连接检查与实时预览；第 01–04、06、08–12 张完成，数据流检查待真机实测，AutoLife 待接入 |
| **M6** | 采集录制；规划中 |

> **如何辨别新旧文档**：M1.5 的 12–19 号工单陆续调整了不少交互与数据规则（包括场景多选、长子任务保存、手动排查、五维筛选统一读 `数据集信息.json`、批量移除场景/任务、大小写回第 4 项、移除用户撤回功能，以及第 19 张移除已完成迁移使命的回填入口）。查看当前行为时，请以**后续工单、修订后的 ADR 和最新版手册**为准；早期的 `decisions.md`、阶段 `spec` 与旧工单只做历史留档，不要单独当作现行说明。
>
> **合并、推送和部署是三件独立的事**：`scripts/setup.sh` 默认安装到 `~/.local/opt/rdp`（`8600` 端口），本机当前运行的单实例位于 `~/.local/opt/rdp-8601`（`8601` 端口）。把代码推送或拉取到 GitHub **不会**自动升级线上服务，必须由管理员执行 `scripts/upgrade.sh` 后服务才会跟进本地 `main`。实时版本以 Git 引用与部署核对为准。

---

## 目录结构一览

```text
robot-data-platform/
├── docs/                              项目说明书
│   ├── README.md                      文档地图与文件归属
│   ├── brief/                         原始需求、环境事实与追加更新（0001–0024）
│   ├── adr/                           重要架构决策及理由（0001–0017）
│   ├── tools/examples/                极简纯 CLI 工具参考清单（agibot2026 / agibot2lerobot / egopro2lerobot / mcap2lerobot / rdp-dl）
│   ├── research/                      技术调研结果与出处
│   ├── manual/                        使用、运维、导航层、API 参考、架构与数据流手册及界面截图/矢量图（images/）
│   ├── standards/                     代码与工程规范
│   │   └── engineering-control/       制定规范时引入的参考材料
│   └── agents/                        派工、评审、工单与协作流程
├── .scratch/                          规划、工单、评审与演练记录（不是临时缓存）
│   ├── platform-v1/                   整体规划：map.md、决策票 issues/、附件 assets/
│   ├── platform-v2/                   Platform v2 三功能协调规格（spec.md）
│   ├── m0-foundation/                 M0：平台底座与运维能力
│   ├── m1-datasets/                   M1：扫描、浏览、检查与导航层写入
│   ├── m1.5-edit-view-classify/       M1.5：编辑、分类、原文件预览与交互改进
│   ├── m2-downloads/                  M2：下载、入库、网络与资源监控
│   ├── m3-robots-collection/          M3：机器人、采集登记与转换血缘
│   ├── m4-tools-conversion/           M4：工具执行、转换与入库
│   ├── m4.5-cleaning/                 M4.5：清洗规则、报告与演练截图
│   ├── m4.6-agibot/                   M4.6：AgiBot 早期接入调研、输出根选择与旧验收证据
│   ├── m4.6-agibot-tool-workflows/    M4.6：Alpha 与 G2 完整受管工作流规格与工单（01–04）
│   ├── m5-live-preview/               M5：连接、实时预览、数据流检查与演练
│   └── ui-style/                      全站布局、样式规则、深色模式与界面重设计
├── src/
│   ├── rdp/                           Python 后端
│   │   ├── api/                       HTTP 接口与请求处理（含 datasets/、storage、storage_sync、models、tools、download_tokens）
│   │   ├── accounts/                  账号、登录、会话与认证
│   │   ├── audit/                     操作日志、登录日志与报错查询
│   │   ├── storage_access/            动态存储根纯 DB 读写、三层动态排除与用户级 ACL 隔离
│   │   ├── models/                    模型架构准入模板、预置规则、审核记录与权重台账领域层
│   │   ├── jobs/                      作业执行、调度及后台长任务
│   │   │   ├── datasets/              单目录导航层扫描、索引、目录体检、data_signature 与大小统计
│   │   │   ├── dataset_browser/       数据集分类统计、多格式/多维筛选与详情查询（含 ACL 过滤）
│   │   │   ├── navwrite/              新建、编辑、改指向、大小同步、轻量快照、单目录离线迁移与失败恢复
│   │   │   ├── storage_sync/          管理员扫描存储盘与两阶段批量动态同步
│   │   │   ├── model_registry/        多版本模型架构准入检测与一级权重目录扫描作业
│   │   │   ├── tool_runner/           纯 CLI 动态工具发现、多卡子进程执行、流式日志与同盘改名入库
│   │   │   ├── robot_connection/      SSH 检查、预览启停与数据流探测
│   │   │   ├── _file_episode.py       LeRobot 3.0 单集视频片段与状态/动作轨迹读取器
│   │   │   ├── _lerobot_inspect.py    零 lerobot 依赖的多版本 LeRobot（0.3.x–0.6.x+）只读检查内核
│   │   │   └── _download_receipt.py   rdp-dl .download_receipt.json 自动血缘回执解析
│   │   ├── collection/                机器人登记、RobotProfile 与预览布局
│   │   ├── robot_side/viz_relay/      部署在机器人侧的只读转发与探测程序
│   │   ├── monitoring/                网络、镜像探测与系统资源监控
│   │   ├── infra/                     时间、配置、数据库与迁移（0001–0026）、HF Token、存储探针与日志
│   │   └── ops/                       运维命令实现（status、drain、rebuild-index、migrate-nav、restore-nav、inspect-lerobot 等）
│   └── web/                           React + TypeScript + antd 前端
│       └── src/                       datasets、models、downloads（rdp-dl）、tools、storage、jobs、collection、monitoring、scheduling、accounts、audit 等
├── profiles/                          按型号维护的机器人事实配置（RobotProfile）
├── tests/                             按功能模块组织的后端测试及假导航层（见 tests/README.md）；前端测试随源码存放
├── scripts/                           安装、升级、一键部署与 systemd 服务模板
├── README.md                          项目能力、最新截图、安装、使用示例与阶段进度
├── Read_First_What're_Files_Meaning?.md  本目录指南
├── AGENTS.md                          Codex 和 Claude 共用的项目规则
├── CLAUDE.md                          Claude 的规划、派工与评审职责
└── GLOSSARY.md                        统一术语表
```

### 阶段目录里的常见文件

各个里程碑目录的文件并不完全相同（例如 M0、M1、M2 有 `spec.md`，M1.5 从 `decisions.md` 和工单起步，界面优化另有 `layout-decisions.md`），常见文件的用途如下：

| 文件或目录 | 含义 |
|---|---|
| `spec.md`、`decisions.md` | 阶段范围、已确认的决定与边界（后续变动需结合工单查看） |
| `issues/` | 具体任务、验收要求、状态、派工与评审记录 |
| `followups.md` | 当时暂未处理的遗留事项（是否已解决需结合后续工单核对） |
| `retro.md` | 阶段复盘与改进记录 |
| `assets/` | 截图、演练脚本、执行报告等附件 |

### `.scratch/` 为什么不能随手清空

`.scratch/` 在本项目中承担**本地工单与留痕系统**的作用，必须保留，不是临时缓存。里面常见的附件命名含义：

- `raw/`：原始采集输出；
- `prompt-*.md` / `out-*.md`：派工提示与执行输出；
- `*-drill.sh`、`*-drill.mjs`、`drill/`：演练脚本与演练记录；
- `violation_probe*`、`mutation_probe*`：用于验证工程规则或测试能否拦住问题的探针材料。

### M5 实时预览与截图速查

- M5 操作流程见[使用手册](docs/manual/使用手册.md)第 11 章，离线组件安装与排错见[运维手册](docs/manual/运维手册.md) 8.3 与 11.10。
- Lichtblick 当前安装目录版本为 `1.30.0-rdp1`；「检查连接」只查前三层，「开启预览」在启动转发后再做数据流探测，探测失败**不会**自动停掉转发程序。
- 全部最新界面截图集中在 [README 系统截图与终端示例](README.md#系统截图与终端示例)，每张图都标明了采集日期与版本。

---

## 千万别混淆的两类数据文件

平台里的数据文件分为「导航层」和「真实数据」两层，边界非常清晰：

- **导航层登记文件**：每套数据集位于 `<nav_root>/数据集/<数据集名>/`，包含软链接以及 `数据集信息.json`、`原始路径.json`、`子任务.json`、`来源.json`（另设 `工具/` 与 `已移除/`，旧 `按任务/` 与 `按格式/` 双目录已退役）。它们记录数据集的分类、数据块格式和来历。人工修改走预览与写入保护；平台自动同步大小无需人工确认，同样受写锁、写入日志和变更记录保护。
- **数据盘上的原始文件**：例如 `meta/info.json`、Parquet、视频、MCAP 和压缩包。平台查看器与 Episode 回放一律只读，绝不会因为你在网页上修改说明而改动原始文件。

### 几个容易搞混的细节

- **分类、格式与筛选**：详情抽屉点「编辑」只改 `数据集信息.json`（标题、可编辑的 14 项说明、型号/FPS/数据来源/场景/任务和子任务记事本）。场景、任务、机型、FPS、来源直接读取 `数据集信息.json` 顶层字段，不解析 14 项说明文字；数据格式则从 `原始路径.json` 的 `sources[]` 动态汇总（一套数据可同时包含多种格式）。原始 `meta/info.json` 里的型号与 FPS 仅作目录体检比对参考。
- **来源与采集信息**：`来源.json` 第 2 版只存数据集身份与转换血缘，不再存用于筛选的数据来源；采集信息写在 `数据集信息.json` 顶层的 `collection` 里，**采集任务本身就是一个数据集**，不再另设任务编号。「回填数据集信息」入口、接口和作业类型已完成历史使命并移除（历史记录保留），FPS 与数据来源改由详情页编辑维护。
- **大小统计与记事本**：第 4 项大小不能手填。完整统计完成后，平台会自动把大小、口径和日期同步到第 4 项（字节数未变就不写，统计不完整时保留旧值）；大小按 1000 进制显示，达到 1 TB 才同时显示 GB/TB。子任务记事本保存在 `subtask_notes` 中，不动旧的 `子任务.json`，也不参与任务搜索。
- **写入安全（无用户撤回）**：用户侧一键撤回功能已经移除，改错直接重新编辑或改指向即可；但写入中途失败或断电后的自动回滚与恢复机制照常有效。运行状态目录下的 `nav-journal/`（未完成写入的恢复日志）和 `nav-changes/`（历史变更记录）**不能当缓存删除**。
- **「目录体检」和「统计大小」不是一回事**：目录体检的「排查」只读核对登记目录和原数据；以前每 10 分钟一次的自动扫描已取消，现保留启动全量扫描、写入后局部刷新和手动排查。大小统计已改为入库或有效变动后增量触发及按需手动提交（不再每晚 03:00 全量扫 NAS），统计完仍会自动触发写回第 4 项的独立同步作业。

---

## 配置、检查与本地生成文件

| 文件或目录 | 用途 |
|---|---|
| `pyproject.toml`、`uv.lock` | Python 项目配置、依赖及锁定版本 |
| `src/web/package.json`、`src/web/pnpm-lock.yaml` | 前端依赖及锁定版本 |
| `Makefile` | 全量检查 `make check`、增量检查 `make check-changed`、本地热更新 `make dev`，以及格式化和接口类型生成命令 |
| `.githooks/` | Git 提交前钩子：纯规划文档提交跳过；符合范围的源码改动跑 `make check-changed`；README、合并及其他改动跑全量 `make check` |
| `.gitignore` | 不纳入版本管理的本地忽略规则 |
| `.git/` | Git 版本历史与分支信息 |
| `.venv/`、`src/web/node_modules/` | 本机安装的后端、前端依赖 |
| `.pytest_cache/`、`.ruff_cache/`、`__pycache__/` | 测试、静态检查与 Python 运行缓存 |

运行期的数据库、日志和配置一般都放在源码仓库外面：
- **默认安装（`setup.sh`）**：配置 `~/.config/rdp/`，状态与日志 `~/.local/share/rdp/`，部署目录 `~/.local/opt/rdp/`。
- **本机当前单实例（`8601`）**：配置 `~/.config/rdp-8601/`，状态与日志 `~/.local/share/rdp-8601/`，部署目录 `~/.local/opt/rdp-8601/`。

具体路径以实际配置和[运维手册](docs/manual/运维手册.md)为准。

---

## 动手开发或评审之前

先读 [AGENTS.md](AGENTS.md) 和[代码规范](docs/standards/CODING_STANDARDS.md)，再读对应工单及其引用材料。函数级契约直接写在代码 docstring 中；本文档只负责帮你找到入口，不替代项目硬性规则。
