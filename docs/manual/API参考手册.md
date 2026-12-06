# VGX-DataCenter API 参考手册

> 更新于 2026-12-06，直接从 FastAPI 运行时路由与 OpenAPI 定义自动核对整理（共 **140 个 OpenAPI 接口** + **1 个 `/lichtblick/{path:path}` 静态边界**）。
> 机器校验的接口契约唯一事实来源仍为 [`src/web/src/api/openapi.json`](../../src/web/src/api/openapi.json) 与 [`src/web/src/api/schema.d.ts`](../../src/web/src/api/schema.d.ts)（通过 `make check-api-types` 强制一致性校验）；本手册提供面向开发与联调的中文可读索引。
> 配套文档：[系统架构、模块与数据流手册](架构与数据流手册.md) · [使用手册](使用手册.md) · [运维手册](运维手册.md)

## 一、全局认证、安全边界与统一错误契约

| 维度 | 规范详情（源码：[`api/__init__.py`](../../src/rdp/api/__init__.py)、[`account_auth.py`](../../src/rdp/api/account_auth.py)、[`errors.py`](../../src/rdp/api/errors.py)） |
|---|---|
| **服务入口与静态边界** | 生产运行默认监听 `0.0.0.0:8600`（本机当前单实例为 `8601`）；运行时无条件关闭 FastAPI 自带 `/docs`、`/redoc`、`/openapi.json`；`/api` 下未知路径返回 404 JSON，绝不回退 SPA 首页。 |
| **认证方式** | HttpOnly Cookie `rdp_session`（闲置过期 365 天，服务端仅存 SHA-256 摘要，活跃请求经独立 100ms 短锁自动续期）。 |
| **6 步默认拒绝管线** | 所有 `/api/*` 在读取/解析 JSON 体之前强制按固定顺序判定：① 非 `GET/HEAD/OPTIONS` 必须携带唯一且同源的 `Origin`（缺失或跨站一律 `403`，命令行脚本亦需显式携带）→ ② 公开白名单仅放行 `GET /api/health` 与 `POST /api/auth/login` → ③ Cookie 会话鉴权（缺失/过期返回 `401` 并清除 Cookie）→ ④ 管理员模板权限检查（普通成员返回 `403`）→ ⑤ 路由匹配（`404`/`405`+`Allow`）→ ⑥ Pydantic 参数校验（`422`，`hide_input_in_errors=True` 不回显原值）。 |
| **请求关联与载荷上限** | 每个 HTTP 响应均带唯一 `X-Request-ID`（32 位小写 UUIDv4 hex）；请求体上限 `16 MiB`（超限 `413`）；所有写操作与状态变更均同事务记录 `operation_logs`。 |
| **统一错误格式（RFC 9457）** | 业务与系统错误统一返回 `Content-Type: application/problem+json`：`ProblemResponse {type, title, status, detail, category, diagnostics[], error_id}`。其中 `500` 程序缺陷绝不泄露 traceback，完整报告落盘 `error_reports`，凭 `error_id` 调用 `GET /api/errors/{error_id}` 查看。 |
| **HTTP 状态码规范** | `400` 输入/数据错误 · `401` 未认证/凭据错 · `403` 权限不足/Origin 拒绝 · `404` 对象不存在 · `409` 状态冲突/预览过期 · `413` 请求体超 16MiB · `422` 参数格式错 · `429` 登录限速（含 `Retry-After` 秒数） · `502` 外部依赖失败/Argon2 排队超时 · `500` 程序缺陷。 |

### 参数标记约定
- 字段名后带 `*` 表示**必填**，`?` 表示**可选**；参数前缀 `path:` / `query:` 区分路径参数与查询参数，`**Body**` 表示 `application/json` 请求体字段。
- 权限列标注：`公开`（免登录）、`登录`（任意已登录账号；凡涉及存储根或数据集的接口均受动态存储根 ACL 彻底隔离）、`管理员`（需 `administrator` 角色）。

### 模块速查导航

- [1. 系统基础、账号认证与审计日志（19 端点）](#1-系统基础账号认证与审计日志19-端点)
- [2. 动态存储根热管理、ACL 与两阶段批量同步（17 端点）](#2-动态存储根热管理acl-与两阶段批量同步17-端点)
- [3. 数据集多维浏览、原文件在线查看与导航层两阶段写入（33 端点）](#3-数据集多维浏览原文件在线查看与导航层两阶段写入33-端点)
- [4. 后台作业引擎、并发调度与系统监控（15 端点）](#4-后台作业引擎并发调度与系统监控15-端点)
- [5. 极简通用工具库与开源下载凭据（10 端点）](#5-极简通用工具库与开源下载凭据10-端点)
- [6. 多版本模型架构准入检测与 NAS 权重仓库（24 端点）](#6-多版本模型架构准入检测与-nas-权重仓库24-端点)
- [7. 机器人资产、采集词表、说明档与 M5 实时预览（22 端点 + 1 静态边界）](#7-机器人资产采集词表说明档与-m5-实时预览22-端点--1-静态边界)
- [核心枚举与嵌套 Schema 速查](#核心枚举与嵌套-schema-速查)

## 1. 系统基础、账号认证与审计日志（19 端点）

对应路由源码：[`health.py`](../../src/rdp/api/health.py) · [`version.py`](../../src/rdp/api/version.py) · [`error_details.py`](../../src/rdp/api/error_details.py) · [`accounts.py`](../../src/rdp/api/accounts.py) · [`audit.py`](../../src/rdp/api/audit.py)

| 方法 | 路径 | 权限 | 请求参数（Path / Query / JSON Body） | 成功响应与说明 |
|---|---|---|---|---|
| `GET` | `/api/health` | 公开 | 无 | `200` `HealthResponse` — 返回 Web 入口可响应的健康状态。 |
| `GET` | `/api/version` | 登录 | 无 | `200` `VersionResponse` — 返回当前服务实例的版本快照。 |
| `GET` | `/api/errors/{error_id}` | 登录 | `path:error_id*`: string (len:1..32) | `200` `ErrorRecord` — 为 GET /api/errors/{error_id} 返回一条完整报错。 |
| `GET` | `/api/accounts` | 管理员 | `query:after_id?`: string (默认 `'0'`, len:0..19) | `200` `AccountListResponse` — 为管理员按内部编号游标分页列出账号。 |
| `POST` | `/api/accounts` | 管理员 | **Body**: `login_name*`: string (len:3..32); `password*`: string(password) (len:4..128); `display_name*`: string (len:1..64); `role*`: Role; `initial_storage_permissions?`: object \| null | `201` `AccountResponse` — 管理员新建启用且首次必须改密码的账号。 |
| `DELETE` | `/api/accounts/{account_id}` | 管理员 | `path:account_id*`: string (len:0..19) | `204` — 管理员永久删除账号，历史名字快照不受影响。 |
| `POST` | `/api/accounts/{account_id}/password` | 管理员 | `path:account_id*`: string (len:0..19)<br>**Body**: `password*`: string(password) (len:4..128) | `200` `AccountResponse` — 管理员重置密码并要求目标再次登录后改密。 |
| `PATCH` | `/api/accounts/{account_id}/role` | 管理员 | `path:account_id*`: string (len:0..19)<br>**Body**: `role*`: Role | `200` `AccountResponse` — 管理员修改角色并保护最后一个启用管理员。 |
| `PATCH` | `/api/accounts/{account_id}/status` | 管理员 | `path:account_id*`: string (len:0..19)<br>**Body**: `status*`: AccountStatus | `200` `AccountResponse` — 管理员启停账号并在停用时撤销全部会话。 |
| `GET` | `/api/accounts/{account_id}/storage-permissions` | 管理员 | `path:account_id*`: string (len:0..19) | `200` `AccountStoragePermissionsResponse` — 管理员按账号视角查询指定账号对全部动态存储根的访问权限。 |
| `PUT` | `/api/accounts/{account_id}/storage-permissions` | 管理员 | `path:account_id*`: string (len:0..19)<br>**Body**: `permissions*`: object | `200` `AccountStoragePermissionsResponse` — 管理员按账号视角批量修改普通成员对存储根的访问权限（拒绝修改管理员账号权限）。 |
| `POST` | `/api/auth/login` | 公开 | **Body**: `login_name*`: string (len:3..32); `password*`: string(password) (len:4..128) | `200` `AccountResponse` — 验证登录并设置新会话 cookie。 |
| `POST` | `/api/auth/logout` | 登录 | 无 | `204` — 撤销当前登录并删除 cookie。 |
| `GET` | `/api/auth/me` | 登录 | 无 | `200` `AccountResponse` — 返回当前账号身份以驱动页面权限和强制改密。 |
| `POST` | `/api/auth/password` | 登录 | **Body**: `current_password*`: string(password) (len:4..128); `new_password*`: string(password) (len:4..128) | `200` `AccountResponse` — 本人改密码并轮换 cookie。 |
| `GET` | `/api/audit/logins` | 管理员 | `query:start?`: string(date-time) \| null; `query:end?`: string(date-time) \| null; `query:account_id?`: string \| null; `query:cursor?`: string \| null; `query:limit?`: integer (默认 `100`, 1..100); `query:kind?`: LoginKind \| null; `query:result?`: LoginResult \| null | `200` `LoginListResponse` — 向管理员提供登录、登出及过期记录的游标页。 |
| `GET` | `/api/audit/operations` | 管理员 | `query:start?`: string(date-time) \| null; `query:end?`: string(date-time) \| null; `query:account_id?`: string \| null; `query:cursor?`: string \| null; `query:limit?`: integer (默认 `100`, 1..100); `query:operation?`: OperationType \| null; `query:result?`: OperationResult \| null; `query:target_account_id?`: string \| null | `200` `OperationListResponse` — 向管理员提供操作日志的筛选和游标页。 |
| `GET` | `/api/audit/retention` | 管理员 | 无 | `200` `RetentionPayload` — 读取操作日志页面上的共同保留期设置。 |
| `PUT` | `/api/audit/retention` | 管理员 | **Body**: `days*`: integer (7..365) | `200` `RetentionPayload` — 管理员保存共同保留期，和该变更的操作日志原子提交。 |

## 2. 动态存储根热管理、ACL 与两阶段批量同步（17 端点）

对应路由源码：[`storage.py`](../../src/rdp/api/storage.py) · [`storage_sync.py`](../../src/rdp/api/storage_sync.py)

| 方法 | 路径 | 权限 | 请求参数（Path / Query / JSON Body） | 成功响应与说明 |
|---|---|---|---|---|
| `GET` | `/api/storage-roots` | 登录 | 无 | `200` `StorageRootsResponse` — 现场返回当前账号可见存储根的挂载状态与管理摘要，不泄露 UUID/NFS 原始来源。 |
| `POST` | `/api/storage-roots` | 管理员 | **Body**: `name*`: string (len:1..64); `path*`: string (len:1..1024); `mount_point?`: string \| null; `uuid?`: string \| null; `nfs_export?`: string \| null; `writable?`: boolean (默认 `False`); `usage_kind?`: StorageUsageKind (默认 `'dataset'`); `default_member_permission?`: StoragePermission (默认 `'read'`); `member_permissions?`: object \| null; `acknowledge_local_dir?`: boolean \| null | `201` `StorageRootMutationResponse` — 管理员新增动态存储根、初始化成员权限、记录审计日志并自动触发一次重扫。 |
| `GET` | `/api/storage-roots/host-mounts` | 管理员 | 无 | `200` `HostMountsResponse` — 管理员列出宿主机全部外部 ext4/nfs/nfs4 挂载点及已登记存储根关联状态。 |
| `POST` | `/api/storage-roots/probe` | 管理员 | **Body**: `path*`: string (len:1..1024); `writable?`: boolean (默认 `False`); `exclude_root_name?`: string \| null | `200` `StorageProbeResponse` — 管理员执行 5 项只读挂载路径检测（带 5 秒超时保护，绝不写磁盘）。 |
| `PATCH` | `/api/storage-roots/{name}` | 管理员 | `path:name*`: string<br>**Body**: `path?`: string \| null; `mount_point?`: string \| null; `uuid?`: string \| null; `nfs_export?`: string \| null; `writable?`: boolean \| null; `usage_kind?`: StorageUsageKind \| null; `default_member_permission?`: StoragePermission \| null; `confirm_root_name?`: string \| null; `acknowledge_local_dir?`: boolean \| null | `200` `StorageRootMutationResponse` — 管理员更新动态存储根配置（高危操作强校验根名、自动降权、记录路径迁移并触发重扫）。 |
| `DELETE` | `/api/storage-roots/{name}` | 管理员 | `path:name*`: string; `query:confirm_name?`: string \| null | `200` `DeleteStorageRootResponse` — 管理员解绑动态存储根（绝不删除磁盘真实文件），强校验 confirm_name 并触发重扫。 |
| `GET` | `/api/storage-roots/{name}/impact` | 管理员 | `path:name*`: string | `200` `StorageRootImpactResponse` — 管理员获取编辑或解绑指定存储根前的实时影响评估与挂载指纹。 |
| `POST` | `/api/storage-roots/{name}/path-migration/dismiss` | 管理员 | `path:name*`: string | `200` `PendingPathMigrationResponse` — 管理员关闭指定存储根的待处理路径迁移提醒并写审计日志。 |
| `GET` | `/api/storage-roots/{name}/permissions` | 管理员 | `path:name*`: string | `200` `RootPermissionsResponse` — 管理员按存储根视角读取全部账号的访问权限配置。 |
| `PUT` | `/api/storage-roots/{name}/permissions` | 管理员 | `path:name*`: string<br>**Body**: `permissions*`: object | `200` `RootPermissionsResponse` — 管理员按存储根批量更新成员访问权限，并写入操作审计日志。 |
| `GET` | `/api/storage-roots/{name}/scan-ignores` | 管理员 | `path:name*`: string | `200` `ScanIgnoresResponse` — 管理员读取指定存储根的动态扫描忽略相对路径列表。 |
| `POST` | `/api/storage-roots/{name}/scan-ignores` | 管理员 | `path:name*`: string<br>**Body**: `rel_path*`: string (len:1..1024) | `201` `ScanIgnoreEntryResponse` — 管理员新增一条存储根动态扫描忽略路径并写审计日志。 |
| `DELETE` | `/api/storage-roots/{name}/scan-ignores/{ignore_id}` | 管理员 | `path:name*`: string; `path:ignore_id*`: integer | `204` — 管理员删除指定存储根的一条扫描忽略项并写审计日志。 |
| `POST` | `/api/storage-sync/apply` | 管理员 | **Body**: `scan_job_id*`: string (len:0..19); `items*`: ApplyItemSelection[] (items:1..2000); `batch_data_origin?`: string \| null | `201` `JobResponse` — 管理员提交审阅勾选后的存储同步应用作业，返回排队作业记录（含 job_id）。 |
| `POST` | `/api/storage-sync/scan` | 管理员 | **Body**: `root_names?`: string[] \| null | `201` `JobResponse` — 管理员发起存储根一键只读扫描作业，返回排队作业记录（含 job_id）。 |
| `GET` | `/api/storage-sync/scans/latest` | 管理员 | 无 | `200` `StorageSyncScanResultResponse` — 管理员查询最近一次存储根扫描作业状态、进度与冻结预览报告。 |
| `GET` | `/api/storage-sync/scans/{job_id}` | 管理员 | `path:job_id*`: string | `200` `StorageSyncScanResultResponse` — 管理员查询指定扫描作业编号的状态、进度与预览报告。 |

## 3. 数据集多维浏览、原文件在线查看与导航层两阶段写入（33 端点）

对应路由源码：[`datasets/__init__.py`](../../src/rdp/api/datasets/__init__.py) · [`datasets/creation.py`](../../src/rdp/api/datasets/creation.py) · [`datasets/fields.py`](../../src/rdp/api/datasets/fields.py) · [`file_viewer.py`](../../src/rdp/api/file_viewer.py) · [`navigation.py`](../../src/rdp/api/navigation.py) · [`navigation_writes.py`](../../src/rdp/api/navigation_writes.py) · [`classification.py`](../../src/rdp/api/classification.py) · [`lineage.py`](../../src/rdp/api/lineage.py)

| 方法 | 路径 | 权限 | 请求参数（Path / Query / JSON Body） | 成功响应与说明 |
|---|---|---|---|---|
| `GET` | `/api/datasets` | 登录 | `query:q?`: string \| null; `query:robot_model?`: string \| null; `query:storage_root?`: string \| null; `query:fps?`: integer \| `unknown` \| null; `query:scene?`: string \| null; `query:collection_status?`: CollectionStatus \| `unlabeled` \| null; `query:collection_method?`: string \| null; `query:collection_purpose?`: string \| null; `query:collection_robot?`: string \| null; `query:tasks?`: string[] (默认 `[]`); `query:data_origin?`: DataOrigin \| null; `query:view?`: View \| null; `query:format?`: string \| null; `query:version?`: string \| null; `query:entry_path?`: string \| null; `query:offset?`: integer (默认 `0`, 0..10000); `query:limit?`: integer (默认 `100`, 1..100) | `200` `DatasetListResponse` — 返回按名称排序的筛选数据集页及损坏入口占位。 |
| `POST` | `/api/datasets/classification-vocabulary` | 登录 | **Body**: `kind*`: enum(`scene`, `tasks`); `code*`: string (len:1..128); `name?`: string \| null | `200` `DatasetFilterOptions` — 新增或更新预建的自定义场景/任务词表项，使尚未绑定数据集的新标签立即可选。 |
| `DELETE` | `/api/datasets/classification-vocabulary` | 登录 | `query:kind*`: enum(`scene`, `tasks`); `query:code*`: string (len:1..128) | `200` `DatasetFilterOptions` — 从预建自定义词表删除指定场景/任务编码。 |
| `GET` | `/api/datasets/detail` | 登录 | `query:entry_path*`: string (len:1..∞) | `200` `DatasetDetailResponse` — 读取所选入口原文及规范信息，返回推导值和当前文档可用性。 |
| `GET` | `/api/datasets/filters` | 登录 | 无 | `200` `DatasetFilterOptions` — 返回规范信息顶层的标注与采集筛选候选及计数。 |
| `GET` | `/api/datasets/layout` | 登录 | 无 | `200` `LayoutResponse` — 读取当前账号跨会话保存的A/B/C布局。 |
| `PUT` | `/api/datasets/layout` | 登录 | **Body**: `layout*`: enum(`A`, `B`, `C`) | `200` `LayoutResponse` — 保存当前账号的布局，供其他会话及浏览器读取。 |
| `GET` | `/api/datasets/panel` | 登录 | `query:dataset_id?`: string \| null | `200` `DatasetPanelResponse` — 返回一致性面板发现与存储根顶部提示。 |
| `POST` | `/api/datasets/sizing` | 登录 | **Body**: `dataset_id?`: string \| null; `dataset_ids?`: string[] \| null | `201` `JobResponse` — 按当前账号提交一次全量或单数据集统计大小作业。 |
| `GET` | `/api/datasets/subtasks` | 登录 | `query:entry_path*`: string (len:1..∞) | `200` `text/plain` `string` — 单独返回大子任务文件原文，避免主详情响应和主线程JSON解析负担。 |
| `GET` | `/api/datasets/trees` | 登录 | `query:q?`: string \| null; `query:robot_model?`: string \| null; `query:storage_root?`: string \| null; `query:fps?`: integer \| `unknown` \| null; `query:scene?`: string \| null; `query:collection_status?`: CollectionStatus \| `unlabeled` \| null; `query:collection_method?`: string \| null; `query:collection_purpose?`: string \| null; `query:collection_robot?`: string \| null; `query:tasks?`: string[] (默认 `[]`); `query:data_origin?`: DataOrigin \| null; `query:view?`: View \| null; `query:format?`: string \| null; `query:version?`: string \| null; `query:entry_path?`: string \| null | `200` `DatasetTreesResponse` — 返回共用筛选条件的按任务、按格式和按场景三棵树。 |
| `POST` | `/api/datasets/{dataset_id}/rescan` | 登录 | `path:dataset_id*`: string (len:1..256) | `201` `JobResponse` — 将链接状态旁的重新检查操作转换成单数据集扫描作业。 |
| `GET` | `/api/datasets/creation-options` | 登录 | 无 | `200` `CreationOptions` — 返回创建表单的格式和数据来源候选。 |
| `POST` | `/api/datasets/creation-previews` | 登录 | **Body**: `format_entries?`: FormatEntrySelection[] (默认 `[]`); `auto_apply?`: boolean \| null; `dataset_name*`: string (len:1..∞); `data_origin*`: string; `link?`: FirstLink \| null; `information?`: DatasetInformation \| null; `collection?`: CollectionInformation \| null | `201` `JobResponse` — 提交新增数据集预览，由 worker 计算预计编号和入口差异。 |
| `GET` | `/api/datasets/creation-previews/{preview_job_id}` | 登录 | `path:preview_job_id*`: string | `200` `CreationPreviewView` — 读取任一种成功创建预览供页面确认。 |
| `POST` | `/api/datasets/creation-writes` | 登录 | **Body**: `preview_job_id*`: string; `acknowledged_queue_job_ids?`: string[] (默认 `[]`, items:0..10000) | `201` `JobResponse` — 确认保存的创建预览并提交通用写入作业，出现新排队提醒时要求再次确认。 |
| `POST` | `/api/datasets/link-previews` | 登录 | **Body**: `format_entries?`: FormatEntrySelection[] (默认 `[]`); `auto_apply?`: boolean \| null; `dataset_id*`: string (len:1..256); `link*`: FirstLink; `complete_planned_collection?`: boolean \| null | `201` `JobResponse` — 提交建链预览，目标检查交给 worker。 |
| `GET` | `/api/datasets/{dataset_id}/editable-fields` | 登录 | `path:dataset_id*`: string (len:1..256); `query:document*`: enum(`数据集信息.json`, `子任务.json`, `原始路径.json`); `query:offset?`: integer (默认 `0`, 0..∞); `query:limit?`: integer (默认 `20`, 1..20) | `200` `EditableFieldsPage` — 读取规范副本的编辑表单页。 |
| `POST` | `/api/navigation/fields/preview` | 登录 | **Body**: `dataset_id*`: string (len:1..256); `changes*`: FieldEdit[] (items:1..64); `auto_apply?`: boolean \| null | `201` `JobResponse` — 提交编辑字段的只读预览作业。 |
| `POST` | `/api/navigation/fields/previews/{job_id}/apply` | 登录 | `path:job_id*`: string | `201` `JobResponse` — 核对字段预览后确认提交；过期状态返回 409，要求重新预览。 |
| `GET` | `/api/datasets/{dataset_id}/file` | 登录 | `path:dataset_id*`: string (len:1..256); `query:link_name*`: string (len:1..255); `query:path?`: string (默认 `''`, len:0..4096); `query:offset?`: integer (默认 `0`, 0..10000000); `query:limit?`: integer (默认 `100`, 1..500) | `200` `application/octet-stream` `string(binary)` / `206` `application/octet-stream` `string(binary)` / `416` — 返回登记链接目标内普通文件的原字节。 |
| `GET` | `/api/datasets/{dataset_id}/files` | 登录 | `path:dataset_id*`: string (len:1..256); `query:link_name*`: string (len:1..255); `query:path?`: string (默认 `''`, len:0..4096); `query:offset?`: integer (默认 `0`, 0..10000000); `query:limit?`: integer (默认 `100`, 1..500) | `200` `FilePage` — 列出规范入口已登记链接目标内的一页目录项。 |
| `GET` | `/api/datasets/{dataset_id}/parquet` | 登录 | `path:dataset_id*`: string (len:1..256); `query:link_name*`: string (len:1..255); `query:path?`: string (默认 `''`, len:0..4096); `query:offset?`: integer (默认 `0`, 0..10000000); `query:limit?`: integer (默认 `200`, 1..200) | `200` `ParquetPage` — 预览登记链接内parquet结构和有界数据页。 |
| `GET` | `/api/datasets/{dataset_id}/video` | 登录 | `path:dataset_id*`: string (len:1..256); `query:link_name*`: string (len:1..255); `query:path*`: string (len:0..4096); `query:start_s?`: number (默认 `0`, 0..∞); `query:duration_s?`: number (默认 `60`, -∞..300) | `200` `video/mp4` `string(binary)` — 把登记视频的选定时间段转为浏览器可播放的H.264分片MP4。 |
| `GET` | `/api/datasets/{dataset_id}/video-info` | 登录 | `path:dataset_id*`: string (len:1..256); `query:link_name*`: string (len:1..255); `query:path?`: string (默认 `''`, len:0..4096); `query:offset?`: integer (默认 `0`, 0..10000000); `query:limit?`: integer (默认 `100`, 1..500) | `200` `VideoInfo` — 探测登记视频的编码与总时长，供浏览器选择播放方式。 |
| `GET` | `/api/navigation/recovery-block` | 登录 | 无 | `200` `RecoveryBlockResponse` — 读取“导航层恢复失败”标记，供所有页面顶部提示和详情页使用。 |
| `POST` | `/api/navigation/recovery-block/acknowledge` | 管理员 | 无 | `200` `AcknowledgeResponse` — 管理员人工处理后确认：归档日志、记 confirm_navigation_recovery 操作日志、清标记。 |
| `POST` | `/api/datasets/repoint-previews` | 登录 | **Body**: `dataset_id*`: string (len:1..256); `old_prefix*`: string (len:1..∞); `new_prefix*`: string (len:1..∞); `auto_apply?`: boolean \| null | `201` `JobResponse` — 提交单个数据集的只读改指向预览。 |
| `GET` | `/api/navigation/previews/{job_id}` | 登录 | `path:job_id*`: string | `200` `NavigationPreviewResponse` — 读取已完成预览的报告，供查看后确认写入。 |
| `POST` | `/api/navigation/writes` | 登录 | **Body**: `preview_job_id*`: string; `acknowledged_queue_job_ids?`: string[] (默认 `[]`, items:0..10000) | `201` `JobResponse` — 确认改指向预览，统一提交 nav_write_apply。 |
| `POST` | `/api/navigation/classification/remove/preview` | 登录 | **Body**: `kind*`: enum(`scene`, `tasks`); `value*`: string (len:1..∞); `auto_apply?`: boolean \| null | `201` `JobResponse` — 提交指定场景或任务值的全局删除预览。 |
| `POST` | `/api/navigation/classification/rename/preview` | 登录 | **Body**: `kind*`: enum(`scene`, `tasks`); `value*`: string (len:1..128); `target_value*`: string (len:1..128); `auto_apply?`: boolean \| null | `201` `JobResponse` — 提交指定场景或任务值的全局重命名或合并（支持 auto_apply 一键生效）。 |
| `POST` | `/api/navigation/lineage/preview` | 登录 | **Body**: `dataset_id*`: string (len:1..256); `action*`: enum(`add`, `remove`); `input_dataset_ids?`: string[] (默认 `[]`, items:0..8); `note?`: string \| null; `record_id?`: integer \| null; `auto_apply?`: boolean \| null | `201` `JobResponse` — 提交转换来源登记或人工记录删除的只读预览。 |

## 4. 后台作业引擎、并发调度与系统监控（15 端点）

对应路由源码：[`jobs.py`](../../src/rdp/api/jobs.py) · [`monitoring.py`](../../src/rdp/api/monitoring.py)

| 方法 | 路径 | 权限 | 请求参数（Path / Query / JSON Body） | 成功响应与说明 |
|---|---|---|---|---|
| `GET` | `/api/jobs` | 登录 | `query:state?`: JobState \| null; `query:type_name?`: string \| null; `query:q?`: string \| null; `query:exclude_subjobs?`: boolean (默认 `False`); `query:cursor?`: string \| null; `query:limit?`: integer (默认 `100`, 1..100) | `200` `JobListResponse` — 返回按状态筛选、按自增编号倒序的作业游标页。 |
| `POST` | `/api/jobs` | 登录 | **Body**: `type_name*`: string (len:1..64); `parameters*`: object | `201` `JobResponse` — 提交登记类型并原子写操作日志。 |
| `POST` | `/api/jobs/batch-cancel` | 登录 | **Body**: `job_ids*`: string[] (items:1..200) | `200` `BatchCancelResponse` — 按编号列表批量取消排队中或运行中作业；单条已终态或不存在只记跳过，不阻断其余作业。 |
| `POST` | `/api/jobs/example` | 登录 | **Body**: `steps*`: integer (1..10000); `interval_ms*`: integer (0..60000); `failed_steps?`: integer[] (默认 `[]`, items:0..10000); `warning_steps?`: integer[] (默认 `[]`, items:0..10000); `abort_at_step?`: integer \| null | `201` `JobResponse` — 以类型化参数提交“示例：数数”，供表单和 OpenAPI 共同使用。 |
| `GET` | `/api/jobs/{job_id}` | 登录 | `path:job_id*`: string | `200` `JobResponse` — 读取任意作业详情和历史提交人。 |
| `POST` | `/api/jobs/{job_id}/cancel` | 登录 | `path:job_id*`: string | `200` `JobResponse` — 由当前账号请求取消并返回已提交状态。 |
| `GET` | `/api/jobs/{job_id}/log` | 登录 | `path:job_id*`: string | `200` `JobLogResponse` — 读取指定作业的有界日志尾部。 |
| `GET` | `/api/jobs/{job_id}/log-chunk` | 登录 | `path:job_id*`: string; `query:offset?`: integer (默认 `0`, 0..∞); `query:limit_bytes?`: integer (默认 `65536`, 1..65536) | `200` `JobLogChunkResponse` — 按字节偏移增量读取作业日志分片，供页面实时流式展示工具输出（ADR 0013）。 |
| `POST` | `/api/jobs/{job_id}/resubmit` | 登录 | `path:job_id*`: string | `201` `JobResponse` — 从终态记录新建作业，保留重新提交来源。 |
| `GET` | `/api/worker/scheduling` | 登录 | 无 | `200` `SchedulingResponse` — 向全部登录账号返回调度的数据库展示快照。 |
| `GET` | `/api/worker/status` | 登录 | 无 | `200` `WorkerStatusResponse` — 向全部登录账号提供 worker 在线判定。 |
| `GET` | `/api/monitoring/mirror` | 登录 | 无 | `200` `MirrorResponse` — 读取 worker 最近一次镜像检查结果。 |
| `POST` | `/api/monitoring/mirror/check` | 登录 | 无 | `202` `MirrorCheckResponse` — 请求 worker 尽快执行镜像检查，不创建作业。 |
| `GET` | `/api/monitoring/resources` | 登录 | 无 | `200` `ResourceResponse` — 读取本机 CPU、内存及网卡速率。 |
| `GET` | `/api/monitoring/vpn` | 登录 | 无 | `200` `VpnResponse` — 返回本机 VPN 迹象和 worker 的脱敏代理地址。 |

## 5. 极简通用工具库与开源下载凭据（10 端点）

对应路由源码：[`tools.py`](../../src/rdp/api/tools.py) · [`download_tokens.py`](../../src/rdp/api/download_tokens.py)

| 方法 | 路径 | 权限 | 请求参数（Path / Query / JSON Body） | 成功响应与说明 |
|---|---|---|---|---|
| `GET` | `/api/tools` | 登录 | 无 | `200` `ToolListResponse` — 动态只读扫描工具库清单，新增或修改 rdp-tool.toml 立即生效。 |
| `GET` | `/api/tools/runs/{job_id}` | 登录 | `path:job_id*`: string | `200` `ToolRunDetailResponse` — 读取工具运行作业的轻量状态（执行命令、溯源信息、发现的暂存与已入库产物）。 |
| `POST` | `/api/tools/runs/{job_id}/cleanup` | 登录 | `path:job_id*`: string | `201` `JobResponse` — 提交清理某次工具运行残留暂存与本机临时目录的作业。 |
| `POST` | `/api/tools/runs/{job_id}/ingest` | 登录 | `path:job_id*`: string<br>**Body**: `items?`: ToolIngestItem[] (默认 `[]`); `target_dir?`: string \| null | `201` `JobResponse` — 提交将工具暂存产物（全部或选中项、可改名解决冲突）入库的作业。 |
| `POST` | `/api/tools/runs/{job_id}/resume` | 登录 | `path:job_id*`: string | `201` `JobResponse` — 基于已结束/失败/取消的工具运行作业原地续跑，复用原暂存与临时目录。 |
| `POST` | `/api/tools/{tool_id}/preflight` | 登录 | `path:tool_id*`: string<br>**Body**: `mode?`: string \| null; `dataset_id?`: string \| null; `link_name?`: string \| null; `input_path?`: string \| null; `params?`: object | `201` `JobResponse` — 校验参数并提交一个只读工具预检作业，实时流式查看工具输出。 |
| `POST` | `/api/tools/{tool_id}/run` | 登录 | `path:tool_id*`: string<br>**Body**: `mode?`: string \| null; `dataset_id?`: string \| null; `link_name?`: string \| null; `input_path?`: string \| null; `params?`: object; `output_root*`: string; `target_dir?`: string (默认 `'转换'`, len:1..512); `dataset_name?`: string \| null; `ingest_mode?`: IngestMode \| null; `auto_ingest?`: boolean \| null | `201` `JobResponse` — 校验参数并提交独立工具运行作业（按所选模式 requires_gpu 自动选队列）。 |
| `GET` | `/api/downloads/token` | 管理员 | 无 | `200` `TokenState` — 读取状态目录中的凭据存在性。 |
| `PUT` | `/api/downloads/token` | 管理员 | **Body**: `token*`: string(password) | `200` `TokenState` — 将管理员提供的凭据写入私有状态目录。 |
| `DELETE` | `/api/downloads/token` | 管理员 | 无 | `200` `TokenState` — 清除管理员设置的凭据。 |

## 6. 多版本模型架构准入检测与 NAS 权重仓库（24 端点）

对应路由源码：[`models.py`](../../src/rdp/api/models.py) · [`model_schemas.py`](../../src/rdp/api/model_schemas.py)

| 方法 | 路径 | 权限 | 请求参数（Path / Query / JSON Body） | 成功响应与说明 |
|---|---|---|---|---|
| `GET` | `/api/models/architectures` | 登录 | `query:include_retired?`: boolean (默认 `False`) | `200` `ModelArchitecturesResponse` — 列出模型架构及当前账号可见的权重汇总（对成员自动屏蔽禁访根路径）。 |
| `POST` | `/api/models/architectures` | 管理员 | **Body**: `slug*`: string (len:1..64); `name*`: string (len:1..64); `description?`: string \| null; `storage_root_name?`: string \| null; `base_rel_dir?`: string \| null; `weights_rel_dir?`: string \| null; `inherit_default_storage?`: boolean (默认 `True`); `template_id?`: string \| null; `clone_from_arch_id?`: integer \| null; `check_spec?`: CheckSpec \| null | `201` `ModelArchitectureView` — 管理员新建模型架构（支持空白、模板或克隆，支持先留空或继承全局默认权重根）。 |
| `GET` | `/api/models/architectures/{arch_id}` | 登录 | `path:arch_id*`: integer | `200` `ModelArchitectureView` — 读取单个模型架构详情。 |
| `PATCH` | `/api/models/architectures/{arch_id}` | 管理员 | `path:arch_id*`: integer<br>**Body**: `name?`: string \| null; `description?`: string \| null; `storage_root_name?`: string \| null; `base_rel_dir?`: string \| null; `weights_rel_dir?`: string \| null; `check_spec?`: CheckSpec \| null | `200` `ModelArchitectureView` — 管理员更新模型架构；修改检测规范自动递增 spec_version，变更目录绑定重置 pending_create。 |
| `GET` | `/api/models/architectures/{arch_id}/admission-matrix` | 登录 | `path:arch_id*`: integer; `query:only_stale?`: boolean (默认 `False`); `query:auto_verdict?`: enum(`unchecked`, `pass`, `partial_pass`, `warning`, `fail`, `error`) \| null; `query:pipeline_decision?`: enum(`pending_review`, `ready`, `needs_adaptation`, `rejected`) \| null; `query:search?`: string \| null; `query:include_removed?`: boolean (默认 `False`) | `200` `AdmissionMatrixResult` — 获取某模型架构下的全部可见数据集准入矩阵与实时新鲜度（ACL 彻底隔离）。 |
| `POST` | `/api/models/architectures/{arch_id}/checks` | 登录 | `path:arch_id*`: integer<br>**Body**: `dataset_ids*`: string[] (items:1..200); `deep?`: boolean (默认 `False`) | `202` `JobResponse` — 提交多版本 LeRobot 准入检测作业（校验架构存在且全部目标数据集对调用方可见）。 |
| `GET` | `/api/models/architectures/{arch_id}/checks/{dataset_id}` | 登录 | `path:arch_id*`: integer; `path:dataset_id*`: string | `200` `DatasetArchCheckView` — 获取单数据集在指定模型架构下的完整自动检测报告（L1/L2/L3）与人工审核状态。 |
| `PUT` | `/api/models/architectures/{arch_id}/checks/{dataset_id}/review` | 登录 | `path:arch_id*`: integer; `path:dataset_id*`: string<br>**Body**: `manual_checklist?`: ManualChecklistAnswer[] \| null; `pipeline_decision*`: enum(`pending_review`, `ready`, `needs_adaptation`, `rejected`); `decision_note?`: string \| null | `200` `DatasetArchCheckView` — 保存人工复核清单与放行结论，并记录操作审计日志。 |
| `POST` | `/api/models/architectures/{arch_id}/ensure-dir` | 登录 | `path:arch_id*`: integer | `202` `JobResponse` — 提交创建架构物理目录作业（需对绑定权重根具备 read_write 权限或管理员角色）。 |
| `GET` | `/api/models/architectures/{arch_id}/manifest` | 登录 | `path:arch_id*`: integer; `query:only_ready?`: boolean (默认 `False`); `query:include_warn?`: boolean (默认 `True`); `query:exclude_stale?`: boolean (默认 `False`); `query:only_ready_decision?`: boolean (默认 `False`); `query:only_fresh?`: boolean (默认 `False`) | `200` `PassedManifestExport` — 导出经 ACL 严格过滤与跨根子集裁剪后的通过子集清单 JSON。 |
| `POST` | `/api/models/architectures/{arch_id}/manifest/save` | 登录 | `path:arch_id*`: integer<br>**Body**: `include_warn?`: boolean (默认 `True`); `only_ready?`: boolean (默认 `False`); `exclude_stale?`: boolean (默认 `False`) | `200` `SavedManifestResponse` — 将与 GET 完全同口径 ACL 过滤后的通过子集清单原子保存到受控状态目录，供训练/工具直接读取。 |
| `POST` | `/api/models/architectures/{arch_id}/reactivate` | 管理员 | `path:arch_id*`: integer | `200` `ModelArchitectureView` — 管理员重新启用已停用的模型架构。 |
| `POST` | `/api/models/architectures/{arch_id}/retire` | 管理员 | `path:arch_id*`: integer | `200` `ModelArchitectureView` — 管理员停用模型架构（绝不删除物理目录）。 |
| `POST` | `/api/models/architectures/{arch_id}/weights/scan` | 登录 | `path:arch_id*`: integer<br>**Body**: `auto_register?`: boolean (默认 `False`); `default_weight_kind?`: enum(`base`, `pretrain`, `posttrain`, `teacher`, `other`) (默认 `'other'`) | `202` `JobResponse` — 提交模型架构一级权重目录扫描作业（普通扫描需权重根 read，auto_register 需 read_write）。 |
| `GET` | `/api/models/architectures/{arch_id}/weights/scan/latest` | 登录 | `path:arch_id*`: integer | `200` `LatestWeightsScanResponse` — 返回指定模型架构最近一次权重扫描作业状态及未登记一级目录候选快照。 |
| `GET` | `/api/models/datasets/{dataset_id}/summary` | 登录 | `path:dataset_id*`: string | `200` `DatasetModelSummary` — 供数据集详情页嵌入卡片消费：返回各架构准入状态与 ACL 过滤后的关联权重列表。 |
| `GET` | `/api/models/settings` | 登录 | 无 | `200` `ModelSettingsView` — 读取全局默认模型权重存储设置（所有已登录账号可读）。 |
| `PUT` | `/api/models/settings` | 管理员 | **Body**: `default_storage_root_name?`: string \| null; `default_base_rel_dir?`: string \| null | `200` `ModelSettingsView` — 管理员更新全局默认模型权重存储设置并写审计日志。 |
| `GET` | `/api/models/templates` | 登录 | 无 | `200` `ModelTemplatesResponse` — 返回内置预置模型架构模板（含 LingBot-VLA v2 与 LeRobot 各版本基础档位）。 |
| `GET` | `/api/models/weights` | 登录 | `query:arch_id?`: integer \| null; `query:weight_kind?`: enum(`base`, `pretrain`, `posttrain`, `teacher`, `other`) \| null; `query:disk_status?`: enum(`unchecked`, `present`, `missing`, `offline`, `transferring`) \| null; `query:status?`: enum(`active`, `archived`, `retired`) \| null; `query:storage_root_name?`: string \| null; `query:search?`: string \| null | `200` `ModelWeightListResult` — 列出当前账号有权读取的权重台账及总计数/总字节数（ACL 过滤）。 |
| `POST` | `/api/models/weights` | 登录 | **Body**: `arch_id*`: integer (1..∞); `name*`: string (len:1..64); `storage_rel_path*`: string (len:1..240); `description?`: string \| null; `weight_kind?`: enum(`base`, `pretrain`, `posttrain`, `teacher`, `other`) (默认 `'other'`); `dataset_ids?`: string[] (默认 `[]`) | `201` `ModelWeightView` — 手动登记或占位模型权重并返回完整落盘路径（若命中最近一次扫描快照则直接带入就绪体积与文件数）。 |
| `GET` | `/api/models/weights/{weight_id}` | 登录 | `path:weight_id*`: integer | `200` `ModelWeightView` — 读取单条权重详情（无对应存储根读权限报 403）。 |
| `PATCH` | `/api/models/weights/{weight_id}` | 登录 | `path:weight_id*`: integer<br>**Body**: `name?`: string \| null; `description?`: string \| null; `weight_kind?`: enum(`base`, `pretrain`, `posttrain`, `teacher`, `other`) \| null; `dataset_ids?`: string[] \| null; `status?`: enum(`active`, `archived`, `retired`) \| null | `200` `ModelWeightView` — 编辑权重元数据（name/description/weight_kind/dataset_ids/status），不触碰磁盘。 |
| `POST` | `/api/models/weights/{weight_id}/status` | 登录 | `path:weight_id*`: integer<br>**Body**: `status*`: enum(`active`, `archived`, `retired`) | `200` `ModelWeightView` — 归档、停用或恢复权重状态（绝不提供物理删盘）。 |

## 7. 机器人资产、采集词表、说明档与 M5 实时预览（22 端点 + 1 静态边界）

对应路由源码：[`collection.py`](../../src/rdp/api/collection.py) · [`robot_profiles.py`](../../src/rdp/api/robot_profiles.py) · [`preview.py`](../../src/rdp/api/preview.py) · [`lichtblick.py`](../../src/rdp/api/lichtblick.py)

| 方法 | 路径 | 权限 | 请求参数（Path / Query / JSON Body） | 成功响应与说明 |
|---|---|---|---|---|
| `GET` | `/api/collection-vocabulary` | 登录 | 无 | `200` `VocabularyResponse` — 返回采集方式和用途两个完整词表。 |
| `POST` | `/api/collection-vocabulary/methods` | 登录 | **Body**: `name*`: ShortName; `data_origin*`: CollectionOrigin | `201` `MethodResponse` — 创建采集方式并记录操作日志。 |
| `PUT` | `/api/collection-vocabulary/methods/{id}` | 登录 | `path:id*`: integer (1..9223372036854775807)<br>**Body**: `name*`: ShortName; `data_origin*`: CollectionOrigin | `200` `MethodResponse` — 修改采集方式并记录操作日志。 |
| `DELETE` | `/api/collection-vocabulary/methods/{id}` | 登录 | `path:id*`: integer (1..9223372036854775807) | `204` — 删除采集方式并记录操作日志。 |
| `POST` | `/api/collection-vocabulary/methods/{id}/restore` | 登录 | `path:id*`: integer (1..9223372036854775807) | `200` `MethodResponse` — 恢复采集方式并记录操作日志。 |
| `POST` | `/api/collection-vocabulary/methods/{id}/retire` | 登录 | `path:id*`: integer (1..9223372036854775807) | `200` `MethodResponse` — 停用采集方式并记录操作日志。 |
| `POST` | `/api/collection-vocabulary/purposes` | 登录 | **Body**: `name*`: ShortName | `201` `PurposeResponse` — 创建用途并记录操作日志。 |
| `PUT` | `/api/collection-vocabulary/purposes/{id}` | 登录 | `path:id*`: integer (1..9223372036854775807)<br>**Body**: `name*`: ShortName | `200` `PurposeResponse` — 修改用途并记录操作日志。 |
| `DELETE` | `/api/collection-vocabulary/purposes/{id}` | 登录 | `path:id*`: integer (1..9223372036854775807) | `204` — 删除用途并记录操作日志。 |
| `POST` | `/api/collection-vocabulary/purposes/{id}/restore` | 登录 | `path:id*`: integer (1..9223372036854775807) | `200` `PurposeResponse` — 恢复用途并记录操作日志。 |
| `POST` | `/api/collection-vocabulary/purposes/{id}/retire` | 登录 | `path:id*`: integer (1..9223372036854775807) | `200` `PurposeResponse` — 停用用途并记录操作日志。 |
| `GET` | `/api/robots` | 登录 | 无 | `200` `RobotsResponse` — 列出全部机器人，包括停用项。 |
| `POST` | `/api/robots` | 登录 | **Body**: `name*`: Name; `robot_model*`: Name; `serial_number?`: Name \| null; `macs?`: RobotMac[] (默认 `[]`, items:0..8); `address?`: string \| null; `ssh_port?`: integer (默认 `22`, 1..65535); `ssh_user?`: string \| null | `201` `RobotResponse` — 创建机器人并记录操作日志。 |
| `GET` | `/api/robots/model-options` | 登录 | 无 | `200` `ModelOptionsResponse` — 合并机器人登记与数据集索引中的型号候选。 |
| `GET` | `/api/robots/ssh-public-key` | 登录 | `query:robot_id*`: integer (1..9223372036854775807) | `200` `SshPublicKey` — 只读展示平台公钥和指定机器人的手动安装命令。 |
| `PUT` | `/api/robots/{robot_id}` | 登录 | `path:robot_id*`: integer (1..9223372036854775807)<br>**Body**: `name*`: Name; `robot_model*`: Name; `serial_number?`: Name \| null; `macs?`: RobotMac[] (默认 `[]`, items:0..8); `address?`: string \| null; `ssh_port?`: integer (默认 `22`, 1..65535); `ssh_user?`: string \| null | `200` `RobotResponse` — 修改机器人并记录操作日志。 |
| `DELETE` | `/api/robots/{robot_id}` | 登录 | `path:robot_id*`: integer (1..9223372036854775807) | `204` — 删除机器人并记录操作日志。 |
| `POST` | `/api/robots/{robot_id}/restore` | 登录 | `path:robot_id*`: integer (1..9223372036854775807) | `200` `RobotResponse` — 恢复机器人并记录操作日志。 |
| `POST` | `/api/robots/{robot_id}/retire` | 登录 | `path:robot_id*`: integer (1..9223372036854775807) | `200` `RobotResponse` — 停用机器人并记录操作日志。 |
| `GET` | `/api/robot-profiles` | 登录 | 无 | `200` `RobotProfileList` — 向登录账号返回说明档摘要和未知事实数量。 |
| `GET` | `/api/robot-profiles/{profile}` | 登录 | `path:profile*`: string | `200` `RobotProfile` — 向登录账号返回指定说明档的结构化全文。 |
| `GET` | `/api/robots/{robot_id}/preview-layout` | 登录 | `path:robot_id*`: integer (1..9223372036854775807) | `200` `object` — 为已登记机器人生成可供同源查看器导入的布局。 |
| `GET` | `/lichtblick/{path:path}` *(非 OpenAPI)* | 登录 | `path:path*`: string (静态包相对路径) | `200` 离线自托管 Lichtblick 静态资源（独立严格 CSP，入口 HTML `no-cache`、静态资产 `max-age=86400`，未安装返回带安装命令的 `404` 诊断） |

> 注：机器人连接检查（`robot_connection_check`）与实时预览启停（`robot_preview_start` / `robot_preview_stop`）通过 `POST /api/jobs` 提交，参数体为 `{"robot_id": <int>}`。

## 核心枚举与嵌套 Schema 速查

### 1. 常用枚举值

| 枚举名 | 允许取值 |
|---|---|
| `Role` | `administrator` · `member` |
| `AccountStatus` | `enabled` · `disabled` |
| `StorageUsageKind` | `dataset` · `model_weights` · `mixed` |
| `StoragePermission` | `none` · `read` · `read_write` |
| `JobState` | `queued` · `running` · `cancelling` · `completed` · `cancelled` · `interrupted` |
| `DataOrigin` | `real` · `umi` · `ego` · `simulation` · `open_source` · `unknown` |
| `View` | `task` · `format` |
| `CollectionStatus` | `planned` · `collecting` · `done` |
| `CollectionOrigin` | `真机采集` · `UMI 采集` · `ego 采集` · `仿真生成` |
| `LoginKind` | `login` · `logout` · `session_expired` |
| `LoginResult` | `success` · `wrong_password` · `disabled` · `waiting` · `account_missing` · `failure` |
| `OperationResult` | `success` · `failure` |

### 2. 关键嵌套数据模型

| 模型名 | 核心字段（`*` 必填，`?` 可选） |
|---|---|
| `ProblemResponse` | `type?`, `title*`, `status*`, `detail*`, `category*`, `diagnostics?`, `error_id*` |
| `CheckSpec` | `lerobot_profile?`, `allowed_versions?`, `forbid_path_whitespace?`, `min_fps?`, `max_fps_warn?`, `max_state_dim_warn?`, `require_zero_b_frames?`, `require_scalar_columns_unwrapped?`, `require_v3_tasks_string_index?`, `sample_episodes?`, `min_episode_frames_warn?`, `min_cameras_warn?`, `wide_aspect_ratio_warn?`, `same_frame_overall_threshold?`, `same_frame_dim_threshold?`, `range_jump_ratio_warn?`, `outlier_abs_warn?`, `max_meta_bytes?`, `ffprobe_timeout_s?`, `manual_checklist?` |
| `ManualChecklistAnswer` | `key*`, `status?`, `note?` |
| `ApplyItemSelection` | `item_id*`, `kind*`, `dataset_name?`, `data_origin?`, `container_mode?`, `rename_mode?`, `tasks?`, `robot_model?`, `scene?`, `link_name?` |
| `ExistingUpdateCandidate` | `item_id*`, `dataset_id*`, `dataset_name*`, `canonical_entry_path*`, `storage_root_name*`, `update_kinds*`, `added_subsets?`, `missing_links?`, `surviving_links?`, `missing_sources?`, `dead_subtask_source_ids?`, `source_version_updates?`, `repointed_prefixes?`, `meta_changes?`, `detected_format?`, `default_selected?`, `summary?`, `expected_link_targets?` |
| `FirstLink` | `name*`, `target_path*`, `fallback_format?` |
| `FormatEntrySelection` | `format*`, `version?` |
| `DatasetInformation` | `fields?`, `robot_model?`, `scene?`, `tasks?`, `fps?` |
| `CollectionInformation` | `status*`, `method_id*`, `purpose_id*`, `robot_ids*` |
| `FieldEdit` | `document*`, `expected_sha256?`, `path*`, `value*` |
| `ToolIngestItem` | `relative_name*`, `dataset_name?` |

### 3. 审计操作类型 `OperationType`（共 52 项）

`create_robot`, `update_robot`, `retire_robot`, `restore_robot`, `delete_robot`, `create_collection_term`, `update_collection_term`, `retire_collection_term`, `restore_collection_term`, `delete_collection_term`, `create_account`, `set_role`, `disable_account`, `enable_account`, `reset_password`, `reset_password_from_ops`, `delete_account`, `change_password`, `create_first_admin`, `set_retention`, `set_download_token`, `clear_download_token`, `submit_job`, `cancel_job`, `rebuild_index`, `create_link`, `create_dataset`, `repoint_dataset`, `edit_dataset_fields`, `consolidate_task_datasets`, `set_data_origin`, `revert_change`, `rollback_navigation_write`, `confirm_navigation_recovery`, `sync_storage_datasets`, `create_storage_root`, `update_storage_root`, `delete_storage_root`, `set_storage_root_permissions`, `add_storage_scan_ignore`, `remove_storage_scan_ignore`, `dismiss_storage_path_migration`, `create_model_architecture`, `update_model_architecture`, `retire_model_architecture`, `restore_model_architecture`, `create_model_weight`, `update_model_weight`, `retire_model_weight`, `restore_model_weight`, `review_dataset_architecture`, `update_model_settings`
