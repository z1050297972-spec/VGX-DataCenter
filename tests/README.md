# 后端测试

按主要被测功能存放。某项功能的 API 测试和专用辅助脚本放在同一个目录。跨功能复用辅助脚本时，使用完整的包路径，例如 `from tests.support.nav_manifest import FakeNavigation`。

| 目录 | 主要覆盖 |
|---|---|
| [`accounts/`](accounts/) | 账号、鉴权、会话与权限 |
| [`audit/`](audit/) | 审计记录、查询与迁移 |
| [`datasets/`](datasets/) | 数据集浏览、扫描、索引、统计和文件查看 |
| [`navwrite/`](navwrite/) | 创建、改指向、字段编辑、血缘与导航层写入恢复 |
| [`collection/`](collection/) | 采集任务与词表、[机器人连接](collection/robots/)、[实时预览和 ROS 转发](collection/preview/) |
| [`jobs/`](jobs/) | 作业、进度、资源、worker、[调度](jobs/scheduling/)、纯 CLI 工具与 `rdp-dl` 下载回执集成 |
| [`tools/`](tools/) | 动态工具清单（`rdp-tool.toml` / `_manifests/*.toml`）、参数组装与流式执行 |
| [`storage/`](storage/) | 存储根配置、挂载识别、5 项只读探针与访问判定 |
| [`storage_access/`](storage_access/) | 动态存储根 SQLite 仓、三层动态排除与用户级 ACL 彻底隔离 |
| [`storage_sync/`](storage_sync/) | 管理员一键扫描存储根、路径迁移折叠与两阶段批量动态同步 |
| [`models/`](models/) | 模型架构模板、零 `lerobot` 依赖多版本准入检测与放法 1 权重仓库 |
| [`monitoring/`](monitoring/) | 网络、系统资源与自包含镜像监控 |
| [`ops/`](ops/) | 命令行、`status` 诊断摘要、`drain`、`rebuild-index`、`restore-nav`、安装与升级 |
| [`api/`](api/) | 应用装配、HTTP 错误、HF Token、数据库接入与 OpenAPI 导出 |
| [`infra/`](infra/) | 配置、日志、诊断、状态、时间及[数据库迁移](infra/db/) |
| [`integration/`](integration/) | Platform v2 跨模块端到端联调与权限隔离集成测试 |
| [`checks/`](checks/) | 工程检查链与依赖/规范门禁校验 |
| [`support/`](support/) | 假导航层、测试路径审计及其自测 |

公共 pytest 夹具由根目录的 [`conftest.py`](conftest.py) 提供。固定样本集中在 [`fixtures/`](fixtures/)，包括假导航层与挂载快照。历史 `*_tdd_evidence.json` 随对应功能归档。

从仓库根目录运行指定功能的测试，例如 `.venv/bin/pytest tests/jobs`。全量检查用 `make check`。常规测试使用仓库样本、临时目录和替身。前端 Vitest 测试在 `src/web/src/`。
