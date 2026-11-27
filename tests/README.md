# 后端测试

按主要被测功能存放。某项功能的 API 测试和专用辅助脚本放在同一个目录。跨功能复用辅助脚本时，使用完整的包路径，例如 `from tests.support.nav_manifest import FakeNavigation`。

| 目录 | 主要覆盖 |
|---|---|
| [`accounts/`](accounts/) | 账号、鉴权、会话与权限 |
| [`audit/`](audit/) | 审计记录、查询与迁移 |
| [`datasets/`](datasets/) | 数据集浏览、扫描、索引、统计和文件查看 |
| [`navwrite/`](navwrite/) | 创建、改指向、字段编辑、血缘与导航层写入恢复 |
| [`collection/`](collection/) | 采集任务与词表、[机器人连接](collection/robots/)、[实时预览和 ROS 转发](collection/preview/) |
| [`jobs/`](jobs/) | 作业、进度、资源、worker、[调度](jobs/scheduling/)和[下载入库](jobs/downloads/) |
| [`storage/`](storage/) | 存储根配置、挂载识别与访问判定 |
| [`monitoring/`](monitoring/) | 网络、系统资源与镜像监控 |
| [`ops/`](ops/) | 命令行、安装、升级、进程启停和索引重建 |
| [`api/`](api/) | 应用装配、HTTP 错误、数据库接入与 OpenAPI 导出 |
| [`infra/`](infra/) | 配置、日志、诊断、状态、时间及[数据库](infra/db/) |
| [`checks/`](checks/) | 工程检查链与契约检查器 |
| [`support/`](support/) | 假导航层、测试路径审计及其自测 |

公共 pytest 夹具由根目录的 [`conftest.py`](conftest.py) 提供。固定样本集中在 [`fixtures/`](fixtures/)，包括假导航层与挂载快照。历史 `*_tdd_evidence.json` 随对应功能归档。

从仓库根目录运行指定功能的测试，例如 `.venv/bin/pytest tests/jobs`。全量检查用 `make check`。常规测试使用仓库样本、临时目录和替身。前端 Vitest 测试在 `src/web/src/`。
