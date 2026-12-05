# Platform v2：四线程统一架构协调契约（vFinal）

Status: implemented（2026-12-05，M0–M3 交付收口，文档已与真实落地代码 100% 对齐）

本契约记录 Platform v2 四条工作线——**M0（公共底座）**、**M1（F3 动态存储根与用户级 ACL）**、**M2-A（F1 一键扫描与动态同步）**、**M2-B（F2 模型架构准入与 NAS 权重库）**——最终落地的统一架构边界、数据库表结构、跨模块协议与前后端入口，并作为 M3 验收与双分支同步的权威基线。

## 1. 依据与边界

- 需求与交付基线：
  - [brief 0021：三项新功能需求与架构协调基线](../../docs/brief/0021-三项新功能需求与架构协调基线.md)
  - [brief 0022：Platform v2 三功能交付基线](../../docs/brief/0022-环境事实更新-Platform-v2三功能交付.md)
- 已转正架构决策（`accepted`）：
  - [ADR 0014：动态存储根与用户级彻底隔离](../../docs/adr/0014-动态存储根与用户级彻底隔离.md)
  - [ADR 0015：存储根一键扫描与批量动态同步](../../docs/adr/0015-存储根一键扫描与批量动态同步.md)
  - [ADR 0016：多版本模型架构准入检测与权重仓库](../../docs/adr/0016-多版本模型架构准入检测与权重仓库.md)
- 既有底线保持有效：
  - 数据盘与已入库数据一律只读（`AGENTS.md` 硬性规则 1、ADR 0006）；
  - 导航层是数据集的唯一事实来源，仅 Worker 可写导航层，日志先行、中断一律回滚（ADR 0005、0006、0009）；
  - 平台运行时不依赖 `lerobot` 包（ADR 0003）；
  - 样式沿用 antd + CSS 变量，不引入 Tailwind（ADR 0010）；
  - `basedpyright strict`、TypeScript `strictTypeChecked`、`import-linter` 架构分层与单向只前进数据库迁移（拒绝 `downgrade`）保持强制生效。

### 1.1 四线程并行拓扑

```mermaid
flowchart LR
    M0["M0 公共底座\nDDL + Snapshot + Flock + LeRobot核 + 文档"] --> M1["M1 (F3)\n动态存储根热管理 + ACL彻底隔离"]
    M1 --> M2A["M2-A (F1)\n一键扫描与两阶段动态同步"]
    M1 --> M2B["M2-B (F2)\n模型架构准入 + NAS权重库"]
    M2A --> M3["M3 集成验收\n全量检查 + ADR转正 + 手册同步 + 双分支发布"]
    M2B --> M3
```

---

## 2. M0 全部表结构、约束与索引（已落地冻结 DDL）

冻结 DDL 实现位于 `src/rdp/infra/db/migrations/_platform_v2_ddl.py`，对应 ORM 声明位于 `src/rdp/storage_access/models.py` 与 `src/rdp/models/models.py`。

### 2.1 永久表与可重建索引表红线

- 本次新增的 **8 张表**全部属于**平台永久配置/业务表**，受数据库备份保护，**严禁在重建数据集索引（`rdp rebuild-index`）时被清空**。
- **严禁建立任何指向可重建索引表的外键**（`datasets`、`dataset_entries`、`dataset_documents`、`dataset_links`、`dataset_sources`、`dataset_scans`、`dataset_scan_roots`、`dataset_findings`）。凡引用数据集之处（`dataset_architecture_checks.dataset_id`、`model_weights.dataset_ids_json`）一律保存永久 `dataset_id` 文本软引用。
- 所有时间列均使用平台统一的 `UTCDateTime`（SQLite `TEXT` 存储 ISO-8601 UTC 时间戳）；操作者快照（`created_by_id`/`created_by_name`、`updated_by_id`/`updated_by_name`、`reviewed_by_id`/`reviewed_by_name`）均不建 `accounts` 外键，保证账号删除后历史记录仍可展示当时名称。

### 2.2 全部新增 8 张永久表定义

#### 表 1：`storage_roots`（动态存储根事实表，F3）

| 列名 | SQLite 类型 | 约束与说明 |
| --- | --- | --- |
| `name` | `TEXT` | `PRIMARY KEY`，1–64 字符，存储根稳定唯一标识 |
| `path` | `TEXT` | `NOT NULL UNIQUE`，存储根绝对路径（非空，不含 `..`/NUL） |
| `mount_point` | `TEXT` | `NULL`，实际挂载点绝对路径；同 NAS 非嵌套兄弟子目录共享父挂载点，无挂载指纹的受控本地目录可为 `NULL` |
| `uuid` | `TEXT` | `NULL`，ext4 文件系统 UUID；与 `nfs_export` 互斥 |
| `nfs_export` | `TEXT` | `NULL`，NFS 来源 `server:/export`；与 `uuid` 互斥（两者可同为 `NULL`） |
| `writable` | `BOOLEAN` | `NOT NULL`，`IN (0, 1)`，平台写入许可 |
| `usage_kind` | `TEXT` | `NOT NULL`，`IN ('dataset','model_weights','mixed')` |
| `default_member_permission` | `TEXT` | `NOT NULL`，`IN ('none','read','read_write')`；只读根禁止设为 `read_write` |
| `created_at` | `TEXT` | `NOT NULL`，UTC |
| `updated_at` | `TEXT` | `NOT NULL`，UTC |

- **关键 CHECK 约束**：`ck_storage_roots_source`（`NOT (uuid IS NOT NULL AND nfs_export IS NOT NULL)`）、`ck_storage_roots_usage_kind`、`ck_storage_roots_default_member_permission`、`ck_storage_roots_writable_default_perm`（`writable = 1 OR default_member_permission != 'read_write'`）。
- **服务层强制不变量**：任意两行已登记存储根的 `path` 严禁相互嵌套或与导航层重合/包含；共享同一 `mount_point` 的非嵌套兄弟子目录必须具有一致的挂载身份（相同的 `uuid` 或 `nfs_export`）。

#### 表 2：`storage_root_permissions`（用户级存储根访问控制表，F3）

| 列名 | SQLite 类型 | 约束与说明 |
| --- | --- | --- |
| `account_id` | `INTEGER` | `NOT NULL`，`FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE` |
| `storage_root_name` | `TEXT` | `NOT NULL`，`FOREIGN KEY (storage_root_name) REFERENCES storage_roots(name) ON DELETE CASCADE` |
| `permission` | `TEXT` | `NOT NULL`，`IN ('none','read','read_write')` |
| `updated_at` | `TEXT` | `NOT NULL`，UTC |
| `updated_by_account_id` | `INTEGER` | `NULL`，`FOREIGN KEY (updated_by_account_id) REFERENCES accounts(account_id) ON DELETE SET NULL` |

- **主键**：`PRIMARY KEY (account_id, storage_root_name)`
- **索引**：`ix_storage_root_permissions_storage_root_name` ON `(storage_root_name)`
- **语义约定**：管理员天然拥有全部存储根管理与访问权（写盘受根 `writable=1` 约束）；普通成员优先采用本表显式权限，无记录时回退至 `storage_roots.default_member_permission`；只读根（`writable=0`）上的生效权限在策略层自动收敛上限为 `read`。

#### 表 3：`storage_scan_ignores`（存储根扫描忽略相对路径表，F1 第 3 层动态排除）

| 列名 | SQLite 类型 | 约束与说明 |
| --- | --- | --- |
| `ignore_id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` |
| `storage_root_name` | `TEXT` | `NOT NULL`，`FOREIGN KEY (storage_root_name) REFERENCES storage_roots(name) ON DELETE CASCADE` |
| `rel_path` | `TEXT` | `NOT NULL`，规范化 POSIX 相对路径（非空，无前导 `/`、反斜杠、`..` 或控制字符） |
| `created_at` | `TEXT` | `NOT NULL`，UTC |
| `created_by_account_id` | `INTEGER` | `NULL`，`FOREIGN KEY (created_by_account_id) REFERENCES accounts(account_id) ON DELETE SET NULL` |

- **唯一约束**：`uq_storage_scan_ignores_root_rel_path` UNIQUE ON `(storage_root_name, rel_path)`
- **匹配语义**：通过 `DatabaseExclusionProvider` 实时读取，命中 `rel_path` 自身或其任意子路径即排除。

#### 表 4：`storage_root_path_migrations`（存储根路径迁移登记表，F3↔F1 联动）

| 列名 | SQLite 类型 | 约束与说明 |
| --- | --- | --- |
| `migration_id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` |
| `storage_root_name` | `TEXT` | `NOT NULL`，`FOREIGN KEY (storage_root_name) REFERENCES storage_roots(name) ON DELETE CASCADE` |
| `old_path` | `TEXT` | `NOT NULL`，变更前绝对路径 |
| `new_path` | `TEXT` | `NOT NULL`，变更后绝对路径，`old_path != new_path` |
| `status` | `TEXT` | `NOT NULL`，`IN ('pending','applied','dismissed')` |
| `created_at` | `TEXT` | `NOT NULL`，UTC |
| `resolved_at` | `TEXT` | `NULL`，UTC（`status = 'pending'` 时为 `NULL`，其余状态必须非空） |

- **唯一部分索引**：`ix_storage_root_path_migrations_pending` UNIQUE ON `(storage_root_name) WHERE status = 'pending'`（保证每个存储根同一时刻至多存在一条待处理迁移；连续改路径 `A→B→C` 自动链式合并为 `A→C`，回退原路径自动置 `dismissed`）。

#### 表 5：`model_architectures`（模型架构与准入规范表，F2）

| 列名 | SQLite 类型 | 约束与说明 |
| --- | --- | --- |
| `arch_id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` |
| `slug` | `VARCHAR(64)` | `NOT NULL UNIQUE`，1–64 字符稳定标识 |
| `name` | `VARCHAR(64)` | `NOT NULL UNIQUE`，1–64 字符展示名 |
| `description` | `TEXT` | `NULL`，架构描述 |
| `storage_root_name` | `TEXT` | `NULL`，`FOREIGN KEY (storage_root_name) REFERENCES storage_roots(name) ON DELETE RESTRICT` |
| `base_rel_dir` | `TEXT` | `NULL`，该架构在权重根下的基础相对目录 |
| `weights_rel_dir` | `TEXT` | `NULL`，可选权重子目录（缺省继承基础目录规划） |
| `dir_status` | `TEXT` | `NOT NULL`，`IN ('pending_create','ready','missing','offline')` |
| `dir_checked_at` | `TEXT` | `NULL`，UTC |
| `check_spec_json` | `JSON` | `NOT NULL`，L1 硬门槛 + L2 软探测阈值 + L3 `manual_checklist` 声明 |
| `spec_version` | `INTEGER` | `NOT NULL`，`>= 1`，每次修改 `check_spec_json` 递增 |
| `status` | `VARCHAR(7)` | `NOT NULL`，`IN ('active','retired')` |
| `created_by_id` / `created_by_name` / `created_at` | `INTEGER` / `VARCHAR(64)` / `TEXT` | 创建人快照与 UTC 时间 |
| `updated_by_id` / `updated_by_name` / `updated_at` | `INTEGER` / `VARCHAR(64)` / `TEXT` | 更新人快照与 UTC 时间 |

- **索引**：`ix_model_architectures_storage_root_name` ON `(storage_root_name)`
- **内置模板库**：`src/rdp/models/templates.py` 提供 6 套只读预置模板（`LingBot-VLA v2`、`LeRobot 0.3.x (v2.0)`、`LeRobot 0.4.x (v2.1)`、`LeRobot 0.5.x (v3.0)`、`LeRobot 0.6.x+ (v3.0+/language)`、`空白自定义模板`），供 `GET /api/models/templates` 与新建架构一键套用。

#### 表 6：`model_settings`（模型全局默认存储设置单行表，F2）

| 列名 | SQLite 类型 | 约束与说明 |
| --- | --- | --- |
| `singleton_id` | `INTEGER` | `PRIMARY KEY`，`CHECK (singleton_id = 1)` |
| `default_storage_root_name` | `TEXT` | `NULL`，`FOREIGN KEY (default_storage_root_name) REFERENCES storage_roots(name) ON DELETE SET NULL` |
| `default_base_rel_dir` | `TEXT` | `NULL`，全局默认模型基础相对目录 |
| `updated_at` | `TEXT` | `NOT NULL`，UTC |
| `updated_by_account_id` | `INTEGER` | `NULL`，`FOREIGN KEY (updated_by_account_id) REFERENCES accounts(account_id) ON DELETE SET NULL` |

#### 表 7：`model_weights`（NAS 权重仓库表，F2）

精简台账模型：聚焦 **5 个核心业务属性**（关联架构 `arch_id`、名称 `name`、所属存储根 `storage_root_name`、目录定位 `base_rel_dir` + `storage_rel_path`、备注 `description`）+ `weight_kind` + `dataset_ids_json` + 大小与磁盘/生命周期观测字段（不含 `weight_format`/`source_note`）：

| 列名 | SQLite 类型 | 约束与说明 |
| --- | --- | --- |
| `weight_id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` |
| `arch_id` | `INTEGER` | `NOT NULL`，`FOREIGN KEY (arch_id) REFERENCES model_architectures(arch_id) ON DELETE RESTRICT` |
| `name` | `VARCHAR(64)` | `NOT NULL`，1–64 字符 |
| `storage_root_name` | `TEXT` | `NOT NULL`，`FOREIGN KEY (storage_root_name) REFERENCES storage_roots(name) ON DELETE RESTRICT` |
| `base_rel_dir` | `TEXT` | `NOT NULL`，所属架构权重基础目录 |
| `storage_rel_path` | `TEXT` | `NOT NULL`，第 1 层一级子目录相对路径（放法 1） |
| `size_bytes` / `file_count` / `size_checked_at` | `INTEGER` / `INTEGER` / `TEXT` | 可空，最近一次扫描观测值（离线保留旧值） |
| `description` | `TEXT` | `NULL`，人工备注 |
| `weight_kind` | `TEXT` | `NOT NULL`，`IN ('base','pretrain','posttrain','teacher','other')` |
| `dataset_ids_json` | `JSON` | `NOT NULL`，关联训练数据集永久 `dataset_id` JSON 数组（软引用，严禁外键） |
| `disk_status` | `TEXT` | `NOT NULL`，`IN ('unchecked','present','missing','offline','transferring')` |
| `status` | `VARCHAR(8)` | `NOT NULL`，`IN ('active','archived','retired')` |
| `created_by_*` / `updated_by_*` | `INTEGER` / `VARCHAR(64)` / `TEXT` | 创建/更新人快照与 UTC 时间 |

- **唯一约束与索引**：`uq_model_weights_arch_name` ON `(arch_id, name)`、`uq_model_weights_storage_location` ON `(storage_root_name, base_rel_dir, storage_rel_path)`、`ix_model_weights_arch_id`、`ix_model_weights_storage_root_name`。

#### 表 8：`dataset_architecture_checks`（数据集模型架构准入检查与人工审核表，F2）

| 列名 | SQLite 类型 | 约束与说明 |
| --- | --- | --- |
| `check_id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` |
| `dataset_id` | `TEXT` | `NOT NULL`，永久数据集编号（**严禁建外键指向 `datasets`**） |
| `arch_id` | `INTEGER` | `NOT NULL`，`FOREIGN KEY (arch_id) REFERENCES model_architectures(arch_id) ON DELETE RESTRICT` |
| `last_job_id` | `INTEGER` | `NULL`，最近一次检测作业编号（`> 0`） |
| `checked_data_signature` | `TEXT` | `NULL`，检测时的数据集客观事实签名（SHA-256） |
| `checked_spec_version` | `INTEGER` | `NULL`，检测时的架构规范版本（`>= 1`） |
| `auto_verdict` | `TEXT` | `NOT NULL`，`IN ('unchecked','pass','partial_pass','warning','fail','error')` |
| `subset_total` / `subset_passed` / `subset_warned` / `subset_failed` / `subset_skipped_offline` | `INTEGER` | `NOT NULL`，各子集判定计数（均 `>= 0`） |
| `auto_report_json` | `JSON` | `NULL`，逐子集 L1/L2/L3 完整结构化报告 |
| `manual_checklist_json` | `JSON` | `NULL`，L3 人工逐项复核记录（`pending`/`pass`/`warn`/`fail`/`na`） |
| `pipeline_decision` | `TEXT` | `NOT NULL`，`IN ('pending_review','ready','needs_adaptation','rejected')` |
| `decision_note` | `TEXT` | `NULL`，人工放行说明 |
| `checked_at` | `TEXT` | `NULL`，UTC |
| `reviewed_by_id` / `reviewed_by_name` / `reviewed_at` | `INTEGER` / `VARCHAR(64)` / `TEXT` | 最近一次人工审核快照 |

- **唯一约束与索引**：`uq_dataset_architecture_checks_dataset_arch` ON `(dataset_id, arch_id)`、`ix_dataset_architecture_checks_arch_id` ON `(arch_id)`。

#### 既有表兼容性演进与报告持久化

- **`datasets`**：新增可空列 `data_signature TEXT`，在索引写入时按按任务入口客观数据块与链接快照计算 SHA-256。
- **`dataset_scan_roots`**：重建表并将 `uuid`/`nfs_export` CHECK 约束放宽为 `NOT (uuid IS NOT NULL AND nfs_export IS NOT NULL)`（允许同空以兼容未配挂载指纹的受控本地目录），完整保留历史行。
- **`operation_logs`**：重建表将 `object_kind` 长度与枚举 CHECK 扩展纳入 `'storage_root'`、`'storage_root_acl'`、`'model_architecture'`、`'model_weight'`、`'dataset_arch_check'`，保留 `sqlite_sequence` 高水位并恢复全部 5 个索引。
- **扫描预览与权重扫描快照文件（非 SQLite 表）**：
  - F1 存储同步扫描预览报告以 gzip JSON 原子持久化在 `<state_dir>/nav-previews/storage-sync-scan-<job_id>.json.gz`（保留 7 天）；
  - F2 权重扫描候选快照持久化在 `<state_dir>/nav-previews/model-weights-scan-<job_id>.json`。

---

## 3. 双分支薄壳迁移策略

### 3.1 历史分叉事实

- `main` 分支前序 Alembic 头版本为 `0023_query_indexes`（`v0023_query_indexes.py`，前序 `0022_cleaning_previews`）。
- `rdp-tools-optimization` 分支已移除 `v0022_cleaning_previews.py`，前序 Alembic 头版本为 `0022_query_indexes`（`v0022_query_indexes.py`，前序 `0021_dataset_lineage`）。

### 3.2 薄壳设计规范

1. **共享纯冻结 DDL 模块**：`src/rdp/infra/db/migrations/_platform_v2_ddl.py` 暴露幂等入口 `apply_platform_v2_ddl()`，严禁导入任何领域 ORM 模型，保证迁移自包含。
2. **`main` 分支薄壳脚本**：`src/rdp/infra/db/migrations/versions/v0024_platform_v2_foundation.py`（`revision = "0024_platform_v2_foundation"`，`down_revision = "0023_query_indexes"`），`upgrade()` 单行委托 `apply_platform_v2_ddl()`，`downgrade()` 拒绝降级。
3. **`rdp-tools-optimization` 同步薄壳脚本**：复用同一份 `_platform_v2_ddl.py`，仅配薄壳 `v0023_platform_v2_foundation.py`（`revision = "0023_platform_v2_foundation"`，`down_revision = "0022_query_indexes"`）。
4. **首次空表自动导入**：Web/Worker 启动完成版本检查后由 `rdp.ops.runtime` 调用 `seed_storage_roots_from_config`；仅当 `storage_roots` 表为空时把 `config.toml` 的 `[[storage_roots]]` 幂等导入（`usage_kind='dataset'`，并为已有 `member` 写入初始权限）；表非空时绝不再以 `config.toml` 覆写网页变更。

---

## 4. `import-linter` 分层边界与模块布局

实际落地模块分层与 `pyproject.toml` 中的 `import-linter` 合约保持 100% 一致：

```text
入口层：   rdp.api (storage / storage_sync / models / accounts / ...)  |  rdp.ops (cli / runtime / ...)
             ↓
作业层：   rdp.jobs (navwrite / datasets / dataset_browser / storage_sync / model_registry / _lerobot_inspect / _acl / navigation)
             ↓
领域层：   rdp.collection  |  rdp.tools  |  rdp.models (models / schemas / service / templates / errors)
             ↓
存储访问： rdp.storage_access (models / provider / acl / exclusion / reserved / covered / service)
             ↓
账号审计： rdp.accounts  →  rdp.audit
             ↓
基础层：   rdp.infra (db / storage / fs_readonly / config / state / diagnostics)
```

### 4.1 强制边界红线（`pyproject.toml` 已落地合约）

1. **Web 框架隔离**：`rdp.infra`、`rdp.audit`、`rdp.accounts`、`rdp.storage_access`、`rdp.collection`、`rdp.tools`、`rdp.models`、`rdp.jobs` 均严禁导入 `fastapi`、`starlette`、`uvicorn`。
2. **纯数据库存储访问隔离**：`rdp.storage_access` 严禁导入 `rdp.infra.storage`、`rdp.infra.fs_readonly`、`rdp.jobs`、`rdp.models`。
3. **导航层写者唯一性**：`rdp.jobs.storage_sync.apply` 与 `rdp.jobs.storage_sync.jobs` 已纳入“写导航层的模块只能被 worker 一侧 import”禁入契约；`rdp.api` 与 `rdp.ops` 只能读取扫描报告与提交作业，不可直接导入写入实现。
4. **数据集查询不碰存储根**：`rdp.jobs.dataset_browser.queries` 与 `schemas` 严禁导入 `rdp.infra.storage`、`rdp.infra.fs_readonly`、`rdp.jobs.storage`、`rdp.jobs.file_viewer`、`rdp.api.storage`；用户级 ACL 隔离全部在纯数据库层 `rdp.storage_access.acl` 完成。
5. **管理员 5 项只读探针豁免**：仅 `rdp.api.storage` 中的管理员专属端点 `POST /api/storage-roots/probe`（强制 `get_admin_context`）调用 `rdp.infra.storage.probe_storage_path`（5 秒超时、绝不写盘）。
6. **分支中性内核隔离**：`rdp.jobs._lerobot_inspect` 与 `rdp.jobs.model_registry/*` 严禁导入 `rdp.jobs.conversion`、`pillow`、`mcap`、`lerobot`、`rdp.tools` 或 `rdp.api`。

---

## 5. 跨模块核心契约（已落地实现）

### 5.1 `StorageRootProvider` 与 `StorageRootSnapshot`

- 实现位于 `src/rdp/storage_access/provider.py` 与 `src/rdp/storage_access/models.py`；
- 按需从 SQLite 读取全部 `storage_roots` 行并构造不可变 `StorageRootSnapshot`（`get(name)`、`to_config_roots()` 等），表空时支持回退只读 `fallback_roots`；Web 与 Worker 均按需获取最新快照，实现零重启热生效。

### 5.2 三层动态排除与 5 类新作业

- **保留目录与忽略提供器**：
  - 第 1 层（系统内置保留与在途标记）：`rdp.storage_access.reserved`（`暂存`、`备份`、`_models`、`模型权重`，`.`/`#` 隐藏与回收站前缀，以及 `.download_control`/`.repack_state`/`.v30_stage`/`.aria2`/`.incomplete`/`.partial`/`.rsync-tmp`/`.part`）；
  - 第 2 层（存储根用途与权重保护）：`model_weights` 根整体跳过数据集扫描，`mixed` 根自动排除已登记权重/模型目录；
  - 第 3 层（管理员动态忽略）：`DatabaseExclusionProvider` 查询 `storage_scan_ignores`（精确相对路径及其子路径）。
- **5 个新增作业类型**：
  1. `storage_sync_scan`（`扫描存储根同步`，`RecoveryMode.RESTART`，仅管理员，只读不持锁）
  2. `storage_sync_apply`（`应用存储根同步`，`RecoveryMode.INTERRUPT`，`writes_navigation=True`，仅管理员）
  3. `model_arch_ensure_dir`（`创建模型架构目录`，`RecoveryMode.RESTART`，仅管理员）
  4. `model_weights_scan`（`扫描模型权重目录`，`RecoveryMode.RESTART`，放法 1：仅扫第 1 层一级子目录，带 60 秒/临时文件 `transferring` 防呆）
  5. `dataset_arch_check`（`检测数据集模型架构准入`，`RecoveryMode.RESTART`，复用 `rdp.jobs._lerobot_inspect`）

### 5.3 跨进程 `fcntl.flock`、批前轻量导航快照与 `prepare_locked`

- **跨进程导航写锁**（`src/rdp/jobs/navigation.py`）：进程内 `threading.Lock` + 跨进程 `fcntl.flock`，锁文件按 `realpath(nav_root)` SHA-256 前 16 位命名为 `rdp-nav-<hash16>.lock`，优先落在 `/run/user/<uid>/`，不可用时回退系统临时目录（绝不污染 `/mnt/datasets` 顶层）。
- **批前轻量导航快照与 `rdp restore-nav`**（`src/rdp/jobs/navwrite/snapshot.py`、`pipeline.py`、`src/rdp/ops/cli.py`）：执行 `NavOperation.SYNC_STORAGE_DATASETS` 批量写入时，在持写锁后、落写入日志前自动打包 `按任务/`、`按格式/`、`已移除/`（仅目录、软链接 `dereference=False` 与 JSON，跳过 `工具/`）至 `<state_dir>/nav-snapshots/nav-snapshot-<UTC>-job-<id>.tar.gz`（保留最新 10 份）；运维停服后可执行 `rdp restore-nav <快照路径>` 安全恢复。
- **锁内 `prepare_locked`**：`storage_sync_apply` 持写锁后仅重读目标数据集最新规范副本，增量修补客观事实项，100% 保留人工标注与 `来源.json`，不因无关数据集（如大小统计）发生无谓冲突；勾选的疑似移除项经 `MovePathStep` 安全移入 `已移除/<dataset_id>_<name>/`。

### 5.4 多版本 `rdp.jobs._lerobot_inspect` 与 `data_signature` 失效联动

- 零 `rdp.jobs.conversion`/`pillow`/`mcap`/`lerobot` 依赖，仅用标准库、`pyarrow` 流式批读（`<= 1024` 行/批）、有界只读 `ffprobe` 与 `rdp.infra.fs_readonly`；
- 统一覆盖 LeRobot `0.3.x`（`v2.0`）、`0.4.x`（`v2.1`）、`0.5.x`（`v3.0`）与 `0.6.x+`（`v3.0+` / `language` / `tools` 扩展）；
- 索引写入时在 `datasets.data_signature` 上按客观数据块与链接计算 SHA-256；结合 `dataset_architecture_checks.checked_data_signature` 与 `checked_spec_version` 实时得出 6 态新鲜度 `FreshnessStatus`（`unchecked`/`fresh`/`stale_data`/`stale_spec`/`stale_both`/`dataset_removed`）。

### 5.5 权限隔离双端契约（Web + Worker）

- Web 入口与纯 DB 查询通过 `rdp.storage_access.acl` 实施 `none`/`read`/`read_write` 彻底隔离（含存储根列表、数据集浏览与直访、筛选候选与计数、原文件查看器、模型权重与准入清单导出）；
- Worker 在作业执行前经 `rdp.jobs._acl` 重验提交人账号与最新存储根 ACL，防止排队期间权限被收回后越权读写。

---

## 6. 前端路由、`.app-menu` 与 `HealthPage` 布局契约

### 6.1 底部悬浮胶囊主菜单（`.app-menu`，`src/web/src/accounts/AccountLayout.tsx`）

- 维持暖色有机背景、顶部毛玻璃账号栏与底部悬浮珊瑚红胶囊主菜单（`.app-menu`），严守 ADR 0010（仅 antd + CSS 变量，不引入 Tailwind）。
- **`.app-menu` 仅新增 1 个主菜单入口**：`/models`（`模型与权重`），内部通过 URL Query `?tab=architectures|admission|weights` 在 3 个 Tab 间切换：
  1. `架构与规则`（管理默认存储设置、从 6 套预置模板创建/编辑/停用/启用架构、提交创建架构物理目录作业）；
  2. `数据准入矩阵`（按架构筛选数据集、批量快速抽样或深度全检、打开 L1/L2/L3 审核抽屉保存 `pipeline_decision`、导出经 ACL 过滤的 JSON 通过子集清单）；
  3. `权重仓库`（按放法 1 发起一层一级子目录扫描、预览候选与 `transferring` 防呆提示、一键入账与编辑关联架构/类型/训练数据集）。
- **其他既有页面升级与嵌入入口（不额外挤占 `.app-menu` 槽位）**：
  - `/storage-roots`（`存储根`）：升级为动态存储根热管理页，提供 5 项可视化只读挂载探针、新增/编辑热生效、按盘配人「访问权限」抽屉、「扫描忽略」抽屉、待处理路径迁移提醒横幅与输入根名二次确认解绑弹窗；
  - `/accounts`（`账号管理`）：新增按人配盘「存储权限」抽屉及新建成员弹窗内的「初始存储根权限」折叠配置；
  - `/datasets` 顶栏与 `/consistency` 面板：新增仅管理员可见的「一键扫描存储根」按钮与宽审阅抽屉（6 组差异、顶部批量设置数据来源、疑似移除默认不勾选）；
  - `/datasets/$id` 详情页：嵌入轻量卡片「模型架构准入与关联权重」（展示各架构准入结论、新鲜度与关联权重，支持快速提交检查、打开审核抽屉及跳转 `/models`）。

### 6.2 平台概览工作台（`src/web/src/HealthPage.tsx`）

- 在 `WORKBENCH_ENTRIES` 快捷入口网格中增补两张工作台卡片：
  - `模型与权重`（`/models`，标签 `模型准入`）：管理模型架构准入规范、多版本 LeRobot 数据核验矩阵与 NAS 权重台账；
  - `存储根`（`/storage-roots`，标签 `存储管理`）：查看挂载状态、用途与访问权限，管理员可检测挂载路径并免重启热登记存储根。

---

## 7. M0 → M1 → M2-A / M2-B → M3 交付验收状态

- **M0（公共底座）**：已落地（`a7e2e4e`）——8 张永久表冻结 DDL + `v0024_platform_v2_foundation.py` + `rdp.storage_access` 纯 DB 层 + `rdp.infra.fs_readonly` + 跨进程 `fcntl.flock` 导航锁 + 批前轻量快照与 `rdp restore-nav` + 分支中性 `rdp.jobs._lerobot_inspect`。
- **M1（F3 动态存储根与 ACL）**：已落地（`8098197`）——SQLite 热管理、5 项可视化只读挂载探针（`POST /api/storage-roots/probe`，5 秒超时绝不写盘）、同挂载点兄弟子目录继承、解绑影响评估与输入根名二次确认、Web + Worker 双端彻底隔离、`/storage-roots` 与 `/accounts` 双向权限抽屉。
- **M2-A（F1 一键扫描与动态同步）**：已落地（`39a7c9c`）——仅管理员 `storage_sync_scan` / `storage_sync_apply` 作业、`/datasets` 顶栏与 `/consistency` 面板宽审阅抽屉（6 组差异）、新增默认 `未知` + 顶部批量设置、同构拆合与严禁跨根合库、路径迁移折叠、三层动态排除、`prepare_locked` 保留人工标注与安全移入 `已移除/<dataset_id>_<name>/`。
- **M2-B（F2 模型架构准入与权重仓库）**：已落地——6 套内置预置模板（含 `LingBot-VLA v2` 与 LeRobot `0.3.x`–`0.6.x+`）、3 类模型作业（`model_arch_ensure_dir` / `model_weights_scan` / `dataset_arch_check`）、L1/L2/L3 核验与人工复核清单、`partial_pass` 与 ACL 过滤清单导出、`data_signature` 失效联动、放法 1 一级目录权重扫描与 `transferring` 防呆、`/models` 三 Tab 与 `/datasets/$id` 嵌入卡片。
- **M3（集成收口与文档转正）**：ADR `0014`–`0016` 已转正为 `accepted`，ADR `0005`/`0006`/`0009` 已追加修订记录，`.scratch/platform-v2/spec.md`、`GLOSSARY.md`、`brief/0022`、《使用手册》《导航层手册》《运维手册》《文档地图》与根目录 `README.md` 均已同步至已落地代码。
