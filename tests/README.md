# 后端测试目录说明

后端测试按**主要被测功能**分目录存放。每个功能的 API 测试和专用辅助脚本放在同一个目录下；如果多个功能都要复用某个辅助工具，则统一放在 `support/` 下，并通过完整包路径导入，例如：

```python
from tests.support.nav_manifest import FakeNavigation
```

---

## 目录分布

| 目录 | 覆盖范围 |
|---|---|
| [`accounts/`](accounts/) | 账号管理、鉴权、会话与角色权限 |
| [`audit/`](audit/) | 操作日志、登录日志查询与迁移 |
| [`datasets/`](datasets/) | 单目录数据集索引、分类统计、多格式筛选、大小统计、原文件查看与 Episode 同步回放 |
| [`navwrite/`](navwrite/) | 新建数据集、改指向、字段与批量分类编辑、血缘写入、`migrate-nav` 离线迁移与失败恢复 |
| [`collection/`](collection/) | 采集任务与受控词表、[机器人连接](collection/robots/)、[实时预览与 ROS 转发](collection/preview/) |
| [`jobs/`](jobs/) | 作业生命周期、进度、资源分配、worker、[调度](jobs/scheduling/)、纯 CLI 工具及 `rdp-dl` 回执集成 |
| [`tools/`](tools/) | 动态工具清单（`rdp-tool.toml` / `_manifests/*.toml`）、参数组装与流式执行 |
| [`storage/`](storage/) | 存储根配置、挂载识别、5 项只读探针与访问判定 |
| [`storage_access/`](storage_access/) | 动态存储根 SQLite 存储、三层动态排除与用户级 ACL 隔离 |
| [`storage_sync/`](storage_sync/) | 管理员一键扫描存储根、路径迁移折叠与两阶段批量同步 |
| [`models/`](models/) | 模型架构模板、零 `lerobot` 依赖多版本准入检测、架构关联权重与独立模型权重仓库 |
| [`monitoring/`](monitoring/) | 网络连通性、系统资源与自包含镜像监控 |
| [`ops/`](ops/) | 运维子命令、`status` 摘要、`drain`、`rebuild-index`、`migrate-nav`、`restore-nav`、`inspect-lerobot`、安装与升级 |
| [`api/`](api/) | 应用装配、HTTP 错误响应、HF Token、数据库接入与 OpenAPI 导出 |
| [`infra/`](infra/) | 配置、日志、诊断、状态目录、时间处理与[数据库迁移](infra/db/) |
| [`integration/`](integration/) | Platform v2 跨模块端到端联调与权限隔离集成测试 |
| [`checks/`](checks/) | 工程检查链与依赖、规范门禁校验 |
| [`support/`](support/) | 假导航层、测试路径安全审计及其自测 |

---

## 公共夹具与测试样本

- 公共 pytest 夹具集中在根目录的 [`conftest.py`](conftest.py)。
- 固定样本放在 [`fixtures/`](fixtures/)，包含假导航层与挂载快照。
- 历史 `*_tdd_evidence.json` 随各自功能目录归档。
- 所有常规测试只使用仓库内置样本、测试私有临时目录和替身，不碰真实数据盘与导航层。

---

## 运行方式

在仓库根目录执行：

```bash
# 运行单个模块的后端测试
.venv/bin/pytest tests/jobs

# 运行全量检查（包含前后端静态检查、类型同步与全部测试）
make check
```

前端 Vitest 测试随源码存放在 `src/web/src/` 下，不由本目录承载。
