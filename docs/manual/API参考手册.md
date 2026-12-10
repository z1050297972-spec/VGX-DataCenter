# VGX-DataCenter API 参考手册

> **适用读者**：前端开发、脚本联调与二次开发工程师。  
> **核对基线**：2026-12-10 `main` 主线，共收录 **140 个 OpenAPI 接口** 与 **1 个同源静态托管边界**（`/lichtblick/{path:path}`）。  
> **契约说明**：机器强校验的接口唯一事实来源为 [`src/web/src/api/openapi.json`](../../src/web/src/api/openapi.json) 与 [`src/web/src/api/schema.d.ts`](../../src/web/src/api/schema.d.ts)（提交门禁通过 `make check-api-types` 自动核验）；本手册是按业务域重新编排的中文阅读版。  
> **配套阅读**：[系统架构、模块与数据流手册](架构与数据流手册.md) · [使用手册](使用手册.md) · [运维手册](运维手册.md)

---

## 快速上手与全局约定

在调用任意业务接口前，先了解平台的五条统一规则：

1. **服务地址与文档关闭**：默认安装监听 `http://<主机>:8600`（本机当前活跃单实例为 `8601`）。生产与开发均关闭 FastAPI 自带的 `/docs`、`/redoc` 与 `/openapi.json`；`/api` 下的未知路径固定返回 `404` JSON，不会回退到前端页面。
2. **会话认证（Cookie）**：除 `GET /api/health` 与 `POST /api/auth/login` 外，其余全部接口必须携带登录签发的 HttpOnly Cookie `rdp_session`（闲置 365 天过期，活跃请求自动续期）。
3. **写请求必须携带同源 `Origin`**：所有非 `GET` / `HEAD` / `OPTIONS` 请求（包括命令行脚本调用登录接口），都必须显式携带与服务器协议、主机名和端口完全一致的 `Origin` 请求头，否则在解析请求体前直接返回 `403`。
4. **请求关联与载荷上限**：每个响应都带唯一的 `X-Request-ID`（32 位小写十六进制）；单个请求体上限 `16 MiB`（超限返回 `413`）；所有写操作均同事务记录操作审计日志。
5. **长任务异步返回**：涉及磁盘扫描、导航写入、工具运行、模型检测或机器人 SSH 的接口不会同步阻塞，而是入队后立即返回 `201` 或 `202` 及 `JobResponse`（含 `job_id`），调用方随后通过 `GET /api/jobs/{job_id}` 轮询状态或通过 `GET /api/jobs/{job_id}/log-chunk` 流式拉取日志。

### `curl` 调用示例

```bash
BASE="http://127.0.0.1:8601"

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
| `429` | 登录限速等待 | 按响应头 `Retry-After`（秒）等待后重试 |
| `502` | 外部依赖失败（如挂载超时、密码哈希排队超时） | 检查磁盘/网络状态后重试 |
| `500` | 平台内部程序缺陷 | 响应不含 traceback；用 `error_id` 调 `GET /api/errors/{error_id}` 排障 |

### 阅读约定

- **权限列**：`公开` 表示免登录；`登录` 表示任意已登录账号可调（凡涉及存储根或数据集的接口自动按账号 ACL 过滤）；`管理员` 表示仅限 `administrator` 角色。
- **参数约定**：未标注「必填」的参数均为可选；可选字段均允许省略或传 `null`，文档不再重复书写 `| null`。

### 目录

1. [系统基础、账号认证与审计日志（19 端点）](#1-系统基础账号认证与审计日志)
2. [动态存储根热管理、ACL 与批量动态同步（17 端点）](#2-动态存储根热管理acl-与批量动态同步)
3. [数据集浏览、原文件查看与导航层两阶段写入（33 端点）](#3-数据集浏览原文件查看与导航层两阶段写入)
4. [后台作业引擎、并发调度与系统监控（15 端点）](#4-后台作业引擎并发调度与系统监控)
5. [极简通用工具库与开源下载凭据（10 端点）](#5-极简通用工具库与开源下载凭据)
6. [多版本模型架构准入检测与 NAS 权重仓库（24 端点）](#6-多版本模型架构准入检测与-nas-权重仓库)
7. [机器人资产、采集词表、说明档与 M5 实时预览（22 端点 + 1 静态边界）](#7-机器人资产采集词表说明档与-m5-实时预览)
8. [附录：常用枚举与嵌套模型速查](#8-附录常用枚举与嵌套模型速查)

---

## 1. 系统基础、账号认证与审计日志

> 源码：[`health.py`](../../src/rdp/api/health.py) · [`version.py`](../../src/rdp/api/version.py) · [`error_details.py`](../../src/rdp/api/error_details.py) · [`accounts.py`](../../src/rdp/api/accounts.py) · [`audit.py`](../../src/rdp/api/audit.py)

### 1.1 健康、版本与报错查询（3 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/health` | 公开 | Web 服务存活探活，返回 `200 HealthResponse`（`{"status": "ok"}`） |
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

### 1.3 账号管理与按人存储配权（8 端点）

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

## 2. 动态存储根热管理、ACL 与批量动态同步

> 源码：[`storage.py`](../../src/rdp/api/storage.py) · [`storage_sync.py`](../../src/rdp/api/storage_sync.py)

### 2.1 存储根热管理、挂载发现与 5 项探针（7 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/storage-roots` | 登录 | 返回当前账号可见存储根的实时挂载状态（对成员隐藏 UUID / NFS 原始来源，`200 StorageRootsResponse`） |
| `GET` | `/api/storage-roots/host-mounts` | 管理员 | 列出宿主机全部外部 `ext4` / `nfs` / `nfs4` 挂载点及登记状态（`200 HostMountsResponse`） |
| `POST` | `/api/storage-roots/probe` | 管理员 | 对候选路径执行 5 项只读检测（5 秒超时，绝不写盘，`200 StorageProbeResponse`） |
| `POST` | `/api/storage-roots` | 管理员 | 免重启热登记动态存储根、初始化权限并触发重扫（`201 StorageRootMutationResponse`） |
| `GET` | `/api/storage-roots/{name}/impact` | 管理员 | 评估编辑或解绑指定存储根前的影响范围与挂载指纹（`200 StorageRootImpactResponse`） |
| `PATCH` | `/api/storage-roots/{name}` | 管理员 | 更新存储根配置（高危变更需二次核验根名、切只读自动降权、记录路径迁移并触发重扫，`200 StorageRootMutationResponse`） |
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

### 2.2 按盘配权、路径迁移与扫描忽略（6 端点）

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

### 2.3 一键扫描与两阶段批量动态同步（4 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `POST` | `/api/storage-sync/scan` | 管理员 | 发起只读存储根一键扫描作业（`201 JobResponse`） |
| `GET` | `/api/storage-sync/scans/latest` | 管理员 | 查询最近一次扫描作业状态、进度与冻结预览报告（`200 StorageSyncScanResultResponse`） |
| `GET` | `/api/storage-sync/scans/{job_id}` | 管理员 | 按作业编号查询指定扫描的状态与报告（`200 StorageSyncScanResultResponse`） |
| `POST` | `/api/storage-sync/apply` | 管理员 | 提交审阅勾选结果，在写锁内批量同步导航层（`201 JobResponse`） |

- **`POST /api/storage-sync/scan`** 请求体（可选 JSON）：`root_names`（字符串数组，留空表示扫描全部在线数据集/混合存储根）。
- **`GET /api/storage-sync/scans/{job_id}`** 路径参数：`job_id`（必填，扫描作业编号）。
- **`POST /api/storage-sync/apply`** 请求体（JSON）：
  - `scan_job_id`（必填，对应的成功扫描作业编号）
  - `items`（必填，`ApplyItemSelection[]`，1–2000 项，字段详见[附录 8.2](#82-关键嵌套数据模型)）
  - `batch_data_origin`（可选，为本次批量新增项统一指定默认数据来源）

---

## 3. 数据集浏览、原文件查看与导航层两阶段写入

> 源码：[`datasets/__init__.py`](../../src/rdp/api/datasets/__init__.py) · [`creation.py`](../../src/rdp/api/datasets/creation.py) · [`fields.py`](../../src/rdp/api/datasets/fields.py) · [`file_viewer.py`](../../src/rdp/api/file_viewer.py) · [`navigation.py`](../../src/rdp/api/navigation.py) · [`navigation_writes.py`](../../src/rdp/api/navigation_writes.py) · [`classification.py`](../../src/rdp/api/classification.py) · [`lineage.py`](../../src/rdp/api/lineage.py)

### 3.1 数据集浏览、三树视图与详情（6 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/datasets` | 登录 | 多维筛选并按名称分页返回数据集列表（`200 DatasetListResponse`） |
| `GET` | `/api/datasets/trees` | 登录 | 按相同筛选条件返回按任务、按格式、按场景三棵树（`200 DatasetTreesResponse`） |
| `GET` | `/api/datasets/filters` | 登录 | 返回各筛选维度的候选值与数据集计数（`200 DatasetFilterOptions`） |
| `GET` | `/api/datasets/detail` | 登录 | 读取指定入口的规范信息、14 项说明、链接与血缘（`200 DatasetDetailResponse`） |
| `GET` | `/api/datasets/subtasks` | 登录 | 单独流式返回大 `子任务.json` 原文，减轻详情解析压力（`200 text/plain`） |
| `GET` | `/api/datasets/panel` | 登录 | 返回一致性排查发现与存储根离线提示（`200 DatasetPanelResponse`） |

**`GET /api/datasets` 与 `GET /api/datasets/trees` 共用筛选查询参数**：

| 参数名 | 类型与取值 | 说明 |
|---|---|---|
| `q` | 字符串 | 关键词搜索（名称、标识等） |
| `robot_model` / `storage_root` / `scene` | 字符串 | 机器人型号 / 所在存储根名 / 场景标签 |
| `tasks` | 字符串数组 | 任务标签多选（默认空数组） |
| `fps` | 正整数或 `"unknown"` | 帧率精确筛选或筛未标注 |
| `data_origin` | `DataOrigin` | 数据来源分类（真机/UMI/Ego/仿真/开源/未知） |
| `view` / `format` / `version` | `View` / 字符串 | 视图类型（`task` / `format`）、格式名与格式版本 |
| `collection_status` | `CollectionStatus` 或 `"unlabeled"` | 采集状态或未标注 |
| `collection_method` / `collection_purpose` / `collection_robot` | 字符串 | 采集方式 / 用途 / 机器人筛选 |
| `entry_path` | 字符串 | 定位到特定入口路径 |
| `offset` / `limit` *(仅列表接口)* | 整数 | 分页偏移 `0..10000`（默认 `0`），每页 `1..100`（默认 `100`） |

- **`GET /api/datasets/detail`** 与 **`GET /api/datasets/subtasks`** 查询参数：`entry_path`（必填，非空入口路径）。
- **`GET /api/datasets/panel`** 查询参数：`dataset_id`（可选，仅查看单个数据集的一致性发现）。

### 3.2 布局偏好、自定义词表与重扫/统计（6 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/datasets/layout` | 登录 | 读取当前账号保存的页面布局偏好（`200 LayoutResponse`） |
| `PUT` | `/api/datasets/layout` | 登录 | 保存当前账号的跨会话布局（`200 LayoutResponse`） |
| `POST` | `/api/datasets/classification-vocabulary` | 登录 | 新增或更新预建自定义场景/任务词表项（`200 DatasetFilterOptions`） |
| `DELETE` | `/api/datasets/classification-vocabulary` | 登录 | 删除指定预建自定义场景/任务词表项（`200 DatasetFilterOptions`） |
| `POST` | `/api/datasets/{dataset_id}/rescan` | 登录 | 提交单个数据集的重新检查与索引刷新作业（`201 JobResponse`） |
| `POST` | `/api/datasets/sizing` | 登录 | 提交全量、单个或批量数据集大小统计作业（`201 JobResponse`） |

- **`PUT /api/datasets/layout`** 请求体：`layout`（必填，`"A"` / `"B"` / `"C"`）。
- **`POST /api/datasets/classification-vocabulary`** 请求体：`kind`（必填，`"scene"` / `"tasks"`）、`code`（必填，1–128 字符）、`name`（显示名）。
- **`DELETE /api/datasets/classification-vocabulary`** 查询参数：`kind`（必填）、`code`（必填）。
- **`POST /api/datasets/{dataset_id}/rescan`** 路径参数：`dataset_id`（必填，1–256 字符）。
- **`POST /api/datasets/sizing`** 请求体：`dataset_id`（单个）或 `dataset_ids`（批量字符串数组）；均不传表示全量统计。

### 3.3 原文件在线只读查看器（5 端点）

> 以下 5 个接口是 Web 进程唯一允许触碰存储根的入口，均受当前账号对应存储根的 `read` 权限约束。

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/datasets/{dataset_id}/files` | 登录 | 分页列出已登记链接目录内的子目录与文件（`200 FilePage`） |
| `GET` | `/api/datasets/{dataset_id}/file` | 登录 | 读取普通文件原字节流，支持 HTTP `Range`（`200` / `206 octet-stream` / `416`） |
| `GET` | `/api/datasets/{dataset_id}/parquet` | 登录 | 预览 Parquet 文件 Schema 与有界样本行（`200 ParquetPage`） |
| `GET` | `/api/datasets/{dataset_id}/video-info` | 登录 | 探测视频编码格式与总时长，供前端决定播放方式（`200 VideoInfo`） |
| `GET` | `/api/datasets/{dataset_id}/video` | 登录 | 将指定时间段视频实时转码为浏览器可播 H.264 分片 MP4（`200 video/mp4`） |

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
| `GET` | `/api/datasets/creation-options` | 登录 | 返回创建表单可用的格式目录与数据来源候选（`200 CreationOptions`） |
| `POST` | `/api/datasets/creation-previews` | 登录 | 提交新增数据集的只读预览作业（`201 JobResponse`） |
| `POST` | `/api/datasets/link-previews` | 登录 | 提交已有数据集新增软链接的只读预览作业（`201 JobResponse`） |
| `GET` | `/api/datasets/creation-previews/{preview_job_id}` | 登录 | 读取成功生成的创建或建链预览报告（`200 CreationPreviewView`） |
| `POST` | `/api/datasets/creation-writes` | 登录 | 确认预览并提交 `nav_write_apply` 正式写入导航层（`201 JobResponse`） |

- **`POST /api/datasets/creation-previews`** 请求体（JSON）：
  - `dataset_name`（必填，非空字符串）、`data_origin`（必填，数据来源）
  - `format_entries`（`FormatEntrySelection[]`，默认空）、`link`（`FirstLink` 首个软链接）、`information`（`DatasetInformation`）、`collection`（`CollectionInformation`）、`auto_apply`（布尔，预览通过后自动提交写入）
- **`POST /api/datasets/link-previews`** 请求体（JSON）：
  - `dataset_id`（必填）、`link`（必填，`FirstLink`）
  - `format_entries`（`FormatEntrySelection[]`）、`complete_planned_collection`（布尔，建链同时将「计划中」的采集任务标记为已完成）、`auto_apply`（布尔）
- **`POST /api/datasets/creation-writes`** 请求体（JSON）：
  - `preview_job_id`（必填，预览作业 ID）、`acknowledged_queue_job_ids`（字符串数组，上限 10000，确认已知的并发排队写作业）

### 3.5 字段编辑、改指向、分类维护与血缘登记（9 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/datasets/{dataset_id}/editable-fields` | 登录 | 分页读取规范副本可编辑字段与当前 SHA-256（`200 EditableFieldsPage`） |
| `POST` | `/api/navigation/fields/preview` | 登录 | 提交字段编辑只读预览作业（`201 JobResponse`） |
| `POST` | `/api/navigation/fields/previews/{job_id}/apply` | 登录 | 确认字段预览并写入，预览过期返回 `409`（`201 JobResponse`） |
| `POST` | `/api/datasets/repoint-previews` | 登录 | 提交单个数据集软链接前缀改指向的只读预览（`201 JobResponse`） |
| `GET` | `/api/navigation/previews/{job_id}` | 登录 | 读取通用导航写入预览报告（`200 NavigationPreviewResponse`） |
| `POST` | `/api/navigation/writes` | 登录 | 确认通用预览并提交 `nav_write_apply`（`201 JobResponse`） |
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

### 3.6 导航层崩溃恢复阻断（2 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/navigation/recovery-block` | 登录 | 读取「导航层恢复失败」全局写阻断标记（`200 RecoveryBlockResponse`） |
| `POST` | `/api/navigation/recovery-block/acknowledge` | 管理员 | 人工核查修复后确认解除阻断、归档预写日志并写入审计日志（`200 AcknowledgeResponse`） |

---

## 4. 后台作业引擎、并发调度与系统监控

> 源码：[`jobs.py`](../../src/rdp/api/jobs.py) · [`monitoring.py`](../../src/rdp/api/monitoring.py)

### 4.1 作业提交、控制与流式日志（9 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/jobs` | 登录 | 按状态、类型与关键词筛选，按编号倒序游标分页（`200 JobListResponse`） |
| `POST` | `/api/jobs` | 登录 | 通用作业提交入口，按所选作业类型校验最低角色（`201 JobResponse`） |
| `POST` | `/api/jobs/example` | 登录 | 提交「示例：数数」演示作业（`201 JobResponse`） |
| `POST` | `/api/jobs/batch-cancel` | 登录 | 按编号列表批量取消排队/运行中作业，终态项自动跳过（`200 BatchCancelResponse`） |
| `GET` | `/api/jobs/{job_id}` | 登录 | 查询单个作业状态、进度、分配 GPU、等待原因与结果（`200 JobResponse`） |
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

## 5. 极简通用工具库与开源下载凭据

> 源码：[`tools.py`](../../src/rdp/api/tools.py) · [`download_tokens.py`](../../src/rdp/api/download_tokens.py)

### 5.1 动态工具清单、运行与入库（7 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/tools` | 登录 | 零重启实时扫描 `<nav_root>/工具/` 清单并返回表单定义（含可选 `category` 分类与工具/模式级 `gpu_count`，`200 ToolListResponse`） |
| `POST` | `/api/tools/{tool_id}/preflight` | 登录 | 提交只读工具预检作业，实时流式查看输出（`201 JobResponse`） |
| `POST` | `/api/tools/{tool_id}/run` | 登录 | 提交工具运行作业，按所选模式的 `requires_gpu` / `gpu_count` 分配普通队列或单/多卡 GPU；原位模式（`modifies_input=true` 且 `ingest_mode=none`）成功后自动刷新单数据集 `data_revision` 与 `data_signature`（`201 JobResponse`） |
| `GET` | `/api/tools/runs/{job_id}` | 登录 | 读取运行命令、工具溯源快照及暂存/已入库产物清单（`200 ToolRunDetailResponse`） |
| `POST` | `/api/tools/runs/{job_id}/ingest` | 登录 | 将暂存产物在同一存储根下 O(1) 改名入库，并登记到导航层（`201 JobResponse`） |
| `POST` | `/api/tools/runs/{job_id}/resume` | 登录 | 基于失败或取消的作业原地续跑，复用原暂存与临时目录（`201 JobResponse`） |
| `POST` | `/api/tools/runs/{job_id}/cleanup` | 登录 | 清理某次工具运行残留的暂存区与本机 `tool-scratch`（`201 JobResponse`） |

- **`POST /api/tools/{tool_id}/preflight`** 请求体（JSON）：
  - `mode`（运行模式键）、`dataset_id` / `link_name` / `input_path`（输入源定位，工具声明 `requires_input = false` 如 `rdp-dl` 时可省略）、`params`（工具自定义参数对象）
- **`POST /api/tools/{tool_id}/run`** 请求体（JSON）：
  - 除上述 `preflight` 字段外，增加：
    - `output_root`（必填，目标可写存储根名）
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

## 6. 多版本模型架构准入检测与 NAS 权重仓库

> 源码：[`models.py`](../../src/rdp/api/models.py) · [`model_schemas.py`](../../src/rdp/api/model_schemas.py)

### 6.1 全局默认设置、内置模板与架构管理（9 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `GET` | `/api/models/settings` | 登录 | 读取全局默认模型权重存储根与基础相对目录（`200 ModelSettingsView`） |
| `PUT` | `/api/models/settings` | 管理员 | 更新全局默认模型权重存储设置（`200 ModelSettingsView`） |
| `GET` | `/api/models/templates` | 登录 | 返回 6 套内置架构模板，含 `LingBot-VLA v2` 与 LeRobot 各版本（`200 ModelTemplatesResponse`） |
| `GET` | `/api/models/architectures` | 登录 | 列出模型架构及当前账号可见的权重汇总（`200 ModelArchitecturesResponse`） |
| `POST` | `/api/models/architectures` | 管理员 | 新建模型架构，支持空白、套用模板或克隆（`201 ModelArchitectureView`） |
| `GET` | `/api/models/architectures/{arch_id}` | 登录 | 读取单个模型架构详情与完整检测规范（`200 ModelArchitectureView`） |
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

### 6.2 数据准入矩阵、检测、人工复核与清单导出（8 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
| `POST` | `/api/models/architectures/{arch_id}/ensure-dir` | 登录* | 创建架构物理目录，需权重根 `read_write` 或管理员（`202 JobResponse`） |
| `GET` | `/api/models/architectures/{arch_id}/admission-matrix` | 登录 | 获取架构下全部可见数据集的准入矩阵与实时新鲜度（`200 AdmissionMatrixResult`） |
| `POST` | `/api/models/architectures/{arch_id}/checks` | 登录 | 批量提交零 `torch`/`lerobot` 依赖的 L1/L2/L3 准入检测作业（`pyarrow` + `PyAV`/`ffprobe`，返回结果含每子集 `coverage`/`incomplete_count` 及深度模式 `discovery_capped`，截断/不可读阻断放行，`202 JobResponse`） |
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

### 6.3 NAS 权重台账与一级目录扫描（7 端点）

| 方法 | 路径 | 权限 | 用途与返回 |
|---|---|---|---|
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
- **`GET /api/models/weights`** 查询参数：`arch_id`、`weight_kind`、`disk_status`（`unchecked` / `present` / `missing` / `offline` / `transferring`）、`status`（`active` / `archived` / `retired`）、`storage_root_name`、`search`。
- **`POST /api/models/weights`** 请求体：`arch_id`（必填，正整数）、`name`（必填，1–64 字符）、`storage_rel_path`（必填，1–240 字符）、`description`、`weight_kind`（默认 `other`）、`dataset_ids`（关联训练数据集数组）。
- **`PATCH /api/models/weights/{weight_id}`** 请求体：`name`、`description`、`weight_kind`、`dataset_ids`、`status`（均可选）。
- **`POST /api/models/weights/{weight_id}/status`** 请求体：`status`（必填，`active` / `archived` / `retired`）。

---

## 7. 机器人资产、采集词表、说明档与 M5 实时预览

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

## 8. 附录：常用枚举与嵌套模型速查

### 8.1 常用枚举值

| 枚举名 | 允许取值与含义 |
|---|---|
| `Role` | `administrator`（管理员） · `member`（普通成员） |
| `AccountStatus` | `enabled`（启用） · `disabled`（停用） |
| `StorageUsageKind` | `dataset`（仅数据集） · `model_weights`（仅模型权重） · `mixed`（混合用途） |
| `StoragePermission` | `none`（无权限） · `read`（只读） · `read_write`（读写） |
| `JobState` | `queued`（排队） · `running`（运行中） · `cancelling`（取消中） · `completed`（已结束） · `cancelled`（已取消） · `interrupted`（已中断） |
| `DataOrigin` | `real`（真机） · `umi`（UMI） · `ego`（Ego） · `simulation`（仿真） · `open_source`（开源下载） · `unknown`（未知） |
| `View` | `task`（按任务规范视图） · `format`（按格式视图） |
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
| `FormatEntrySelection` | 新建数据集 / 建链 | `format*`（格式名）, `version`（格式版本，如 `3.0`） |
| `DatasetInformation` | 新建数据集 | `fields`（14 项说明）, `robot_model`, `scene`, `tasks`, `fps` |
| `CollectionInformation` | 新建采集任务 | `status*`, `method_id*`, `purpose_id*`, `robot_ids*` |
| `FieldEdit` | 字段原地编辑 | `document*`（文件名）, `path*`（字段路径）, `value*`（新值）, `expected_sha256`（乐观锁） |
| `ToolIngestItem` | 工具产物入库 | `relative_name*`（暂存相对目录名）, `dataset_name`（入库改名） |
| `ApplyItemSelection` | 存储同步应用 | `item_id*`, `kind*`, `dataset_name`, `data_origin`, `container_mode`, `rename_mode`, `tasks`, `robot_model`, `scene`, `link_name` |
| `ExistingUpdateCandidate` | 存储同步报告（现库更新） | `item_id*`, `dataset_id*`, `dataset_name*`, `canonical_entry_path*`, `storage_root_name*`, `update_kinds*`, `added_subsets`, `missing_links`, `surviving_links`, `missing_sources`, `dead_subtask_source_ids`, `source_version_updates`, `repointed_prefixes`, `meta_changes`, `detected_format`, `default_selected`, `summary`, `expected_link_targets` |
| `ManualChecklistAnswer` | 模型 L3 人工复核 | `key*`（复核项键）, `status`（结论）, `note`（说明） |
| `CheckSpec` | 模型架构检测规范 | 含版本与路径约束（`lerobot_profile`, `allowed_versions`, `forbid_path_whitespace`）、频率与维度阈值（`min_fps`, `max_fps_warn`, `max_state_dim_warn`）、硬编码检查（`require_zero_b_frames`, `require_scalar_columns_unwrapped`, `require_v3_tasks_string_index`）、抽样与分布阈值（`sample_episodes`, `min_episode_frames_warn`, `min_cameras_warn`, `wide_aspect_ratio_warn`, `same_frame_overall_threshold`, `same_frame_dim_threshold`, `range_jump_ratio_warn`, `outlier_abs_warn`）、保护上限（`max_meta_bytes`, `ffprobe_timeout_s`）与人工复核清单（`manual_checklist`） |

### 8.3 审计操作类型 `OperationType`（共 52 项）

- **账号与审计（10 项）**：`create_first_admin`、`create_account`、`set_role`、`enable_account`、`disable_account`、`reset_password`、`reset_password_from_ops`、`change_password`、`delete_account`、`set_retention`
- **动态存储根与同步（8 项）**：`create_storage_root`、`update_storage_root`、`delete_storage_root`、`set_storage_root_permissions`、`add_storage_scan_ignore`、`remove_storage_scan_ignore`、`dismiss_storage_path_migration`、`sync_storage_datasets`
- **数据集与导航层写入（10 项）**：`create_dataset`、`create_link`、`repoint_dataset`、`edit_dataset_fields`、`consolidate_task_datasets`、`set_data_origin`、`revert_change`、`rollback_navigation_write`、`confirm_navigation_recovery`、`rebuild_index`
- **作业与下载凭据（4 项）**：`submit_job`、`cancel_job`、`set_download_token`、`clear_download_token`
- **模型架构与权重（10 项）**：`update_model_settings`、`create_model_architecture`、`update_model_architecture`、`retire_model_architecture`、`restore_model_architecture`、`review_dataset_architecture`、`create_model_weight`、`update_model_weight`、`retire_model_weight`、`restore_model_weight`
- **机器人与采集词表（10 项）**：`create_robot`、`update_robot`、`retire_robot`、`restore_robot`、`delete_robot`、`create_collection_term`、`update_collection_term`、`retire_collection_term`、`restore_collection_term`、`delete_collection_term`
