# 0022 环境事实更新：Platform v2 三功能交付基线

> - **交付日期**：2026-12-05
> - **类别**：环境事实更新（只追加，不改写）
> - **承接关系**：承接 [0021：三项新功能需求与架构协调基线](0021-三项新功能需求与架构协调基线.md) 与 [0020：工具库整理与 Pika 停用](0020-环境事实更新-工具库整理与Pika停用.md)
> - **主题**：Platform v2 三项协调功能（F3 动态存储根与用户级彻底隔离、F1 存储根一键扫描与批量动态同步、F2 多版本模型架构准入检测与 NAS 权重仓库）的落地对象清单、权限边界与双分支同步契约
> - **关联决策**：[ADR 0014](../adr/0014-动态存储根与用户级彻底隔离.md)、[ADR 0015](../adr/0015-存储根一键扫描与批量动态同步.md)、[ADR 0016](../adr/0016-多版本模型架构准入检测与权重仓库.md) 均已转为 `accepted`；详细表结构与契约见 `.scratch/platform-v2/spec.md`（`Status: implemented`）。

## 1. 交付能力与前端入口基线

### 1.1 主菜单新增入口：`/models`（「模型与权重」）

`.app-menu` 底部悬浮胶囊主菜单仅新增 1 个入口 `/models`（「模型与权重」），页面内部通过 URL Query `?tab=` 切换 3 个标签页：

- **架构与规则**：全局默认权重目录设置、6 套内置预置模板（含 `LingBot-VLA v2` 与 LeRobot `0.3.x`–`0.6.x+`）、自定义规则编辑/停用/启用与目录准备。
- **数据准入矩阵**：多数据集批量快速抽样或深度全检、L1 / L2 / L3 审核抽屉与 `pipeline_decision` 放行结论、按当前账号 ACL 自动过滤的通过子集 JSON 清单导出。
- **权重仓库**：放法 1 固定扫第 1 层一级子目录、60 秒/临时文件 `transferring` 防呆、一键入账，以及 5 核心属性 + `weight_kind` + `dataset_ids_json` 管理。

### 1.2 既有页面升级与嵌入入口

- **`/storage-roots`**：升级为动态存储根热管理页，提供 5 项可视化只读挂载探针（`POST /api/storage-roots/probe`，5 秒超时绝不写盘）、宿主机挂载点参考列表、新增/编辑免重启热生效、按盘配人「访问权限」抽屉、「扫描忽略」抽屉、待处理路径迁移提醒横幅，以及输入根名二次确认解绑弹窗。
- **`/accounts`**：新增按人配盘「存储权限」抽屉，以及新建成员弹窗内的「初始存储根权限」折叠配置。
- **`/datasets` 顶栏与 `/consistency` 面板**：新增仅管理员可见的「一键扫描存储根」按钮与宽审阅抽屉，展示 6 组差异：`待新增数据集`、`同根改名 / 替换`、`既有数据集变更`、`路径迁移折叠`、`疑似整库移除`（默认不勾选）、`诊断与跳过项`。
- **`/datasets/$id` 详情页**：嵌入轻量卡片「模型架构准入与关联权重」。
- **`HealthPage`（`/`）**：工作台网格补入「存储根」（`/storage-roots`）与「模型与权重」（`/models`）两张快捷卡片。

## 2. 数据库永久表与索引演进清单

通过共享冻结 DDL 模块 `src/rdp/infra/db/migrations/_platform_v2_ddl.py` 原子交付 **8 张永久表**（均不受 `rdp rebuild-index` 清空）：

| 表名 | 所属功能 | 关键约束与说明 |
| --- | --- | --- |
| `storage_roots` | F3 | 动态存储根事实源；含 `mount_point`、`usage_kind`（`dataset` / `model_weights` / `mixed`）、`default_member_permission`（`none` / `read` / `read_write`）；空表首次启动幂等导入 `config.toml` |
| `storage_root_permissions` | F3 | 账号 × 存储根显式权限覆盖（`none` / `read` / `read_write`）；随账号或存储根级联删除 |
| `storage_scan_ignores` | F1 / F3 | 管理员维护的存储根扫描忽略相对路径（匹配自身及子路径） |
| `storage_root_path_migrations` | F3 ↔ F1 | 路径迁移单（`pending` / `applied` / `dismissed`），单根至多一条 `pending`，支持连续改路径链式合并 |
| `model_architectures` | F2 | 模型架构准入规范（`check_spec_json` + 递增 `spec_version`）与权重目录规划（`dir_status`） |
| `model_settings` | F2 | 单行全局模型默认存储配置（`singleton_id = 1`） |
| `model_weights` | F2 | 精简权重台账（5 核心属性 + `weight_kind` ∈ `{base,pretrain,posttrain,teacher,other}` + `dataset_ids_json` 软引用，不含 `weight_format` / `source_note`） |
| `dataset_architecture_checks` | F2 | 永久准入结果与人工审核表（`dataset_id` **严禁建指向 `datasets` 的外键**，记录 `checked_data_signature` 与 `checked_spec_version`） |

同步演进的三处既有表变更：

- `datasets`：新增可空列 `data_signature`。
- `dataset_scan_roots`：放宽 `uuid` / `nfs_export` 同空约束。
- `operation_logs`：扩展 `object_kind` 枚举涵盖 5 类新审计对象，同时保持 `sqlite_sequence` 高水位与全部 5 个索引。

## 3. 新增后台作业与运维基础设施清单

| 作业类型（`type_name`） | 显示名 | 角色 / 恢复方式 | 职责与核心约束 |
| --- | --- | --- | --- |
| `storage_sync_scan` | 扫描存储根同步 | 仅管理员 / `RESTART` | 只读不持锁扫描存储根，6 组预览报告落 `<state_dir>/nav-previews/storage-sync-scan-<job_id>.json.gz`（保留 7 天） |
| `storage_sync_apply` | 应用存储根同步 | 仅管理员 / `INTERRUPT` | 经 `NavOperation.SYNC_STORAGE_DATASETS` 持跨进程写锁、批前轻量快照、`prepare_locked` 保留人工标注、`nav-journal` 原子落盘，勾选移除项安全移入 `已移除/<dataset_id>_<name>/` |
| `model_arch_ensure_dir` | 创建模型架构目录 | 仅管理员 / `RESTART` | 在可写 `model_weights` / `mixed` 根下防软链逃逸创建目录，并置 `dir_status='ready'` |
| `model_weights_scan` | 扫描模型权重目录 | 登录账号（按 ACL）/ `RESTART` | 放法 1：固定只扫架构权重目录下第 1 层一级子目录，带 60 秒/临时文件 `transferring` 防呆，快照落 `<state_dir>/nav-previews/model-weights-scan-<job_id>.json` |
| `dataset_arch_check` | 检测数据集模型架构准入 | 登录账号（按 ACL）/ `RESTART` | 调用分支中性内核 `rdp.jobs._lerobot_inspect` 校验 LeRobot `0.3.x`–`0.6.x+`（L1 / L2 / L3），离线子集记 `subset_skipped_offline` 不误判失败 |

### 运维与并发基础能力

- **跨进程 `fcntl.flock` 导航写锁**：`src/rdp/jobs/navigation.py` 在进程内锁之上叠加跨进程锁文件 `/run/user/<uid>/rdp-nav-<hash16>.lock`（不可用时回退系统临时目录，绝不落在 `/mnt/datasets` 顶层），确保同机 `8600` / `8601` 共享导航层时严格串行写入。
- **批前轻量导航快照与停服恢复**：执行 `SYNC_STORAGE_DATASETS` 前自动打包 `按任务/`、`按格式/`、`已移除/` 至 `<state_dir>/nav-snapshots/`（保留最新 10 份，`dereference=False` 不跟随指向真实数据的软链接）。停服恢复命令 `rdp restore-nav <快照路径>` 在确认 worker 停止并持有 `worker.lock` 后安全恢复导航层。

## 4. 权限边界与红线

1. **数据盘只读铁律**：管理员专属探针 `POST /api/storage-roots/probe` 严格限定在 5 秒超时预算内，仅读取 `/proc/self/mountinfo`、`stat` 与 `os.access`，绝不创建、修改或删除任何文件；解绑存储根、忽略目录、移除数据集均不删磁盘真实文件。
2. **用户级彻底隔离（Web + Worker 双端）**：普通成员在 `none` 根下的存储根条目、数据集、原文件、权重、准入清单与筛选统计均完全不可见；Worker 执行作业前经 `rdp.jobs._acl` 二次复核账号状态与最新 ACL。
3. **管理员独占高危面**：存储根热管理、5 项探针、双向 ACL 配置、扫描忽略、存储根一键扫描与批量同步、模型架构与全局默认目录配置均强制管理员权限——后端返回 `403`，前端同步隐藏入口。

## 5. 双分支架构中性同步契约（`main` ↔ `rdp-tools-optimization`）

为保证 8600（`main` 专用工作流分支）与 8601（`rdp-tools-optimization` 纯 CLI 工具分支）并行演进且零冲突同步，Platform v2 全部新增基础层与业务层均保持分支中性：

- **薄壳双分支迁移**：共同复用 `src/rdp/infra/db/migrations/_platform_v2_ddl.py`；`main` 挂接薄壳 `v0024_platform_v2_foundation.py`（`down_revision = "0023_query_indexes"`），`rdp-tools-optimization` 挂接薄壳 `v0023_platform_v2_foundation.py`（`down_revision = "0022_query_indexes"`）。
- **零工具链耦合**：`rdp.storage_access`、`rdp.models`、`rdp.jobs._lerobot_inspect`、`rdp.jobs.storage_sync`、`rdp.jobs.model_registry` 均严禁导入 `rdp.jobs.conversion`、`rdp.tools`、`pillow`、`mcap` 或 `lerobot`，可直接平迁至 8601 分支而不触碰 ADR 0012 / 0013 纯 CLI 工具体系。
