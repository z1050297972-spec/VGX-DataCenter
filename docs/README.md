# 文档地图

本仓库的所有计划文档都按下面的分类存放。新文档先确定属于哪一类，再放到对应位置。不要另起目录。

## 分类

| 类别 | 位置 | 由谁产生 | 何时写 | 生命周期 |
|---|---|---|---|---|
| 输入 | `docs/brief/NNNN-*.md` | 负责人 + Claude | 需求或环境发生变化时 | 只追加，不改写 |
| 过程 | `.scratch/platform-v1/`（`map.md` + `issues/NN-*.md` 决策票） | `/wayfinder` | 开图、走图时 | 地图走完后冻结 |
| 决策结果·术语 | `GLOSSARY.md`（仓库根目录） | domain-modeling | 某个术语定下来时立即写 | 长期有效 |
| 决策结果·难以逆转的选择 | `docs/adr/NNNN-*.md` | domain-modeling | 同时满足"难以逆转、事后看会意外、经过真实权衡"三条时 | 长期有效；被推翻时新写一份 ADR 取代旧的 |
| 调研 | `docs/research/<主题>.md` | `/research` | research 决策票完成时 | 长期参考；每条结论附出处 |
| 构建计划 | `.scratch/m<N>-<名>/`（`spec.md` + `issues/NN-*.md` 实现工单） | `/to-spec`、`/to-tickets` | 每个里程碑开始时 | 里程碑完成后关闭 |
| 函数级文档 | 代码里的 docstring（不另写 md） | 实现阶段 | 写函数契约骨架时 | 和代码同步修改 |
| API 文档 | 机器契约由 FastAPI 自动导出至 `src/web/src/api/openapi.json`；可读索引见 [API 参考手册](manual/API参考手册.md) | 实现阶段 | 随代码 | 和代码同步 |
| 手册 | `docs/manual/<名>.md`：导航层手册、使用手册、运维手册、[API 参考手册](manual/API参考手册.md)、[架构与数据流手册](manual/架构与数据流手册.md)（含 `images/architecture/` 三合一矢量图） | Claude | 随里程碑与接口/架构演进更新 | 长期有效，随功能更新 |
| 规范 | `docs/standards/`、`AGENTS.md`、自动检查 | 负责人、`/retro` | 每次复盘后 | 持续演进 |
| 协作配置 | `docs/agents/` | `/setup-matt-pocock-skills`、Claude | 一次性写好，按需更新 | 持续演进 |
| 派工与评审记录 | 对应工单文件末尾的 `## Comments` | Claude | 每次派工或评审后 | 跟随工单 |

## 命名

- `brief/` 和 `adr/` 下的文件用四位序号加中文短名，例如 `0004-NAS接入后的存储变化.md`。
- `manual/` 下的文件只用中文名，不加序号，例如 `导航层手册.md`。
- 工单和决策票用两位序号加英文 slug，例如 `03-plan-link.md`，遵循本地 tracker 的约定（`docs/agents/issue-tracker.md`）。
- 一个里程碑对应一个目录：`.scratch/m0-foundation/`、`.scratch/m1-datasets/`……

## 文件归属

- **Codex**：只修改 `src/`、`tests/`。`pyproject.toml` 和 `Makefile` 只有在工单明确允许时才能改。
- **Claude**：负责 `.scratch/`、`docs/`、`GLOSSARY.md`、`AGENTS.md`、`CLAUDE.md`。
- 进度不另存看板，需要时扫描各工单的 `Status:` 行现场生成。

发布、接手续做或核对“是否上线”时，先读[工作区与双远端发布流程](brief/0015-环境事实更新-工作区与双远端发布.md)、[2026-11-30 双分支同步与导航简化](brief/0019-环境事实更新-双分支同步与导航简化.md)、[2026-12-02 工具库整理与 Pika 停用](brief/0020-环境事实更新-工具库整理与Pika停用.md)、[0021 三项新功能需求与架构协调基线](brief/0021-三项新功能需求与架构协调基线.md)、[0022 Platform v2 三功能交付基线](brief/0022-环境事实更新-Platform-v2三功能交付.md)和[0023 主分支收口与方案 A 开源下载基线](brief/0023-环境事实更新-主分支收口与方案A开源下载.md)，再核对实时 Git、服务和登记状态。对应已转正架构决策见 [ADR 0014](adr/0014-动态存储根与用户级彻底隔离.md)、[ADR 0015](adr/0015-存储根一键扫描与批量动态同步.md) 与 [ADR 0016](adr/0016-多版本模型架构准入检测与权重仓库.md)。[0016](brief/0016-环境事实更新-AgiBot工具与部署.md)、[0017](brief/0017-环境事实更新-AgiBot完整工作流与松灵Pika接入.md)、[0018](brief/0018-环境事实更新-运行时防御简化与全链路流程提速.md)保留为各自日期的历史记录，不代表当前部署。

**`main` 为当前唯一平台主分支（由原 `rdp-tools-optimization` 于 2026-12-05 收口更名，本机单实例部署运行于本地 `8601` 端口，数据库迁移头版本 `0023_platform_v2_foundation`）；仓库另维护独立孤儿分支 `tool-ensemble` 专门存放非实验自研外部工具源码与清单（与 `main` 互不合并）。** MCAP、Alpha、G2、光轮 EgoSuite（`egopro2lerobot`）、开源下载（`rdp-dl`）及 `tool-ensemble` 自研工具均通过 ADR 0012 / ADR 0013 动态清单接入，用法见[使用手册第 12 章](manual/使用手册.md#12-工具库与外部工具运行)、[第 14 章](manual/使用手册.md#14-开源下载rdp-dl-终端工作台)及[工具清单示例](tools/examples/)（旧版 Pika 工具已于 2026-12-02 停用，改用系统终端命令 `pika`；旧版内置 `aria2c` 下载引擎已于 2026-12-05 退役，改用独立 `rdp-dl` CLI 与 `/downloads` 终端工作台）；机器人实时预览见[使用手册第 11 章](manual/使用手册.md#11-机器人连接与实时预览)；存储根热管理与权限隔离、一键扫描同步及模型架构准入与权重仓库见[使用手册 4.5](manual/使用手册.md#45-一键扫描存储根与两阶段动态同步管理员)、[第 6 章](manual/使用手册.md#6-存储根与访问权限隔离)与[第 13 章](manual/使用手册.md#13-模型与权重)。导航读写的当前规则见[导航层手册第 5 节](manual/导航层手册.md#5-平台怎么读这些文件)和[第 9 节](manual/导航层手册.md#9-平台怎么写导航层)；后端测试分布见[测试目录说明](../tests/README.md)。

## 现在从哪里读起

1. `brief/0001-初始需求.md`：负责人的原话和已确认的约束
2. `brief/0002-环境事实.md`：F1–F10；后续的 `000N-环境事实更新-*` 会更正或补充它，冲突时以新的为准
3. `brief/0003-初步建议与开图草案.md`：技能路线（第二节）、数据集板块（第四节）、协作分工（第八节）、开图草案（第九节）
4. `standards/engineering-control/`：从 mcap2lerobot 原样复制过来的工程规范，作为种子；`CODING_STANDARDS.md` 将从它派生
