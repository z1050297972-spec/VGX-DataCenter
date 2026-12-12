# VGX-DataCenter API 参考手册

本手册按业务列出 144 个 HTTP 接口，另列同源静态资源 `/lichtblick/{path:path}`。字段类型和约束可直接查阅 [OpenAPI](../../src/web/src/api/openapi.json) 和 [TypeScript 类型](../../src/web/src/api/schema.d.ts)。

[使用手册](使用手册.md) · [导航层手册](导航层手册.md) · [架构与数据流手册](架构与数据流手册.md) · [运维手册](运维手册.md)

### 目录

1. [系统、账号与审计](#1-系统账号与审计)
2. [存储盘、访问权限与批量同步](#2-存储盘访问权限与批量同步)
3. [数据集查询、回放与写入](#3-数据集查询回放与写入)
4. [作业、调度与监控](#4-作业调度与监控)
5. [工具运行与开源下载](#5-工具运行与开源下载)
6. [模型准入与权重](#6-模型准入与权重)
7. [机器人、采集词表与实时预览](#7-机器人采集词表与实时预览)
8. [枚举、嵌套模型与审计操作](#8-枚举嵌套模型与审计操作)

## 调用约定

1. 默认地址为 `http://<主机>:8600`，示例使用 `8601`。服务不开放在线接口文档，未知的 `/api` 路径返回 `404`。
2. 除 `GET /api/health` 与 `POST /api/auth/login` 外，请携带登录签发的 HttpOnly Cookie `rdp_session`。会话闲置 365 天过期，活跃请求自动续期。
3. 除 `GET`、`HEAD`、`OPTIONS` 外，请求须包含与服务协议、主机和端口一致的 `Origin`。登录同样需要，校验失败返回 `403`。
4. 单次请求体上限 16 MiB，完整作业参数的 UTF-8 JSON 上限为 1 MiB。排错时请保留 `X-Request-ID` 和响应中的 `error_id`。
5. 返回 `201` 或 `202` 且包含 `JobResponse` 时，表示作业已经提交。用 `GET /api/jobs/{job_id}` 查结果，用 `GET /api/jobs/{job_id}/log-chunk` 继续读取日志。

### `curl` 调用示例

以下示例先登录并查询列表，最后一条请求会实际提交统计作业。请先用有权访问的数据集编号替换示例编号。会话文件仅供当前用户使用，完成后请清理。

```bash
BASE="http://127.0.0.1:8601"
umask 077

# 1. 登录并保存会话 Cookie（写请求必须携带同源 Origin）
curl -fsS -c cookies.txt \
  -H "Origin: $BASE" \
  -H "Content-Type: application/json" \
  -d '{"login_name":"admin","password":"your-password"}' \
  "$BASE/api/auth/login"

# 2. 携带 Cookie 查询当前身份与数据集列表
curl -fsS -b cookies.txt "$BASE/api/auth/me"
curl -fsS -b cookies.txt "$BASE/api/datasets?limit=20&data_origin=open_source"

# 3. 发起写操作（同样需同时携带 Cookie 与 Origin）
curl -fsS -b cookies.txt -X POST \
  -H "Origin: $BASE" \
  -H "Content-Type: application/json" \
  -d '{"dataset_ids":["dataset-01"]}' \
  "$BASE/api/datasets/sizing"
```

### 统一错误响应（RFC 9457）

所有业务与系统错误均返回 `Content-Type: application/problem+json`，结构为 `ProblemResponse`：

```json
{
  "type": "about:blank",
  "title": "需要管理员权限",
  "status": 403,
  "detail": "当前账号无权执行此操作",
  "category": "input",
  "diagnostics": [],
  "error_id": "4f8b9c2a1e3d4c5b8a7f6e5d4c3b2a10"
}
```

| HTTP 状态码 | 触发场景 | 处理建议 |
|---:|---|---|
| `400` | 请求业务数据不合法或数据损坏 | 查看 `diagnostics` 中的规则与修改建议 |
| `401` | 未登录、会话过期或账号密码错误 | 重新登录（响应同时会清除无效 Cookie） |
| `403` | 成员访问管理员接口、无存储根权限，或写请求缺少/错填 `Origin` | 检查角色、存储根 ACL 或请求头 `Origin` |
| `404` | 目标资源不存在（或被存储根 ACL 隐藏） | 核对编号或确认账号权限范围 |
| `409` | 状态冲突（如预览已过期、重名冲突、锁超时） | 刷新当前状态或重新生成预览后重试 |
| `413` | 请求体超过 `16 MiB` | 拆小批量提交或减少单次载荷 |
| `422` | 路径、查询或请求体参数类型/范围不合格 | 按接口参数规范修正（出于安全不回显原值） |
| `429` | 请求受限（如保存清单过于频繁） | 按响应头 `Retry-After`（秒）等待后重试 |
| `502` | 外部依赖失败（如挂载超时、密码哈希排队超时） | 检查磁盘/网络状态后重试 |
| `500` | 平台内部程序缺陷 | 响应不含 traceback；用 `error_id` 调 `GET /api/errors/{error_id}` 排障 |

### 阅读约定

- **权限列**：`公开` 表示免登录；`登录` 表示任意已登录账号可调（凡涉及存储根或数据集的接口自动按账号 ACL 过滤）；`管理员` 表示仅限 `administrator` 角色。
- **可选字段**可以省略。只有类型明确允许 `null` 时才可传空值。对于 `PATCH`，省略字段和显式传 `null` 可能产生不同结果。

## 1. 系统、账号与审计

> 相关代码见 [账号](../../src/rdp/api/accounts.py)、[审计](../../src/rdp/api/audit.py)、[错误查询](../../src/rdp/api/error_details.py)和[健康检查](../../src/rdp/api/health.py)。

### 1.1 健康、版本与报错查询（3 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/health` | 公开 | 确认 Web 服务是否可用，返回 `200 HealthResponse`（`{"status": "ok"}`） |
| `GET` | `/api/version` | 登录 | 返回当前运行实例版本快照（`200 VersionResponse`） |
| `GET` | `/api/errors/{error_id}` | 登录 | 按报错编号查询完整错误报告与堆栈（`200 ErrorRecord`） |

- **`GET /api/errors/{error_id}`**
  - 路径参数：`error_id`（必填，字符串，32 位请求 UUID hex 或正整数作业编号）。

### 1.2 登录与个人会话（4 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `POST` | `/api/auth/login` | 公开 | 校验凭据并签发 `rdp_session` Cookie（`200 AccountResponse`） |
| `POST` | `/api/auth/logout` | 登录 | 撤销当前会话并清除 Cookie（`204`） |
| `GET` | `/api/auth/me` | 登录 | 返回当前登录账号信息与是否建议改密（`200 AccountResponse`） |
| `POST` | `/api/auth/password` | 登录 | 本人修改密码、轮换当前 Cookie 并使其他会话失效（`200 AccountResponse`） |

- **`POST /api/auth/login`** 请求体（JSON）：
  - `login_name`（必填，字符串，3–32 位，小写字母开头，仅含小写字母/数字/`_ . -`）
  - `password`（必填，字符串，4–128 字符）
- **`POST /api/auth/password`** 请求体（JSON）：
  - `current_password`（必填，字符串，4–128 字符）
  - `new_password`（必填，字符串，4–128 字符）

### 1.3 账号管理与存储授权（8 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/accounts` | 管理员 | 按内部编号游标分页列出全部账号（`200 AccountListResponse`） |
| `POST` | `/api/accounts` | 管理员 | 新建账号并可选初始化存储根权限（`201 AccountResponse`） |
| `DELETE` | `/api/accounts/{account_id}` | 管理员 | 永久删除账号，历史日志操作人姓名快照保留（`204`） |
| `POST` | `/api/accounts/{account_id}/password` | 管理员 | 重置指定账号密码并撤销其全部旧会话（`200 AccountResponse`） |
| `PATCH` | `/api/accounts/{account_id}/role` | 管理员 | 修改角色，禁止将最后一名启用中的管理员降级为普通成员（`200 AccountResponse`） |
| `PATCH` | `/api/accounts/{account_id}/status` | 管理员 | 启用或停用账号，停用时立即撤销全部会话（`200 AccountResponse`） |
| `GET` | `/api/accounts/{account_id}/storage-permissions` | 管理员 | 按账号视角查询对全部存储根的访问权限（`200 AccountStoragePermissionsResponse`） |
| `PUT` | `/api/accounts/{account_id}/storage-permissions` | 管理员 | 按账号视角批量修改普通成员的存储根权限，不允许修改管理员权限（`200 AccountStoragePermissionsResponse`） |

- **共用路径参数**：`account_id`（必填，正整数字符串，最多 19 位）。
- **`GET /api/accounts`** 查询参数：`after_id`（游标，默认 `"0"`）。
- **`POST /api/accounts`** 请求体（JSON）：
  - `login_name`（必填，3–32 位）、`password`（必填，4–128 位）、`display_name`（必填，1–64 字符）、`role`（必填，`Role`）
  - `initial_storage_permissions`（对象，键为存储根名，值为 `StoragePermission`）
- **`POST /api/accounts/{account_id}/password`** 请求体：`password`（必填，4–128 位）。
- **`PATCH /api/accounts/{account_id}/role`** 请求体：`role`（必填，`Role`）。
- **`PATCH /api/accounts/{account_id}/status`** 请求体：`status`（必填，`AccountStatus`）。
- **`PUT /api/accounts/{account_id}/storage-permissions`** 请求体：`permissions`（必填，对象，键为存储根名，值为 `StoragePermission`）。

### 1.4 操作审计、登录日志与保留期（4 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/audit/operations` | 管理员 | 按时间、操作人、目标账号、类型与结果筛选操作日志（`200 OperationListResponse`） |
| `GET` | `/api/audit/logins` | 管理员 | 按时间、账号、事件种类与结果筛选登录日志（`200 LoginListResponse`） |
| `GET` | `/api/audit/retention` | 管理员 | 读取操作日志与登录日志的共同保留天数（`200 RetentionPayload`） |
| `PUT` | `/api/audit/retention` | 管理员 | 保存共同保留天数并同事务写入审计日志（`200 RetentionPayload`） |

- **`GET /api/audit/operations`** 与 **`GET /api/audit/logins`** 共用查询参数：
  - `start` / `end`（ISO 8601 时间，前闭后开）、`account_id`（操作人账号编号）、`cursor`（分页游标）、`limit`（整数，1–100，默认 `100`）
  - 操作日志额外支持：`operation`（`OperationType`）、`result`（`OperationResult`）、`target_account_id`（目标账号编号）
  - 登录日志额外支持：`kind`（`LoginKind`）、`result`（`LoginResult`）
- **`PUT /api/audit/retention`** 请求体：`days`（必填，整数，`7..365`）。

---

## 2. 存储盘、访问权限与批量同步

> 源码：[`storage.py`](../../src/rdp/api/storage.py) · [`storage_sync.py`](../../src/rdp/api/storage_sync.py)

### 2.1 存储盘登记与挂载检查（7 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/storage-roots` | 登录 | 返回当前账号可见存储根的实时挂载状态（对成员隐藏 UUID / NFS 原始来源，`200 StorageRootsResponse`） |
| `GET` | `/api/storage-roots/host-mounts` | 管理员 | 列出宿主机全部外部 `ext4` / `nfs` / `nfs4` 挂载点及登记状态（`200 HostMountsResponse`） |
| `POST` | `/api/storage-roots/probe` | 管理员 | 对候选路径执行 5 项只读检测（5 秒超时，绝不写盘，`200 StorageProbeResponse`） |
| `POST` | `/api/storage-roots` | 管理员 | 登记存储盘、初始化权限并触发重新扫描，无需重启（`201 StorageRootMutationResponse`） |
| `GET` | `/api/storage-roots/{name}/impact` | 管理员 | 评估编辑或解绑指定存储根前的影响范围与挂载指纹（`200 StorageRootImpactResponse`） |
| `PATCH` | `/api/storage-roots/{name}` | 管理员 | 更新存储根配置（重要变更需核对盘名，切为只读后自动收紧权限，修改路径会记录迁移并触发重新扫描，`200 StorageRootMutationResponse`） |
| `DELETE` | `/api/storage-roots/{name}` | 管理员 | 解绑存储根配置（绝不删除磁盘真实文件）并触发重扫（`200 DeleteStorageRootResponse`） |

- **`POST /api/storage-roots/probe`** 请求体（JSON）：
  - `path`（必填，绝对路径，1–1024 字符）
  - `writable`（布尔，默认 `false`，是否按可写用途检验）
  - `exclude_root_name`（字符串，编辑已有存储根时排除自身防冲突误报）
- **`POST /api/storage-roots`** 请求体（JSON）：
  - `name`（必填，1–64 字符，小写字母开头，仅含小写字母/数字/下划线）、`path`（必填，绝对路径）
  - `mount_point`（可选，祖先挂载点，用于同 NAS 兄弟子目录继承）
  - `uuid` / `nfs_export`（互斥，分别对应 ext4 分区 UUID 或 NFS 导出源）
  - `writable`（布尔，默认 `false`）、`usage_kind`（`StorageUsageKind`，默认 `dataset`）
  - `default_member_permission`（`StoragePermission`，默认 `read`）、`member_permissions`（按成员 ID 覆盖的权限映射）
  - `acknowledge_local_dir`（布尔，确认将非独立挂载的普通本地目录作为存储根）
- **`PATCH /api/storage-roots/{name}`**
  - 路径参数：`name`（必填，存储根名）。
  - 请求体：上述配置字段均可选；若涉及路径或写许可等高危修改，需携带 `confirm_root_name` 且与该存储根名称 `name` 一致。
- **`DELETE /api/storage-roots/{name}`**
  - 路径参数：`name`（必填）；查询参数：`confirm_name`（高危二次确认根名）。

### 2.2 按盘授权、路径迁移与扫描忽略（6 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/storage-roots/{name}/permissions` | 管理员 | 按存储根视角查看全部账号的生效权限（`200 RootPermissionsResponse`） |
| `PUT` | `/api/storage-roots/{name}/permissions` | 管理员 | 按存储根批量更新成员访问权限（`200 RootPermissionsResponse`） |
| `POST` | `/api/storage-roots/{name}/path-migration/dismiss` | 管理员 | 关闭该存储根待处理的路径迁移提醒（`200 PendingPathMigrationResponse`） |
| `GET` | `/api/storage-roots/{name}/scan-ignores` | 管理员 | 读取该存储根的动态扫描忽略相对路径列表（`200 ScanIgnoresResponse`） |
| `POST` | `/api/storage-roots/{name}/scan-ignores` | 管理员 | 新增一条扫描忽略相对路径（`201 ScanIgnoreEntryResponse`） |
| `DELETE` | `/api/storage-roots/{name}/scan-ignores/{ignore_id}` | 管理员 | 删除指定编号的扫描忽略项（`204`） |

- **共用路径参数**：`name`（必填，存储根名）；删除忽略项另带 `ignore_id`（必填，整数）。
- **`PUT /api/storage-roots/{name}/permissions`** 请求体：`permissions`（必填，对象，键为账号 ID，值为 `StoragePermission`）。
- **`POST /api/storage-roots/{name}/scan-ignores`** 请求体：`rel_path`（必填，相对路径，1–1024 字符）。

### 2.3 扫描存储盘与应用变更（4 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `POST` | `/api/storage-sync/scan` | 管理员 | 提交只读扫描存储盘作业（`201 JobResponse`） |
| `GET` | `/api/storage-sync/scans/latest` | 管理员 | 查询最近一次扫描作业状态、进度与预览报告（`200 StorageSyncScanResultResponse`） |
| `GET` | `/api/storage-sync/scans/{job_id}` | 管理员 | 按作业编号查询指定扫描的状态与报告（`200 StorageSyncScanResultResponse`） |
| `POST` | `/api/storage-sync/apply` | 管理员 | 提交审阅勾选结果，在写锁内批量同步导航层（`201 JobResponse`） |

- **`POST /api/storage-sync/scan`** 请求体（可选 JSON）：`root_names`（字符串数组，留空表示扫描全部在线数据集/混合存储根）。
- **`GET /api/storage-sync/scans/{job_id}`** 路径参数：`job_id`（必填，扫描作业编号）。
- **`POST /api/storage-sync/apply`** 请求体（JSON）：
  - `scan_job_id`（必填，对应的成功扫描作业编号）
  - `items`（必填，`ApplyItemSelection[]`，1–2000 项，字段详见[附录 8.2](#82-关键嵌套数据模型)）
  - `batch_data_origin`（可选，为本次批量新增项统一指定默认数据来源）

---

## 3. 数据集查询、回放与写入

> 源码：[`datasets/__init__.py`](../../src/rdp/api/datasets/__init__.py) · [`creation.py`](../../src/rdp/api/datasets/creation.py) · [`fields.py`](../../src/rdp/api/datasets/fields.py) · [`file_viewer.py`](../../src/rdp/api/file_viewer.py) · [`navigation.py`](../../src/rdp/api/navigation.py) · [`navigation_writes.py`](../../src/rdp/api/navigation_writes.py) · [`classification.py`](../../src/rdp/api/classification.py) · [`lineage.py`](../../src/rdp/api/lineage.py)

### 3.1 列表、分类统计、详情与目录体检（5 端点）

每套数据对应一个 `数据集/<数据集名>` 相对路径。`/datasets` 的「分类导览」与「场景 × 任务分布表」共用统计结果。页面切换视角无需改变数据路径。

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/datasets` | 登录 | 按条件分页查询，`200 DatasetListResponse` |
| `GET` | `/api/datasets/filters` | 登录 | 获取当前账号可见范围内的分类、格式和容量统计，`200 DatasetFilterOptions` |
| `GET` | `/api/datasets/detail` | 登录 | 按 `entry_path` 读取登记信息、14 项说明、链接、采集信息和血缘，`200 DatasetDetailResponse` |
| `GET` | `/api/datasets/subtasks` | 登录 | 按 `entry_path` 读取结构化 `子任务.json` 原文，`200 text/plain` |
| `GET` | `/api/datasets/panel` | 登录 | 获取最近一次目录体检结果，可用 `dataset_id` 限定范围，`200 DatasetPanelResponse` |

**从分类统计进入列表**

1. 读取 `/api/datasets/filters`。`total_datasets`、`total_known_bytes` 是可见总套数和已统计字节数。`scenes[]` 中的 `dataset_count`、`known_bytes` 用于场景卡片。`scene_task_counts[场景编码][任务编码]` 用于任务标签和交叉表，缺项按 0 展示。多个格子可能包含同一套数据。
2. 使用 `GET /api/datasets?scene=lab&tasks=fold&format=lerobot%3A3.0&limit=20` 查询实验室中标有「折叠」且包含 LeRobot 3.0 的数据。列表返回 `items`、`total`、`offset`、`limit` 和 `indexed_at`。
3. 取列表项的 `canonical_entry_path`，经 URL 编码后作为必填的 `entry_path` 传给详情或子任务接口。原文件和模型接口改用永久编号 `dataset_id`。网页子任务记事本保存在 `subtask_notes`，与结构化子任务文件分开。

| 列表查询参数 | 取值与规则 |
|---|---|
| `q` | 最多 200 字符，不区分大小写，匹配名称、编号、路径、型号、场景或任务 |
| `scene`、`tasks` | 场景单选，任务多选时重复传参，如 `tasks=fold&tasks=pick_place`，要求全部命中。`unlabeled` 需单独使用。内置值包括 `lab` 和 `multi_task` |
| `format` | `lerobot` 匹配所有版本，`lerobot:3.0` 指定版本。其他值可从 `filters.formats[].value` 读取，`unlabeled` 表示未标注 |
| `robot_model`、`storage_root` | 分别按机型和存储盘名称筛选，支持 `unlabeled` |
| `fps`、`data_origin` | 正整数帧率或 `unknown`，来源使用 `DataOrigin` 枚举 |
| `collection_status` | `planned`、`collecting`、`done` 或 `unlabeled` |
| `collection_method`、`collection_purpose`、`collection_robot` | 采集方式、用途和机器人的正整数编号字符串或 `unlabeled` |
| `entry_path` | 按完整目录分量匹配相对路径前缀 |
| `offset`、`limit` | 偏移量 `0..10000`，默认 0。每页 `1..100` 条，默认 100 |

不同条件取交集。列表和详情的 `formats[]` 返回 `code`、`name`，由 `原始路径.json` 的 `sources[]` 按格式和版本汇总。一个数据集可同时包含 LeRobot 2.1、LeRobot 3.0、MCAP、压缩归档或 HDF5。

### 3.2 偏好设置、分类词表与重新检查（6 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/datasets/layout` | 登录 | 读取当前账号保存的页面布局偏好（`200 LayoutResponse`） |
| `PUT` | `/api/datasets/layout` | 登录 | 保存当前账号的跨会话布局（`200 LayoutResponse`） |
| `POST` | `/api/datasets/classification-vocabulary` | 登录 | 新增或更新预建自定义场景/任务词表项（`200 DatasetFilterOptions`） |
| `DELETE` | `/api/datasets/classification-vocabulary` | 登录 | 删除指定预建自定义场景/任务词表项（`200 DatasetFilterOptions`） |
| `POST` | `/api/datasets/{dataset_id}/rescan` | 登录 | 提交单个数据集的重新检查与索引刷新作业（`201 JobResponse`） |
| `POST` | `/api/datasets/sizing` | 登录 | 提交全量、单个或批量数据集大小统计作业（`201 JobResponse`） |

- **`PUT /api/datasets/layout`** 请求体：`layout`（必填，`"A"` / `"B"` / `"C"`）。此兼容接口与页面的 `view_mode=guide`、`view_mode=matrix` 分开。
- **`POST /api/datasets/classification-vocabulary`** 请求体：`kind`（必填，`"scene"` / `"tasks"`）、`code`（必填，1–128 字符）、`name`（显示名）。
- **`DELETE /api/datasets/classification-vocabulary`** 查询参数：`kind`（必填）、`code`（必填）。
- **`POST /api/datasets/{dataset_id}/rescan`** 路径参数：`dataset_id`（必填，1–256 字符）。
- **`POST /api/datasets/sizing`** 请求体：`dataset_id`（单个）或 `dataset_ids`（批量字符串数组）；均不传表示全量统计。

### 3.3 原文件浏览与 Episode 同步回放（6 端点）

> 读取前核对数据集、链接和存储盘读取权限。`path` 相对于链接目标，不能传入主机绝对路径。

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/datasets/{dataset_id}/files` | 登录 | 分页列出已登记链接目录内的子目录与文件（`200 FilePage`） |
| `GET` | `/api/datasets/{dataset_id}/file` | 登录 | 读取普通文件原字节流，支持 HTTP `Range`（`200` / `206 octet-stream` / `416`） |
| `GET` | `/api/datasets/{dataset_id}/parquet` | 登录 | 预览 Parquet 文件 Schema 与有界样本行（`200 ParquetPage`） |
| `GET` | `/api/datasets/{dataset_id}/video-info` | 登录 | 探测视频编码格式与总时长，供前端决定播放方式（`200 VideoInfo`） |
| `GET` | `/api/datasets/{dataset_id}/video` | 登录 | 将指定时间段视频实时转码为浏览器可播 H.264 分片 MP4（`200 video/mp4`） |
| `GET` | `/api/datasets/{dataset_id}/episode` | 登录 | 读取 LeRobot 3.0 单集的相机片段、任务指令和一维轨迹，`200 EpisodeInspectView` |

回放时，`path` 指向具体 LeRobot 子集。`episode_index` 默认 0，上限 10000000。可用 `feature_key` 和 `dim_index`（默认 0，上限 512）选择轨迹。返回的 `cameras`、`points`、`fps` 和 `duration_s` 用于同步时间游标，`non_finite_count` 为非有限值帧数。视频内容由文件或转码接口另行提供。

- **共用参数**：
  - 路径参数：`dataset_id`（必填，1–256 字符）
  - 查询参数：`link_name`（必填，1–255 字符）、`path`（相对路径，默认空串，最长 4096 字符）
- **分页参数**（`/files`、`/file`、`/parquet`、`/video-info`）：
  - `offset`（整数，`0..10000000`，默认 `0`）
  - `limit`（`/parquet` 为 `1..200` 默认 `200`；其余为 `1..500` 默认 `100`）
- **`GET /api/datasets/{dataset_id}/video`** 专属查询参数：
  - `path`（必填，视频相对路径）、`start_s`（起始秒数，`≥ 0`，默认 `0`）、`duration_s`（片段时长秒数，`≤ 300`，默认 `60`）

### 3.4 新增数据集与建链：两阶段写入（5 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/datasets/creation-options` | 登录 | 返回可选数据来源与缺少元数据时可选的格式（`200 CreationOptions`） |
| `POST` | `/api/datasets/creation-previews` | 登录 | 提交新增数据集的只读预览作业（`201 JobResponse`） |
| `POST` | `/api/datasets/link-previews` | 登录 | 提交已有数据集新增软链接的只读预览作业（`201 JobResponse`） |
| `GET` | `/api/datasets/creation-previews/{preview_job_id}` | 登录 | 读取成功生成的创建或建链预览报告（`200 CreationPreviewView`） |
| `POST` | `/api/datasets/creation-writes` | 登录 | 确认预览并提交 `nav_write_apply` 正式写入导航层（`201 JobResponse`） |

- **`POST /api/datasets/creation-previews`** 请求体（JSON）：
  - `dataset_name`（必填，单层目录名）、`data_origin`（必填，用创建选项中的中文来源值，如 `开源下载`，与查询参数的 `open_source` 区分）
  - `link`（`FirstLink` 首个软链接，仅填写了计划地址且状态为 `planned` 的采集任务可省略）、`information`（`DatasetInformation`）、`collection`（`CollectionInformation`）、`auto_apply`（布尔，预览通过后自动提交写入）
- **`POST /api/datasets/link-previews`** 请求体（JSON）：
  - `dataset_id`（必填）、`link`（必填，`FirstLink`）
  - `complete_planned_collection`（布尔，建链同时将「计划中」的采集任务标记为已完成）、`auto_apply`（布尔）
- **`POST /api/datasets/creation-writes`** 请求体（JSON）：
  - `preview_job_id`（必填，预览作业 ID）、`acknowledged_queue_job_ids`（字符串数组，上限 10000，确认已知的并发排队写作业）

建链后由平台识别数据块格式。缺少可识别元数据时，可提供 `link.fallback_format`。确认写入只提交预览编号和已知排队作业编号。成功创建的资料位于 `<nav_root>/数据集/<数据集名>/`。

### 3.5 字段编辑、改指向、分类维护与血缘登记（9 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/datasets/{dataset_id}/editable-fields` | 登录 | 分页读取登记文件的可编辑字段与当前 SHA-256（`200 EditableFieldsPage`） |
| `POST` | `/api/navigation/fields/preview` | 登录 | 提交字段编辑只读预览作业（`201 JobResponse`） |
| `POST` | `/api/navigation/fields/previews/{job_id}/apply` | 管理员 | 确认字段预览并提交写入，过期需重新预览（`201 JobResponse`） |
| `POST` | `/api/datasets/repoint-previews` | 登录 | 提交单个数据集软链接前缀改指向的只读预览（`201 JobResponse`） |
| `GET` | `/api/navigation/previews/{job_id}` | 登录 | 读取通用导航写入预览报告（`200 NavigationPreviewResponse`） |
| `POST` | `/api/navigation/writes` | 登录 | 确认改指向预览并提交 `nav_write_apply`（`201 JobResponse`） |
| `POST` | `/api/navigation/classification/remove/preview` | 登录 | 提交指定场景或任务值的全局删除预览（`201 JobResponse`） |
| `POST` | `/api/navigation/classification/rename/preview` | 登录 | 提交指定场景或任务值的全局重命名或合并预览（`201 JobResponse`） |
| `POST` | `/api/navigation/lineage/preview` | 登录 | 提交人工转换血缘登记或删除预览（`201 JobResponse`） |

- **`GET /api/datasets/{dataset_id}/editable-fields`**
  - 路径参数：`dataset_id`（必填）。
  - 查询参数：`document`（必填，`数据集信息.json` / `子任务.json` / `原始路径.json`）、`offset`（默认 `0`）、`limit`（`1..20`，默认 `20`）。
- **`POST /api/navigation/fields/preview`** 请求体：`dataset_id`（必填）、`changes`（必填，`FieldEdit[]`，1–64 项）、`auto_apply`。
- **`POST /api/datasets/repoint-previews`** 请求体：`dataset_id`（必填）、`old_prefix`（必填）、`new_prefix`（必填）、`auto_apply`。
- **`POST /api/navigation/writes`** 请求体：`preview_job_id`（必填）、`acknowledged_queue_job_ids`（字符串数组）。
- **`POST /api/navigation/classification/remove/preview`** 请求体：`kind`（必填，`"scene"` / `"tasks"`）、`value`（必填）、`auto_apply`。
- **`POST /api/navigation/classification/rename/preview`** 请求体：`kind`（必填，`"scene"` / `"tasks"`）、`value`（必填，1–128 字符）、`target_value`（必填，1–128 字符）、`auto_apply`。
- **`POST /api/navigation/lineage/preview`** 请求体：`dataset_id`（必填）、`action`（必填，`"add"` / `"remove"`）、`input_dataset_ids`（上游数据集数组，最多 8 个）、`note`（备注）、`record_id`（删除时指定记录编号）、`auto_apply`。

跨页批量修改分类复用字段编辑接口，按数据集提交。`scene`、`tasks` 使用数组，`subtask_notes` 使用多行字符串。第 4 项大小由系统统计。`auto_apply=true` 时，预览成功后自动提交写入作业。请跟踪写入作业的最终结果。

手动确认时，新建、建链使用 `creation-writes`，改指向使用 `/api/navigation/writes`。这两类专用接口会核验已保存的预览和访问权限。字段编辑的手动确认及通过 `POST /api/jobs` 直接提交 `nav_write_apply` 需要管理员权限。

### 3.6 写入中断后的核查与确认（2 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/navigation/recovery-block` | 登录 | 读取待核对的恢复失败记录（`200 RecoveryBlockResponse`） |
| `POST` | `/api/navigation/recovery-block/acknowledge` | 管理员 | 核查修复后确认处理结果，归档写入日志并记录操作（`200 AcknowledgeResponse`） |

---

## 4. 作业、调度与监控

> 源码：[`jobs.py`](../../src/rdp/api/jobs.py) · [`monitoring.py`](../../src/rdp/api/monitoring.py)

### 4.1 作业提交、控制与流式日志（9 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/jobs` | 登录 | 按状态、类型与关键词筛选，按编号倒序游标分页（`200 JobListResponse`） |
| `POST` | `/api/jobs` | 登录 | 通用作业提交入口，按所选作业类型校验最低角色（`201 JobResponse`） |
| `POST` | `/api/jobs/example` | 登录 | 提交「示例：数数」演示作业（`201 JobResponse`） |
| `POST` | `/api/jobs/batch-cancel` | 登录 | 批量取消排队或运行中的作业，自动跳过已结束的作业（`200 BatchCancelResponse`） |
| `GET` | `/api/jobs/{job_id}` | 登录 | 查询单个作业状态、进度、分配的 GPU 编号列表 `gpu_indices`、等待原因与结果（`200 JobResponse`） |
| `POST` | `/api/jobs/{job_id}/cancel` | 登录 | 请求取消指定作业（`200 JobResponse`） |
| `POST` | `/api/jobs/{job_id}/resubmit` | 登录 | 基于已终态作业重新提交，保留 `resubmitted_from` 来源（`201 JobResponse`） |
| `GET` | `/api/jobs/{job_id}/log` | 登录 | 读取指定作业的有界日志尾部快照（`200 JobLogResponse`） |
| `GET` | `/api/jobs/{job_id}/log-chunk` | 登录 | 按字节偏移量增量读取实时日志分片（`200 JobLogChunkResponse`） |

- **`GET /api/jobs`** 查询参数：
  - `state`（`JobState`）、`type_name`（作业类型键）、`q`（关键词）、`exclude_subjobs`（布尔，默认 `false`）、`cursor`（游标）、`limit`（`1..100`，默认 `100`）
- **`POST /api/jobs`** 请求体：`type_name`（必填，1–64 字符）、`parameters`（必填，JSON 对象，严禁含密码/令牌/私钥等秘密字段）。
- **`POST /api/jobs/batch-cancel`** 请求体：`job_ids`（必填，字符串数组，1–200 项）。
- **`POST /api/jobs/example`** 请求体：`steps`（必填，`1..10000`）、`interval_ms`（必填，`0..60000`）、`failed_steps` / `warning_steps`（整数数组）、`abort_at_step`（整数）。
- **`GET /api/jobs/{job_id}/log-chunk`** 查询参数：`offset`（字节偏移，`≥ 0`，默认 `0`）、`limit_bytes`（本次最大字节数，`1..65536`，默认 `65536`）。

### 4.2 Worker 调度与系统网络监控（6 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/worker/status` | 登录 | 基于 15 秒心跳阈值返回 Worker 在线判定（`200 WorkerStatusResponse`） |
| `GET` | `/api/worker/scheduling` | 登录 | 返回各类并发上限、GPU 占用、导航写锁与每日定时计划（`200 SchedulingResponse`） |
| `GET` | `/api/monitoring/resources` | 登录 | 返回本机 CPU/内存/网卡速率，并合并 Worker 磁盘与 GPU 快照（`200 ResourceResponse`） |
| `GET` | `/api/monitoring/vpn` | 登录 | 返回本机 VPN 迹象与脱敏后的 Worker 代理地址（`200 VpnResponse`） |
| `GET` | `/api/monitoring/mirror` | 登录 | 读取 Worker 最近一次 `hf-mirror.com` 连通性检查结果（`200 MirrorResponse`） |
| `POST` | `/api/monitoring/mirror/check` | 登录 | 触发 Worker 异步探测镜像站，不创建作业（`202 MirrorCheckResponse`） |

> 本小节 6 个接口均无请求参数。

---

## 5. 工具运行与开源下载

> 源码：[`tools.py`](../../src/rdp/api/tools.py) · [`download_tokens.py`](../../src/rdp/api/download_tokens.py)

`/downloads` 与终端共用 `rdp-dl`，预检与正式下载请求均使用 `mode="download"`。平台在线预检使用 `POST /api/tools/rdp-dl/preflight`，只读取远端版本、授权和文件清单，不占目标盘空间。正式下载使用 `POST /api/tools/rdp-dl/run`。完成校验后，入库或扫描同步会识别 `.download_receipt.json`。下载流程和六项保护见[使用手册](使用手册.md#14-开源下载)。

### 5.1 动态工具清单、运行与入库（7 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/tools` | 登录 | 读取 `<nav_root>/工具/` 清单并返回表单定义（含可选 `category` 分类与工具/模式级 `gpu_count`，`200 ToolListResponse`） |
| `POST` | `/api/tools/{tool_id}/preflight` | 登录 | 提交只读工具预检作业，可实时查看运行日志（`201 JobResponse`） |
| `POST` | `/api/tools/{tool_id}/run` | 登录 | 提交工具运行作业，按所选模式的 `requires_gpu` / `gpu_count` 分配普通队列或单/多卡 GPU；原位模式（`modifies_input=true` 且 `ingest_mode=none`）成功后自动刷新单数据集 `data_revision` 与 `data_signature`（`201 JobResponse`） |
| `GET` | `/api/tools/runs/{job_id}` | 登录 | 读取运行命令、工具溯源快照及暂存/已入库产物清单（`200 ToolRunDetailResponse`） |
| `POST` | `/api/tools/runs/{job_id}/ingest` | 登录 | 将暂存产物在同一存储盘内直接改名入库，登记数据集和血缘（`201 JobResponse`） |
| `POST` | `/api/tools/runs/{job_id}/resume` | 登录 | 基于失败或取消的作业原地续跑，复用原暂存与临时目录（`201 JobResponse`） |
| `POST` | `/api/tools/runs/{job_id}/cleanup` | 登录 | 清理某次工具运行残留的暂存区与本机 `tool-scratch`（`201 JobResponse`） |

- **`POST /api/tools/{tool_id}/preflight`** 请求体（JSON）：
  - `mode`（运行模式键）、`dataset_id` / `link_name` / `input_path`（输入源定位，工具声明 `requires_input = false` 如 `rdp-dl` 时可省略）、`params`（工具自定义参数对象）
- **`POST /api/tools/{tool_id}/run`** 请求体（JSON）：
  - 除上述 `preflight` 字段外，增加：
    - `output_root`（目标可写存储盘名称，无输出模式可省略）
    - `target_dir`（入库相对目录，默认 `"转换"`，1–512 字符）
    - `dataset_name`（自定义入库数据集名）、`ingest_mode`（入库模式）、`auto_ingest`（布尔，成功后自动入库）
- **`POST /api/tools/runs/{job_id}/ingest`** 请求体（JSON）：
  - `items`（`ToolIngestItem[]`，留空表示全部入库，支持指定改名避免重名冲突）
  - `target_dir`（可选，覆盖入库目标相对目录）

### 5.2 Hugging Face 下载凭据管理（3 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/downloads/token` | 管理员 | 查询状态目录中是否已配置 HF Token，绝不回显明文（`200 TokenState`） |
| `PUT` | `/api/downloads/token` | 管理员 | 将 Token 原子写入 `0600` 私有文件并写审计（`200 TokenState`） |
| `DELETE` | `/api/downloads/token` | 管理员 | 清除已保存的 HF Token（`200 TokenState`） |

- **`PUT /api/downloads/token`** 请求体：`token`（必填，敏感字符串）。

---

## 6. 模型准入与权重

> 源码：[`models.py`](../../src/rdp/api/models.py) · [`model_schemas.py`](../../src/rdp/api/model_schemas.py)

需要核验训练数据时，为 LingBot-VLA v2 等策略架构配置规则。Qwen、FLUX、SAM 等通用模型可直接登记为独立模型（`arch_id = null`），无需创建准入架构。

### 6.1 默认设置、模板与架构管理（10 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/models/settings` | 登录 | 读取全局默认模型权重存储根与基础相对目录（`200 ModelSettingsView`） |
| `PUT` | `/api/models/settings` | 管理员 | 更新全局默认模型权重存储设置（`200 ModelSettingsView`） |
| `GET` | `/api/models/templates` | 登录 | 返回 6 套内置架构模板，含 `LingBot-VLA v2` 与 LeRobot 各版本（`200 ModelTemplatesResponse`） |
| `GET` | `/api/models/architectures` | 登录 | 列出模型架构及当前账号可见的权重汇总（`200 ModelArchitecturesResponse`） |
| `POST` | `/api/models/architectures` | 管理员 | 新建模型架构，支持空白、套用模板或克隆（`201 ModelArchitectureView`） |
| `GET` | `/api/models/architectures/{arch_id}` | 登录 | 读取单个模型架构详情与完整检测规范（`200 ModelArchitectureView`） |
| `DELETE` | `/api/models/architectures/{arch_id}` | 管理员 | 仅当无关联权重和活跃作业时删除架构及准入记录。保留磁盘目录和文件，`200 DeleteModelArchitectureResult`，`deleted_check_count` 表示删除的检查记录数 |
| `PATCH` | `/api/models/architectures/{arch_id}` | 管理员 | 更新架构信息；修改 `check_spec` 自动递增 `spec_version`（`200 ModelArchitectureView`） |
| `POST` | `/api/models/architectures/{arch_id}/retire` | 管理员 | 停用架构，绝不删除磁盘目录（`200 ModelArchitectureView`） |
| `POST` | `/api/models/architectures/{arch_id}/reactivate` | 管理员 | 重新启用已停用架构（`200 ModelArchitectureView`） |

- **`PUT /api/models/settings`** 请求体：`default_storage_root_name`、`default_base_rel_dir`。
- **`GET /api/models/architectures`** 查询参数：`include_retired`（布尔，默认 `false`）。
- **`POST /api/models/architectures`** 请求体（JSON）：
  - `slug`（必填，1–64 字符，小写字母开头，含字母/数字/`_`/`-`）、`name`（必填，1–64 字符）、`description`
  - 目录绑定：`storage_root_name`、`base_rel_dir`、`weights_rel_dir`、`inherit_default_storage`（默认 `true`）
  - 规则来源：`template_id`（套用预置模板）、`clone_from_arch_id`（克隆已有架构）、`check_spec`（自定义 `CheckSpec`）
- **`PATCH /api/models/architectures/{arch_id}`** 请求体：`name`、`description`、`storage_root_name`、`base_rel_dir`、`weights_rel_dir`、`check_spec`（均可选）。

### 6.2 数据准入矩阵、检测、人工复核与清单导出（9 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `POST` | `/api/models/architectures/{arch_id}/ensure-dir` | 登录* | 创建架构物理目录，需权重根 `read_write` 或管理员（`202 JobResponse`） |
| `GET` | `/api/models/architectures/{arch_id}/admission-matrix` | 登录 | 获取架构下全部可见数据集的准入矩阵与检查结果是否过期的标记（`200 AdmissionMatrixResult`） |
| `POST` | `/api/models/architectures/{arch_id}/checks` | 登录 | 批量提交准入检查，`202 JobResponse`。检查结束后再读取报告 |
| `POST` | `/api/models/architectures/{arch_id}/checks/auto-review` | 登录 | 对可见、已检查且待审核的记录执行初审，`dataset_ids` 可选，最多 500 个，`200 AutoReviewResult` |
| `GET` | `/api/models/architectures/{arch_id}/checks/{dataset_id}` | 登录 | 查看单数据集在指定架构下的完整检测报告与复核态（`200 DatasetArchCheckView`） |
| `PUT` | `/api/models/architectures/{arch_id}/checks/{dataset_id}/review` | 登录 | 保存 L3 人工复核清单与放行结论（`200 DatasetArchCheckView`） |
| `GET` | `/api/models/architectures/{arch_id}/manifest` | 登录 | 导出已按账号存储权限过滤并按通过子集裁剪的清单 JSON（`200 PassedManifestExport`） |
| `POST` | `/api/models/architectures/{arch_id}/manifest/save` | 登录 | 将同口径通过清单原子保存至状态目录供训练脚本读取（`200 SavedManifestResponse`） |
| `GET` | `/api/models/datasets/{dataset_id}/summary` | 登录 | 数据集详情嵌入卡专用：返回各架构准入状态与关联权重（`200 DatasetModelSummary`） |

- **`GET /api/models/architectures/{arch_id}/admission-matrix`** 查询参数：
  - `only_stale`（布尔，默认 `false`，仅看过期项）、`include_removed`（默认 `false`）、`search`（关键词）
  - `auto_verdict`（`unchecked` / `pass` / `partial_pass` / `warning` / `fail` / `error`）
  - `pipeline_decision`（`pending_review` / `ready` / `needs_adaptation` / `rejected`）
- **`POST /api/models/architectures/{arch_id}/checks`** 请求体：`dataset_ids`（必填，1–200 个数据集 ID）、`deep`（布尔，默认 `false`）。
- **`PUT /api/models/architectures/{arch_id}/checks/{dataset_id}/review`** 请求体：`pipeline_decision`（必填）、`manual_checklist`（`ManualChecklistAnswer[]`）、`decision_note`（备注）。
- **`GET .../manifest`** 查询参数 / **`POST .../manifest/save`** 请求体：
  - `include_warn`（默认 `true`）、`only_ready`（默认 `false`）、`exclude_stale`（默认 `false`）；`GET` 另兼容 `only_ready_decision` 与 `only_fresh` 别名。

报告按必过基础项（L1）、质量预警项（L2）和人工核对清单（L3）组织。检查不完整时先处理读盘或覆盖问题。清单可用 `dataset_ids`、`subset_paths` 缩小范围。保存清单只写入服务器状态目录，不传输训练数据。网页可根据返回清单生成五列 `release-input.tsv`，`robot_config` 留给使用者填写。

### 6.3 独立模型与架构权重（9 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `POST` | `/api/models/weights/scan` | 登录* | 扫描独立模型目录的直接子目录，`202 JobResponse` |
| `GET` | `/api/models/weights/scan/latest` | 登录 | 按 `storage_root_name`、`base_rel_dir` 查询最近的独立模型扫描，`200 LatestWeightsScanResponse` |
| `POST` | `/api/models/architectures/{arch_id}/weights/scan` | 登录* | 提交一级权重目录扫描（扫描需 `read`，`auto_register` 需 `read_write`，`202 JobResponse`） |
| `GET` | `/api/models/architectures/{arch_id}/weights/scan/latest` | 登录 | 获取最近一次权重扫描状态与未登记一级候选目录快照（`200 LatestWeightsScanResponse`） |
| `GET` | `/api/models/weights` | 登录 | 列出当前账号有权读取的权重台账及总大小统计（`200 ModelWeightListResult`） |
| `POST` | `/api/models/weights` | 登录 | 手动登记或占位权重；若命中最近一次扫描快照，会自动补齐体积与文件数（`201 ModelWeightView`） |
| `GET` | `/api/models/weights/{weight_id}` | 登录 | 读取单条权重详情，无存储根读权限返回 `403`（`200 ModelWeightView`） |
| `PATCH` | `/api/models/weights/{weight_id}` | 登录 | 编辑权重名称、说明、类型、关联数据集或状态，不触碰磁盘（`200 ModelWeightView`） |
| `POST` | `/api/models/weights/{weight_id}/status` | 登录 | 切换权重归档、停用或恢复状态，绝不物理删盘（`200 ModelWeightView`） |

- **`POST /api/models/architectures/{arch_id}/weights/scan`** 请求体（可选 JSON）：
  - `auto_register`（布尔，默认 `false`，是否将就绪候选目录自动入账）
  - `default_weight_kind`（`base` / `pretrain` / `posttrain` / `teacher` / `other`，默认 `other`）
- `POST /api/models/weights/scan` 可传 `storage_root_name`、`base_rel_dir`、`auto_register`、`default_weight_kind`。未指定位置时使用全局默认配置。两种扫描都需要读权限，自动登记还需盘可写及读写权限。
- `GET /api/models/weights` 可传 `arch_id` 限定架构，或设置 `standalone_only=true` 只看独立模型，两个条件互斥。还可按 `weight_kind`、`disk_status`、`status`、`storage_root_name` 和 `search` 筛选。
- `POST /api/models/weights` 必填 `name` 和 `storage_rel_path`，可填 `description`、`weight_kind`、`dataset_ids`。绑定架构时传正整数 `arch_id`，沿用架构目录。独立模型可指定 `storage_root_name` 和 `base_rel_dir`，也可沿用全局默认位置。
- `PATCH /api/models/weights/{weight_id}` 可更新 `name`、`description`、`weight_kind`、`dataset_ids`、`status` 和 `arch_id`。省略 `arch_id` 保留原关联，显式传 `null` 解除绑定。变更登记不会搬移文件。

- **`POST /api/models/weights/{weight_id}/status`** 请求体：`status`（必填，`active` / `archived` / `retired`）。

---

## 7. 机器人、采集词表与实时预览

> 源码：[`collection.py`](../../src/rdp/api/collection.py) · [`robot_profiles.py`](../../src/rdp/api/robot_profiles.py) · [`preview.py`](../../src/rdp/api/preview.py) · [`lichtblick.py`](../../src/rdp/api/lichtblick.py)

### 7.1 机器人资产登记与公钥查询（8 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/robots` | 登录 | 列出全部已登记机器人（含停用项，`200 RobotsResponse`） |
| `POST` | `/api/robots` | 登录 | 登记新机器人并记录审计日志（`201 RobotResponse`） |
| `GET` | `/api/robots/model-options` | 登录 | 合并机器人登记与数据集索引中的机型候选（`200 ModelOptionsResponse`） |
| `GET` | `/api/robots/ssh-public-key` | 登录 | 只读返回平台 SSH 公钥与该机器人的 `ssh-copy-id` 命令（`200 SshPublicKey`） |
| `PUT` | `/api/robots/{robot_id}` | 登录 | 修改指定机器人配置（`200 RobotResponse`） |
| `DELETE` | `/api/robots/{robot_id}` | 登录 | 删除未被数据集引用的机器人记录（`204`） |
| `POST` | `/api/robots/{robot_id}/retire` | 登录 | 停用机器人（`200 RobotResponse`） |
| `POST` | `/api/robots/{robot_id}/restore` | 登录 | 恢复已停用机器人（`200 RobotResponse`） |

- **`POST /api/robots`** 与 **`PUT /api/robots/{robot_id}`** 共用请求体（JSON）：
  - `name`（必填）、`robot_model`（必填）
  - `serial_number`（序列号）、`macs`（MAC 地址数组，最多 8 条）、`address`（IP 或主机名）、`ssh_port`（`1..65535`，默认 `22`）、`ssh_user`（SSH 登录用户名）
- **`GET /api/robots/ssh-public-key`** 查询参数：`robot_id`（必填，正整数）。
- 路径参数 `robot_id` 均为正整数。

### 7.2 采集方式与用途词表（11 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/collection-vocabulary` | 登录 | 一次性返回采集方式与采集用途两张完整词表（`200 VocabularyResponse`） |
| `POST` | `/api/collection-vocabulary/methods` | 登录 | 新建采集方式（`201 MethodResponse`） |
| `PUT` | `/api/collection-vocabulary/methods/{id}` | 登录 | 修改采集方式（`200 MethodResponse`） |
| `DELETE` | `/api/collection-vocabulary/methods/{id}` | 登录 | 删除采集方式（`204`） |
| `POST` | `/api/collection-vocabulary/methods/{id}/retire` | 登录 | 停用采集方式（`200 MethodResponse`） |
| `POST` | `/api/collection-vocabulary/methods/{id}/restore` | 登录 | 恢复采集方式（`200 MethodResponse`） |
| `POST` | `/api/collection-vocabulary/purposes` | 登录 | 新建采集用途（`201 PurposeResponse`） |
| `PUT` | `/api/collection-vocabulary/purposes/{id}` | 登录 | 修改采集用途（`200 PurposeResponse`） |
| `DELETE` | `/api/collection-vocabulary/purposes/{id}` | 登录 | 删除采集用途（`204`） |
| `POST` | `/api/collection-vocabulary/purposes/{id}/retire` | 登录 | 停用采集用途（`200 PurposeResponse`） |
| `POST` | `/api/collection-vocabulary/purposes/{id}/restore` | 登录 | 恢复采集用途（`200 PurposeResponse`） |

- **采集方式请求体**（`POST`/`PUT`）：`name`（必填，短名称）、`data_origin`（必填，`CollectionOrigin`）。
- **采集用途请求体**（`POST`/`PUT`）：`name`（必填，短名称）。
- 路径参数 `id` 均为正整数。

### 7.3 机型说明档、预览布局与 Lichtblick 静态托管（3 OpenAPI + 1 静态边界）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/robot-profiles` | 登录 | 返回各机型说明档摘要与未确认事实数量（`200 RobotProfileList`） |
| `GET` | `/api/robot-profiles/{profile}` | 登录 | 返回指定机型说明档的结构化全文，如 `r1lite`（`200 RobotProfile`） |
| `GET` | `/api/robots/{robot_id}/preview-layout` | 登录 | 生成指定机器人的三路相机与关节曲线 Lichtblick 布局 JSON（`200 object`） |
| `GET` | `/lichtblick/{path:path}` *(非 OpenAPI)* | 登录 | 同源托管本地离线 Lichtblick 静态文件（严格 CSP，HTML `no-cache`、静态资源缓存 24 小时；未安装时返回附带安装命令的 `404` 诊断） |

> 提示：机器人连接检查（`robot_connection_check`）以及实时预览启停（`robot_preview_start` / `robot_preview_stop`）统一通过 `POST /api/jobs` 提交，请求参数为 `{"robot_id": <正整数>}`。

---

## 8. 枚举、嵌套模型与审计操作

### 8.1 常用枚举值

| 枚举名 | 允许取值与含义 |
|---|---|
| `Role` | `administrator`（管理员） · `member`（普通成员） |
| `AccountStatus` | `enabled`（启用） · `disabled`（停用） |
| `StorageUsageKind` | `dataset`（仅数据集） · `model_weights`（仅模型权重） · `mixed`（混合用途） |
| `StoragePermission` | `none`（无权限） · `read`（只读） · `read_write`（读写） |
| `JobState` | `queued`（排队） · `running`（运行中） · `cancelling`（取消中） · `completed`（已结束） · `cancelled`（已取消） · `interrupted`（已中断） |
| `DataOrigin` | `real`（真机） · `umi`（UMI） · `ego`（Ego） · `simulation`（仿真） · `open_source`（开源下载） · `unknown`（未知） |
| `View` | `dataset`（登记目录类型，格式筛选用 `format`） |
| `CollectionStatus` | `planned`（计划中） · `collecting`（采集中） · `done`（已完成） |
| `CollectionOrigin` | `真机采集` · `UMI 采集` · `ego 采集` · `仿真生成` |
| `LoginKind` | `login`（登录） · `logout`（登出） · `session_expired`（会话过期） |
| `LoginResult` | `success` · `wrong_password` · `disabled` · `waiting` · `account_missing` · `failure` |
| `OperationResult` | `success`（成功） · `failure`（失败） |

### 8.2 关键嵌套数据模型

| 模型名 | 所属场景 | 字段说明（`*` 为必填） |
|---|---|---|
| `ProblemResponse` | 全局错误响应 | `title*`, `status*`, `detail*`, `category*`, `error_id*`, `type`, `diagnostics` |
| `FirstLink` | 新建数据集 / 建链 | `name*`（链接名）, `target_path*`（指向存储根路径）, `fallback_format` |
| `DatasetInformation` | 新建数据集 | `fields`（14 项说明）, `robot_model`, `scene`, `tasks`, `fps` |
| `CollectionInformation` | 新建采集任务 | `status*`, `method_id*`, `purpose_id*`, `robot_ids*` |
| `FieldEdit` | 字段原地编辑 | `document*`（文件名）, `path*`（字段路径）, `value*`（新值）, `expected_sha256`（兼容字段，不保证检测外部改动） |
| `ToolIngestItem` | 工具产物入库 | `relative_name*`（暂存相对目录名）, `dataset_name`（入库改名） |
| `ApplyItemSelection` | 存储同步应用 | `item_id*`, `kind*`, `dataset_name`, `data_origin`, `container_mode`, `rename_mode`, `tasks`, `robot_model`, `scene`, `link_name` |
| `ExistingUpdateCandidate` | 存储同步报告（现库更新） | `item_id*`, `dataset_id*`, `dataset_name*`, `canonical_entry_path*`, `storage_root_name*`, `update_kinds*`, `added_subsets`, `missing_links`, `surviving_links`, `missing_sources`, `dead_subtask_source_ids`, `source_version_updates`, `repointed_prefixes`, `meta_changes`, `detected_format`, `default_selected`, `summary`, `expected_link_targets` |
| `ManualChecklistAnswer` | 模型 L3 人工复核 | `key*`（复核项键）, `status`（结论）, `note`（说明） |
| `CheckSpec` | 模型架构检测规范 | 含版本与路径约束（`lerobot_profile`, `allowed_versions`, `forbid_path_whitespace`）、频率与维度阈值（`min_fps`, `max_fps_warn`, `max_state_dim_warn`）、编码与列结构检查（`require_zero_b_frames`, `require_scalar_columns_unwrapped`, `require_v3_tasks_string_index`）、抽样与分布阈值（`sample_episodes`, `min_episode_frames_warn`, `min_cameras_warn`, `wide_aspect_ratio_warn`, `same_frame_overall_threshold`, `same_frame_dim_threshold`, `range_jump_ratio_warn`, `outlier_abs_warn`）、保护上限（`max_meta_bytes`, `ffprobe_timeout_s`）与人工复核清单（`manual_checklist`） |

### 8.3 审计操作类型 `OperationType`（共 53 项）

- **账号与审计（10 项）**：`create_first_admin`、`create_account`、`set_role`、`enable_account`、`disable_account`、`reset_password`、`reset_password_from_ops`、`change_password`、`delete_account`、`set_retention`
- **动态存储根与同步（8 项）**：`create_storage_root`、`update_storage_root`、`delete_storage_root`、`set_storage_root_permissions`、`add_storage_scan_ignore`、`remove_storage_scan_ignore`、`dismiss_storage_path_migration`、`sync_storage_datasets`
- **数据集与导航层写入（10 项）**：`create_dataset`、`create_link`、`repoint_dataset`、`edit_dataset_fields`、`consolidate_task_datasets`、`set_data_origin`、`revert_change`、`rollback_navigation_write`、`confirm_navigation_recovery`、`rebuild_index`
- **作业与下载凭据（4 项）**：`submit_job`、`cancel_job`、`set_download_token`、`clear_download_token`
- **模型架构与权重（11 项）**：`update_model_settings`、`create_model_architecture`、`update_model_architecture`、`retire_model_architecture`、`restore_model_architecture`、`delete_model_architecture`、`review_dataset_architecture`、`create_model_weight`、`update_model_weight`、`retire_model_weight`、`restore_model_weight`
- **机器人与采集词表（10 项）**：`create_robot`、`update_robot`、`retire_robot`、`restore_robot`、`delete_robot`、`create_collection_term`、`update_collection_term`、`retire_collection_term`、`restore_collection_term`、`delete_collection_term`
