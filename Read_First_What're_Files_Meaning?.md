# Read First：项目目录与阅读指南

> 更新于 2026-12-05；初版日期为 2026-10-23。本文帮助第一次接触项目的人找到文件。功能、安装和使用示例见 [README](README.md)，具体进度以各工单的 `Status:` 和合并记录为准。

**docs 看说明，.scratch 看任务和进度，src 看程序，tests 看测试。** 不必一次读完所有文档；先确定你要解决的问题，再找对应入口。AI 开发节奏很快，但每项需求、实现与检查仍应有可追溯的记录。

## 先找你需要的入口

| 你想了解什么 | 去哪里找 |
|---|---|
| 项目能做什么、怎么安装和运行？ | [README](README.md) |
| 不知道某类文档放在哪里？ | [文档地图](docs/README.md) |
| 最开始提出了什么需求，运行环境有哪些变化？ | [需求与环境事实](docs/brief/)；同类事实冲突时以较新的更新为准 |
| 调研过哪些方案，有什么依据？ | [技术调研](docs/research/) |
| 整体规划中已经决定什么，还有什么没定？ | [平台规划总览](.scratch/platform-v1/map.md)与[决策票](.scratch/platform-v1/issues/) |
| 最终的重要架构决定是什么？ | [ADR](docs/adr/) |
| 某个阶段具体完成了哪些任务？ | 对应阶段的 `issues/`，看工单的 `Status:`、范围和 `Comments` |
| 页面怎么用，怎样安装、升级和排查问题？ | [使用手册](docs/manual/使用手册.md)、[运维手册](docs/manual/运维手册.md) |
| 导航层的目录、软链接和 JSON 是什么含义？ | [导航层手册](docs/manual/导航层手册.md) |
| 平台整体架构、7 大模块划分与全链路数据流是什么？ | [架构与数据流手册](docs/manual/架构与数据流手册.md)（含全景与各模块三合一矢量图及传输载荷说明） |
| 后端 HTTP API 的请求方式、权限、参数与错误格式？ | [API 参考手册](docs/manual/API参考手册.md)（基于 [openapi.json](src/web/src/api/openapi.json) 自动核对） |
| 某个术语是什么意思？ | [术语表](GLOSSARY.md) |

## 当前阶段

以下是截至 2026-12-05 核对的主线快照，不代表每个安装实例已经升级。原 `rdp-tools-optimization` 已收口更名为唯一平台主分支 **`main`**（统一纯 CLI 动态清单工具接口 + Platform v2 + 开源下载方案 A，本机单实例运行于 `8601` 端口）；仓库另维护独立孤儿分支 **`tool-ensemble`** 存放自研外部工具源码（互不合并）。详见 [0021 需求基线](docs/brief/0021-三项新功能需求与架构协调基线.md)、[0022 Platform v2 交付基线](docs/brief/0022-环境事实更新-Platform-v2三功能交付.md) 与 [0023 主分支收口与方案 A 下载基线](docs/brief/0023-环境事实更新-主分支收口与方案A开源下载.md)。

| 阶段 | 内容和进度 |
|---|---|
| M0 | 基础平台；01–11、13、14 号工单完成。第 12 张本地备份与恢复尚未开工 |
| M1 | 数据集扫描、浏览、检查和受控导航层写入；10 张工单完成 |
| M1.5 | 查看与编辑、统一筛选、多场景、手动排查、分类值管理和大小同步；01–19 共 19 张工单完成并合并 |
| M2 → 开源下载方案 A | 2026-12-05 退役旧版内置 `aria2c` 重型引擎，切换为零依赖 `rdp-dl` 终端工作台（`/downloads`）、一键纯 CLI 后台执行与 `.download_receipt.json` 自动溯源；保留网络/镜像/资源监控 |
| 界面优化 | 第 01–09 张全部合并：浅色「暖色有机」主题（顶部 `VGX / DATA` + 底部珊瑚红悬浮胶囊主菜单）、深色跟随系统、9 宫格首页工作台与双布局数据集浏览 |
| M3 | 机器人、采集词表、数据集采集信息和人工转换关系；第 01–06 张完成 |
| M4–M4.7 → 极简工具接口 | 主线按 ADR 0012 / ADR 0013 统一为 `rdp-tool.toml` / `_manifests/*.toml` 动态清单与纯 CLI 流式执行（5 份样例清单：`agibot2026`、`agibot2lerobot`、`egopro2lerobot`、`mcap2lerobot`、`rdp-dl`）；旧版 `pika2lerobot` 已于 2026-12-02 移除，Pika 改用系统终端命令 `pika`（`pika-studio`） |
| Platform v2 | 动态存储根热管理与用户级 ACL 彻底隔离（ADR 0014）、管理员一键扫描存储根与两阶段动态同步（ADR 0015）、多版本模型架构准入检测与 NAS 权重仓库 `/models`（ADR 0016）；M0–M3 已完成交付，迁移头 `0023_platform_v2_foundation` |
| M5 | R1 Lite 连接与预览；第 01–04、06、08–12 张完成，数据流检查待真机实测，AutoLife 待接入 |
| M6 | 采集录制；规划中 |

M1.5 的 12–18 号工单涉及：场景多选、长子任务保存、手动排查、五个筛选统一读取数据集信息、批量移除场景/任务值、统计大小写回第 4 项，以及去掉用户撤回功能；第 19 张移除了已经完成上线使命的回填入口。查看当前行为时，以后续工单、ADR 修订和更新后的手册为准；最早的 `decisions.md`、阶段 spec 和旧工单保留历史方案，不能单独当作现行说明。

**合并、推送和部署是三个步骤。** `scripts/setup.sh` 默认部署目录为 `~/.local/opt/rdp`（`8600` 端口），本机当前实际运行单实例为 `~/.local/opt/rdp-8601`（`8601` 端口）；只有在管理员执行 `scripts/upgrade.sh` 后运行中的服务才会跟进本地 `main`，推送或拉取 GitHub 源码不会自动升级服务。实时版本以 Git 引用与部署校验为准。

## 目录怎么读

```text
robot-data-platform/
├── docs/                       项目的说明书
│   ├── README.md               文档地图与文件归属
│   ├── brief/                  原始需求、环境事实和追加更新（0001–0023）
│   ├── adr/                    重要架构决定及理由（0001–0016）
│   ├── tools/examples/         极简纯 CLI 工具参考清单（agibot2026 / agibot2lerobot / egopro2lerobot / mcap2lerobot / rdp-dl）
│   ├── research/               技术调研结果和依据
│   ├── manual/                 使用、运维、导航层、API 参考、架构与数据流手册及界面截图/三合一矢量图（images/）
│   ├── standards/              代码和工程规范
│   │   └── engineering-control/  制定规范时使用的参考材料
│   └── agents/                 派工、评审、工单和协作流程
├── .scratch/                   规划、工单、评审及演练记录
│   ├── platform-v1/            整体规划：map.md、决策票 issues/、附件 assets/
│   ├── platform-v2/            Platform v2 三功能协调规格（spec.md）
│   ├── m0-foundation/          M0：平台底座和运维能力
│   ├── m1-datasets/            M1：扫描、浏览、检查和导航层写入
│   ├── m1.5-edit-view-classify/  M1.5：编辑、分类、原文件预览和交互改进
│   ├── m2-downloads/           M2：下载、入库、网络与资源监控
│   ├── m3-robots-collection/    M3：机器人、采集登记和转换关系
│   ├── m4-tools-conversion/    M4：工具执行、转换与入库
│   ├── m4.5-cleaning/          M4.5：清洗规则、报告、演练截图
│   ├── m4.6-agibot/            M4.6：AgiBot 早期接入调研、输出根选择与旧验收证据
│   ├── m4.6-agibot-tool-workflows/  M4.6：Alpha 与 G2 完整受管工作流规格与工单（01–04）
│   ├── m5-live-preview/        M5：连接、实时预览、数据流检查与演练
│   └── ui-style/               全站布局、样式规则、深色模式和 Studio 重设计
├── src/
│   ├── rdp/                    Python 后端
│   │   ├── api/                HTTP 接口与请求处理（含 datasets/、storage、storage_sync、models、tools、download_tokens）
│   │   ├── accounts/           账号、登录、会话与认证
│   │   ├── audit/              操作日志、登录日志和报错查询
│   │   ├── storage_access/     动态存储根纯 DB 读写、三层动态排除与用户级 ACL 彻底隔离
│   │   ├── models/             模型架构准入模板、预置规则、审核记录与权重台账领域层
│   │   ├── jobs/               作业执行、调度及后台长任务
│   │   │   ├── datasets/       导航层扫描、索引、一致性检查、data_signature 与大小统计
│   │   │   ├── dataset_browser/  数据集浏览、树和筛选（含 ACL 过滤）
│   │   │   ├── navwrite/       新建、编辑、改指向、大小同步、轻量快照与失败恢复
│   │   │   ├── storage_sync/   管理员一键扫描存储根与两阶段批量动态同步
│   │   │   ├── model_registry/ 多版本模型架构准入检测与放法 1 一级权重扫描作业
│   │   │   ├── tool_runner/    纯 CLI 动态工具发现、受控子进程执行、流式日志与整包 O(1) 入库
│   │   │   ├── robot_connection/  SSH 检查、预览启停与数据流探测
│   │   │   ├── _lerobot_inspect.py  零 lerobot 依赖的多版本 LeRobot（0.3.x–0.6.x+）只读检查内核
│   │   │   └── _download_receipt.py  rdp-dl .download_receipt.json 自动血缘回执解析
│   │   ├── collection/         机器人登记、RobotProfile 和预览布局
│   │   ├── robot_side/viz_relay/  机器人侧只读转发与探测程序
│   │   ├── monitoring/         网络、镜像探测与系统资源监控
│   │   ├── infra/              时间、配置、数据库与迁移（含 _platform_v2_ddl.py）、HF Token、存储探针与日志
│   │   └── ops/                运维命令实现（含 status 摘要、drain、rebuild-index、restore-nav）
│   └── web/                    React + TypeScript + antd 前端
│       └── src/                datasets、models、downloads（rdp-dl）、tools、storage、jobs、collection、monitoring、scheduling、accounts、audit 等
├── profiles/                   按型号维护的机器人事实配置
├── tests/                      按功能模块组织的后端测试及假导航层（见 tests/README.md）；前端测试随前端源码存放
├── scripts/                    安装、升级、一键部署和 systemd 服务模板
├── README.md                   项目能力、最新截图、安装、使用示例和阶段进度
├── Read_First_What're_Files_Meaning?.md  本目录指南
├── AGENTS.md                   Codex 和 Claude 共用的项目规则
├── CLAUDE.md                   Claude 的规划、派工和评审职责
└── GLOSSARY.md                 统一术语
```

M5 的使用步骤见[使用手册](docs/manual/使用手册.md)第 11 章，离线组件安装及排查见[运维手册](docs/manual/运维手册.md)8.3、11.10。Lichtblick 当前安装目录版本为 `1.30.0-rdp1`；“检查连接”做前三层，“开启预览”启动后再做数据流检查，失败并不自动停止转发程序。系统截图集中在 [README](README.md#系统截图与终端示例)，均标注采集日期与版本。

阶段目录并非都具有完全相同的文件。M0、M1、M2 有 `spec.md`；M1.5 从 `decisions.md` 和各张工单开始；界面优化另有 `layout-decisions.md`。常见文件的用途如下：

| 文件或目录 | 含义 |
|---|---|
| `spec.md`、`decisions.md` | 阶段范围、已确认决定与边界；后续变化还要查看工单 |
| `issues/` | 具体任务、验收要求、状态、派工与评审记录 |
| `followups.md` | 暂未处理的遗留事项；是否已解决需结合后续工单核对 |
| `retro.md` | 阶段复盘和改进记录 |
| `assets/` | 截图、演练脚本、执行报告等附件 |

`.scratch/` 在本项目中承担工单系统的作用，需要保留。它不是可以随手清空的临时缓存。附件中的 `raw/` 是原始采集输出，`prompt-*.md` 是派工提示，`out-*.md` 是执行结果，`*-drill.sh`、`*-drill.mjs` 和 `drill/` 是演练材料；`violation_probe*`、`mutation_probe*` 用来验证规则或测试能否拦住问题。

## 不要混淆的两类数据文件

- **导航层文件**：目录、软链接以及 `数据集信息.json`、`原始路径.json`、`子任务.json`、`来源.json` 等，表达数据集组织和来历。人工修改走预览、确认和写入流程；平台自动的大小同步无需人工确认，同样遵循写锁、日志和变更记录规则。
- **数据盘上的原始文件**：例如 `meta/info.json`、Parquet、视频、MCAP 和压缩包。平台查看器只读，不因为修改页面里的说明而改写这些文件。

当前详情页的“编辑”只修改 `数据集信息.json`：标题、可编辑的 14 项说明、型号/FPS/数据来源/场景/任务和子任务记事本。五个筛选读取顶层 `robot_model`、`fps`、`data_origin`、`scene`、`tasks`，不解析说明文字；场景和任务均为多选。原始 `meta/info.json` 的型号/FPS 用于比对参考，现行维护入口是详情编辑。

`来源.json` 第 2 版保存数据集身份与转换血缘，不再保存用于筛选的数据来源。采集信息使用 `数据集信息.json` 顶层的 `collection`；采集任务就是数据集，不再单设任务编号。“回填数据集信息”入口、接口和作业类型已移除，历史记录保留；FPS 和数据来源通过详情编辑维护。

第 4 项大小不可手填：完整统计后，平台自动同步大小、口径和日期，新旧字节数相同就不写；统计不完整时保留旧文字。大小按 1000 进制，达到 1 TB 才同时展示 GB/TB。记事本保存为 `subtask_notes`，不改旧 `子任务.json`，也不参与任务搜索。

**用户撤回功能已移除。** 成功的修改需要通过重新编辑或改指向纠正；写入中途失败、断电后的自动回滚和恢复照常保留。`nav-journal/` 保存未完成写入的恢复信息，`nav-changes/` 保存改动历史，两者都在运行状态目录下，不能当缓存删除。

**排查与大小统计不同。** 一致性面板的“排查”只读核对导航层和原数据；每 10 分钟的自动扫描已取消，启动全量扫描、写入后的局部刷新和手动检查仍在。大小统计已优化为入库或有效变动后增量触发及按需手动提交（不再每晚 03:00 全量遍历 NAS），完成后仍会触发写导航层第 4 项的独立同步作业。

## 配置、检查与本地生成内容

| 文件或目录 | 用途 |
|---|---|
| `pyproject.toml`、`uv.lock` | Python 项目配置、依赖与锁定版本 |
| `src/web/package.json`、`src/web/pnpm-lock.yaml` | 前端依赖与锁定版本 |
| `Makefile` | 全量入口 `make check`、开发增量入口 `make check-changed`、本地热更新 `make dev`，以及格式化和接口类型生成命令 |
| `.githooks/` | 提交检查；纯规划文件可跳过，符合范围的源码改动跑 `make check-changed`，README、合并及其他改动跑 `make check` |
| `.gitignore` | 不纳入版本管理的本地文件规则 |
| `.git/` | 由 Git 管理的历史和分支信息 |
| `.venv/`、`src/web/node_modules/` | 本机安装的后端、前端依赖 |
| `.pytest_cache/`、`.ruff_cache/`、`__pycache__/` | 测试、检查及 Python 运行缓存 |

运行时的数据库、日志和配置通常放在源码仓库之外：默认安装配置在 `~/.config/rdp/`，状态和日志在 `~/.local/share/rdp/`，部署目录在 `~/.local/opt/rdp/`（本机当前单实例部署位于 `~/.local/opt/rdp-8601/`、`~/.config/rdp-8601/` 与 `~/.local/share/rdp-8601/`）。具体以安装配置和[运维手册](docs/manual/运维手册.md)为准。

开始实现或评审前，先读 [AGENTS.md](AGENTS.md) 和[代码规范](docs/standards/CODING_STANDARDS.md)，再读对应工单及其引用。函数级契约写在代码 docstring 中；本文件只提供阅读入口，不替代项目规则。
