# 04 — G2 真实数据适配、TB 级性能优化、任务勾选、区间编辑与前端体验

Status: done
Type: implementation
Blocked by: [02 G2 完整受管工作流](02-g2-full-workflow.md)（已合并 `5853408`）
Spec: [M4.6 AgiBot 两工具完整工作流](../spec.md)（按负责人 2026-11-22 明确授权扩展：开放区间编辑、可选任务勾选默认全量、统一前端体验）

## 背景与问题

只读核查真实生产库 `~/.local/share/rdp/rdp.sqlite3` 与 `/mnt/dataset1/agibot_world_2026`（`dataset-30`，37 个真机 `task_*` + 6 个 `simulation` / 13.2 TB / 407 行 `dataset_sources`）后发现，工单 02 在真实数据上存在 4 类阻断和 3 项已获负责人批准的功能/体验扩展：

1. **真实 `dataset-30` 登记形态不兼容**：
   - 分卷归档（如 `videos.tar.gz.000` .. `.006`）与 `.aria2`（如 `task_6767/1648454_1698836.tar.gz.aria2`）在 `dataset_sources` 中是逐文件独立的 `SourceRow`。按单行调用 `inventory(source)` 会拆散分卷并漏判同目录 `.aria2`。需在已登记文件源集合内按父目录分组（绝不扫描未登记邻居文件），完整保留所有成员 `source_id`。
   - `simulation/<task_name>/g2_swift_picker/{lite,lite_depth_patch}` 路径无 `task_<ID>` 段，且其中 `data.tar.gz.000`、`meta.tar.gz.000`、`videos.tar.gz.000` 三个分卷归档需解压到同一子集目录才能拼出完整 LeRobot v2.1 子集（`tidy_up_food_in_freezer/lite` 为 v3.0，应按规则单独阻断该任务而不影响其余任务）。
2. **TB 级性能与空间瓶颈**：
   - `_stage.py:_fresh()` 将每个 30–600 GB `.tar.gz` 整份拷贝到 NAS 暂存后再 `extract`（白写 13.2 TB 到 NAS）；必须改为 bwrap 只读视图（`--tmpfs <view>` + 仅 `--ro-bind` 本组已登记归档文件）直接流式解压到 `slot/data`。
   - `_inputs.py:_archive_group()` 用纯 Python `gzip.GzipFile` 将 13.2 TB 反复全流解压校验 4 遍；需对小归档（`<= 64 MiB`，覆盖全部单测坏包/截断/越界/重复成员用例）保留全流 Python 校验，对超大归档（`> 64 MiB`）在发现阶段校验卷号连续、无 `.aria2`、非空大小与 gzip 魔数 `\x1f\x8b`，在真实 `extract` 后经 `snapshot`（禁链接/特殊文件）+ `info` + `verify` 完成一次完整验证；同时 `tree_digest` 对 `> 1 MiB` 媒体/parquet 改用 `(relative, size_bytes, mtime_ns)`（`<= 1 MiB` 仍全字节 SHA-256），并将沙箱单步超时提升至 `12 * 3600s`。
3. **可选任务范围（默认全量）**（负责人已批准）：
   - 保持默认全量（`task_keys` 省略或 `None` = 全部任务，完全兼容既有 G1–G13 测试）；支持在预览前按已登记任务勾选子集（例如先单跑 `task_3405` 4.7 GB 验证全链路落盘 NAS）。
   - Web 仅从 SQLite `dataset_sources` 投影可选任务清单（`GET /api/agibot-workflows/datasets/{dataset_id}/g2-tasks`），严禁触碰存储根文件系统。
4. **安全开放区间编辑**（负责人已批准）：
   - 预览冻结后、确认前，允许用户对可执行任务下任意子集/原集编辑删除闭区间 `delete_ranges`（切换 `cut`/保留、调整 `[first, last]`、删除或新增裁切区间）。
   - 编辑通过受管 worker 作业提交（`POST /api/agibot-workflows/previews/{preview_id}/edit-intervals`）：重验当前 `digest`（已确认禁止编辑）与源/工具/规则/暂存快照，校验端点合法、严格有序非重叠、不低于 `min_episode_frames`、并经 `_annotations.rebuild` 校验所有受保护关键帧（`single`/`dual`/接管/指令边界）未被删除；更新该子集的冻结 `verify.json`（保留原区间复核图引用），重新计算 `verify_sha256`、`FrozenReport`、`FrozenEvidence` 与全新 `digest` 并原子落库。`clean --from-report`、`remap_annotations` 与 `validate_task_output` 自动按编辑后序列执行与逐帧核验。
5. **统一前端体验**（负责人已批准）：
   - 将 `G2Workflow` 自身封装为与 Alpha 一致的 Ant Design `Button + Drawer`（宽抽屉，无需改 `Conversion.tsx`），全量替换原始 HTML `<button>/<input>/<fieldset>/<a href>` 为 Ant Design 组件与 TanStack Router `<Link>`。
   - 新增 `GET /api/agibot-workflows/datasets/{dataset_id}/g2-latest`，挂载/重开抽屉时自动恢复最新预览/编辑/确认/执行状态。
   - 任务勾选器（默认全量，可切勾选搜索）、进度条与顶部任务状态汇总栏、默认折叠原集详情与“仅看有裁剪/有问题”筛选、保留原帧压缩区间展示（如 `106–180（共 75 帧）`）、六路复核图缩略与点击放大预览、交互式区间编辑器（未保存前禁确认）。

## 文件范围

- 只改 `src/rdp/jobs/agibot_g2/*`、`src/rdp/api/agibot_g2.py`、`src/web/src/cleaning/G2Workflow.tsx`、`src/web/src/cleaning/G2Workflow.test.tsx`、`src/web/src/api/openapi.json`、`src/web/src/api/schema.d.ts` 与 G2 测试文件（`tests/test_agibot_g2_workflow.py`、`tests/agibot_g2_*`）。
- 严禁修改 `src/rdp/jobs/agibot_workflow/*`、`src/rdp/jobs/agibot_alpha/*`、`src/rdp/api/agibot_workflow.py`、`src/web/src/cleaning/AgibotWorkflow*`、`src/web/src/datasets/Conversion.tsx`、`src/rdp/ops/runtime.py` 及任何受保护文件。
- 严禁写入 `/mnt/dataset1`、`/mnt/dataset2`、`/mnt/datasets`、`/mnt/nas_platform`、`/mnt/datasets/工具/`。

## 验收要求

1. 既有 G1–G13 全部测试继续通过（0 跳过），并新增覆盖：
   - 逐文件分卷 `SourceRow`（`.000/.001`）与独立 `.aria2` `SourceRow` 同目录分组测试（确认不扫描未登记邻居文件，且所有成员 `source_id` 进入子集与血缘）。
   - `simulation/<task_name>/g2_swift_picker/{lite,lite_depth_patch}` 路径解析 + 共目录 `data/meta/videos.tar.gz.000` 合并解压 + `v3.0` 子集独立阻断测试。
   - 无拷贝 bwrap 只读视图解压测试（确认 `slot/archives` 不再拷贝整包源归档）。
   - 可选 `task_keys` 预览/确认/执行仅处理所选任务，且预览接口仍拒绝 `version`/`model`/`task`/`subset`/`episode`/`intervals` 等非法字段。
   - 区间编辑端到端测试：编辑区间 → 服务端校验并生成新 `digest` → 旧摘要拒绝 → 新摘要确认后经真实只读 `agibot2026 clean --from-report`、`remap_annotations` 与 `validate_task_output` 产出精确匹配编辑后帧序列与正确重映射关键帧；删掉受保护关键帧、低于 `min_episode_frames`、越界或编辑已确认报告均被明确拒绝。
   - 前端 Vitest 覆盖：Ant Design 抽屉、刷新状态恢复、任务勾选、区间编辑保存前禁确认与新摘要确认、紧凑帧区间与六路复核图。
2. `TMPDIR=/tmp make api-types` 与全量 `TMPDIR=/tmp make check` 12/12 全绿。

## Comments

- 2026-11-22（验收通过并合并至 `main`）：由 Codex `gpt-6.2-astra`（`high`）在独立 worktree 分阶段交付（阶段 A 契约骨架 `568c635`，阶段 B 实现 `5f80b82`，监理同步更新共享断言 `tests/test_ops_runtime.py:37` `31→32`），零代码冲突 `--no-ff` 合并至 `main` → **`f323e7a`**（仅重生成 OpenAPI/类型，`.githooks/pre-commit` **12/12 全量通过**：`3226 passed`，前端 `53 文件 / 458 passed`，0 错误 0 跳过）。监理独立核验：(1) 文件严格限于 G2 范围、`/mnt/datasets/工具/agibot2026` 0 新增 `__pycache__`/`.pyc`；(2) 只读直连生产 `~/.local/share/rdp/rdp.sqlite3` 实测 `dataset-30` 43 个任务全部发现，`task_3405` 耗时 `0.029s`，`task_6767` `.aria2` 精准拦截，`simulation/scoop_popcorn_to_bucket` 11 个分卷 `0.343s` 合并分组；(3) 独立跑通 `40 passed`（后端）+ `8 passed`（前端）+ `15 passed`（`test_ops_runtime.py`）。已清理临时 worktree 与分支，状态置为 `done`。
