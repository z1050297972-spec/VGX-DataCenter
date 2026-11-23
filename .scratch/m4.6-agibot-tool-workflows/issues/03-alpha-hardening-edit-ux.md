# 03 — Alpha 真实数据适配、TB 级性能优化、任务勾选、区间编辑与前端体验

Status: done
Type: implementation
Blocked by: [01 Alpha 完整受管工作流](01-alpha-full-workflow.md)（已合并 `278972c`）
Spec: [M4.6 AgiBot 两工具完整工作流](../spec.md)（按负责人 2026-11-22 明确授权扩展：开放区间编辑、可选任务勾选默认全量、统一前端体验）

## 背景与问题

只读核查真实生产库 `~/.local/share/rdp/rdp.sqlite3` 与 `/mnt/dataset2/agibot_world_alpha`（`dataset-31`，36 个任务 / 8.98 TB）后发现，工单 01 的核心闭环在真实数据上存在 4 类阻断和 3 项已获负责人批准的功能/体验扩展：

1. **真实 `dataset-31` 登记形态不兼容**：
   - `task_info` 只登记在 `dataset_links`（`entry_path = dataset.canonical_entry_path`，`name = 'task_info'`），不在 `dataset_sources`。
   - `proprio_stats/327` 在 `dataset_sources` 中 `format = 'hdf5'`（当前 `_identity.scope` 仅接收 `agibot_native`/`archives`）。
   - `parameters/*.tar`（7 个归档）不是 `agibot2lerobot` 消费的输入（当前 `_identity.bindings` 直接报 `ValueError`）。
   - `observations/362` 同时登记了目录 `observations/362`（`agibot_native`）及其内部 34 个 `.tar`（`archives`），共 167 处父子包含关系（当前 `_identity.bindings` 误报“登记数据块投影重叠”）。
2. **TB 级性能瓶颈**：
   - `_identity.manifest()` 对 8.98 TB 源盘 + ~5 TB 暂存反复全字节 SHA-256；`adapter.py:discover_tasks()` 遍历全部 753 万文件；`adapter.py:prepare_task()` 对多 GB `.tar` 与解压成员在 Python 中逐字节双遍 SHA-256；`adapter.py:_options()` 硬编码 `workers=1` 且每次 `plan/convert/verify` 重复扫描 48 GB `proprio_stats/*.tar` 索引。
3. **可选任务范围（默认全量）**（负责人已批准）：
   - 保持默认全量（`task_ids` 省略或 `None` = 全部任务，完全兼容既有测试）；支持在预览前按已登记任务勾选子集（例如先单跑 `327` 或 `360` 验证全链路落盘 NAS）。
   - Web 仅从 SQLite `dataset_sources` 投影可选任务清单，严禁触碰存储根文件系统。
4. **安全开放区间编辑**（负责人已批准）：
   - 预览冻结后、确认前，允许用户对可执行任务下任意原集编辑裁帧闭区间（切换 `cut`/保留、调整 `[first, last]`、删除或新增裁切区间）。
   - 编辑通过受管 worker 作业提交：重验当前 `report_sha256` 与源/工具/规则快照、校验端点/非重叠/最少保留帧 `min_episode_frames`、在沙箱内调用原生 `trim.remap_action_config` 与 `load_raw_timestamps_ns` 重算动作区间、精确源纳秒时间、`kept_indices`、`index_from` 与 `total_frames`，并原子重冻结生成新的 `report_sha256`；已确认报告禁止编辑。
5. **前端体验修复**（负责人已批准）：
   - 挂载/重开抽屉时从服务端自动恢复最近预览/编辑/确认/执行作业状态（刷新页面不丢失进行中的长作业）。
   - 任务勾选器（默认全量，可切勾选并搜索）、进度条与顶部任务状态汇总栏。
   - 保留原帧压缩展示为紧凑区间（如 `106–180（共 75 帧）`），源时间同时展示可读秒数与原始 `ns`；默认折叠原集详情并提供“仅看有裁剪/有问题”筛选。
   - 原集内提供交互式区间编辑器，含未保存提示、保存并重新冻结按钮、重置按钮；未保存前禁确认。

## 文件范围

- 只改 `src/rdp/jobs/agibot_workflow/*`、`src/rdp/jobs/agibot_alpha/*`、`src/rdp/api/agibot_workflow.py`、`src/web/src/cleaning/AgibotWorkflow.tsx`、`src/web/src/cleaning/AgibotWorkflow.test.tsx`、`src/web/src/api/openapi.json`、`src/web/src/api/schema.d.ts` 与 Alpha 测试文件。
- 严禁修改 `src/rdp/jobs/agibot_g2/*`、`src/rdp/api/agibot_g2.py`、`src/web/src/cleaning/G2Workflow*`、`src/web/src/datasets/Conversion.tsx`、`src/rdp/ops/runtime.py` 及任何受保护文件。
- 严禁写入 `/mnt/dataset1`、`/mnt/dataset2`、`/mnt/datasets`、`/mnt/nas_platform`、`/mnt/datasets/工具/`。

## 验收要求

1. 既有 A1–A12 全部测试继续通过（0 跳过），并新增覆盖：
   - 模拟真实 `dataset-31` 形态（`dataset_links/task_info` + `hdf5` `proprio_stats` + `parameters/*.tar` 忽略 + `observations/362` 目录与子 `.tar` 共存去重）端到端测试。
   - 分级清单哈希（小文件/配置/计划/元数据全 SHA-256 仍拦截 A8 等长同时间篡改；大文件走 `(size, mtime_ns)`）与 tar 索引复用测试。
   - 可选 `task_ids` 预览/确认/执行仅处理所选任务且保持 `conflict-id` 全局消歧，同时保持 `robot_model`/`source_ids`/`intervals` 等非法字段在预览接口仍被拒绝。
   - 区间编辑端到端测试：编辑区间 → 服务端校验并生成新 `report_sha256` → 旧摘要被拒绝 → 用新摘要确认并经真实只读 `agibot2lerobot` 转换与逐帧校验，产出精确匹配编辑后的 `kept_indices`；越界/低于最少保留帧/抹掉动作区间/编辑已确认报告均被明确拒绝。
   - 前端 Vitest 覆盖：刷新状态恢复、任务勾选、区间编辑保存前禁确认与保存后以新摘要确认、紧凑帧区间与可读秒数展示。
2. `TMPDIR=/tmp make api-types` 与全量 `TMPDIR=/tmp make check` 12/12 全绿。

## Comments

- 2026-11-22（验收通过并合并至 `main`）：由 Codex `gpt-6.2-astra`（`high`）在独立 worktree 实现（提交 `7fed4b2`，已 `--no-ff` 合并至 `main` → **`b320ee7`**）。监理独立核验全部通过：(1) 17 个改动文件严守 Alpha 范围、0 受保护/跨模块改动、`/mnt/datasets/工具/agibot2lerobot` 0 新增 `__pycache__`/`.pyc`；(2) 只读直连生产 `~/.local/share/rdp/rdp.sqlite3` 实测 `dataset-31` 全量解析 `206 sources / 39 bindings`（含 `task_info`、`proprio_stats/327`、排除 `parameters`、去重 `observations/362`），`task 374` 清单耗时仅 `0.32s`，`read_alpha_tasks` 正确投影 36 个任务及中文任务名；(3) 监理独立跑 `41 passed, 0 skipped`（`test_agibot_alpha_workflow.py` + `test_agibot_alpha_edits.py`）+ Vitest `4 passed, 0 skipped`，Codex 全量 `TMPDIR=/tmp make check` 12/12 通过（`3214 passed`、`53 文件 / 455 passed`）。
