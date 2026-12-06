# Triage 标签

> **用途**：定义本仓库本地 tracker 使用的标准状态字符串，统一写入工单顶部的 `Status:` 行。

## Triage 角色映射

各 skill 共用 5 个标准 triage 角色，本表将其映射为本仓库实际使用的 `Status:` 字符串：

| `mattpocock/skills` 中的角色 | 本仓库使用的字符串 | 含义 |
|---|---|---|
| `needs-triage` | `needs-triage` | 等负责人评估 |
| `needs-info` | `needs-info` | 等提出人补充信息 |
| `ready-for-agent` | `ready-for-agent` | 已完整说明，可交给 AFK agent 执行 |
| `ready-for-human` | `ready-for-human` | 需要人工实现 |
| `wontfix` | `wontfix` | 不处理 |

当 skill 提及某个角色时（例如 `apply the AFK-ready triage label`），一律填写上表中对应的字符串。

---

## 派工之后的状态

实现工单进入派工流程后，`Status:` 行改用以下 4 个字符串，完整流转规则见 `docs/agents/codex-workflow.md` 6.4：

| 字符串 | 含义 |
|---|---|
| `in-progress` | 执行线处理中：派工、等待 Codex 返回、执行评审 |
| `in-review` | 等待负责人拍板：骨架关卡「通过」或最终「合并」 |
| `changes-requested` | 评审未通过，修复清单已整理完成，准备发起修复轮 |
| `done` | 已合并到 `main` |

> 注：走图的决策票不使用上述状态，仍沿用 `open`、`claimed`、`resolved`（见 `docs/agents/issue-tracker.md`）。
