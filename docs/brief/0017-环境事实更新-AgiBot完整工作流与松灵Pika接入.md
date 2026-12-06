# 0017 环境事实更新：AgiBot 完整工作流与松灵 Pika 接入

> - **核对日期**：2026-11-22
> - **类别**：环境事实更新（只追加，不改写）
> - **承接关系**：追加补充 [0015](0015-环境事实更新-工作区与双远端发布.md) 与 [0016](0016-环境事实更新-AgiBot工具与部署.md)，不改写原记录
> - **主题**：AgiBot Alpha / G2 网页完整工作流并入主线、松灵 Pika 托管转换接入、后端测试目录重构与线上落差
> - **说明**：实际运行、代码与部署以本地 Git、工具登记目录与服务状态为准。

## 1. 本地主线与工作流变化

### 1.1 AgiBot Alpha 与 G2 网页完整工作流并入本地 `main`

工单 `m4.6-agibot-tool-workflows/01–04` 已全部完成并合入本地 `main`（至提交 `727e52f`）。从数据集详情页进入「AgiBot 清洗与转换」或「G2 清洗与转换」抽屉后，只需先选择深度策略（`keep` / `remove`），即可触发完整受管预览并生成冻结报告。

- **可选任务范围与安全编辑裁帧区间**：
  - Alpha（`task_ids`）与 G2（`task_keys`）都支持按需圈选任务范围，默认全量。
  - 确认执行前，支持安全编辑每集的裁帧或删除区间；改完后由 worker 重新核算保护帧（Alpha 的 `action_config`、G2 的单点/区间关键帧与接管标注等）以及原始时间戳，再重新冻结摘要。
  - G2 在 `depth = "keep"` 模式下若尝试删除内部区间，由于裁剪重编码无法保证 10 位深度无损，会被服务端明确拦下。
- **自定义输出路径与 G2 扁平输出（`727e52f`）**：
  - 打开抽屉时自动扫描 `/api/storage-roots`（附带「重新扫描存储根」按钮），可选择在线可写存储根（`output_root`）和相对目标目录（`target_dir`）。
  - Alpha 默认目标目录为 `agibot_world_alpha`，G2 默认为 `agibot_world_2026`；API 省略该参数时仍保留 `转换` 以保持兼容。
  - 每个任务作为独立数据集落盘在 `<存储根>/<目标路径>/<任务名称>/` 下；G2 会自动剥离解包多出来的末尾 `/data`，直接生成 `<存储根>/<目标路径>/<任务名称>/<episode_id>/{data, meta, videos}`。
- **暂存目录自动清理**：
  - Alpha / G2 单任务入库成功后，自动清理本任务的 `暂存/转换/<作业编号>`。
  - 同批可执行任务全部入库后，自动清理对应的 `暂存/工作流/<预览作业编号>` 或 `暂存/G2/<预览作业编号>`；预览作业取消时，也会一并清理预览暂存目录。
  - MCAP 常规的 `cleaned/` 暂存逻辑保持不变。
- **NFSv3 兼容性加固（`3a039dd`、`1517ad4`）**：
  - 补充 `O_NOATIME` 遭遇 `EPERM` 时的普通打开回退，以及入库换名 `_rename_noreplace` 在 NFSv3 返回 `EINVAL` 时的核查回退。
  - 隔离 G2 父子重叠登记源，移除仓库中遗留的 `tools/agibot2lerobot-g2/`。

### 1.2 松灵 Pika 托管转换接入本地 `main`

松灵 Pika 托管转换适配已从 `t/m4.7-01-pika-integration` 并入本地 `main`：

- **工具与模块位置**：外置独立工具位于 `/mnt/datasets/工具/pika2lerobot/`；平台托管适配代码位于 `src/rdp/tools/pika_managed/`；作业契约、产物核验与前缀移动入库位于 `src/rdp/jobs/pika.py`、`src/rdp/jobs/cleaning/_pika.py`、`src/rdp/jobs/conversion/_pika_product.py` 等模块。格式目录登记新增 `pika_native`（无版本层）。
- **生产启用前置条件**：由于 `/mnt/datasets/工具/` 对开发代理只读，代码合并仅包含 `src/rdp/tools/pika_managed/` 与前后端适配。要在生产上激活 `pika2lerobot`，需由管理员按 `src/rdp/tools/pika_managed/README.md` 完成三步：
  - 制作只读托管副本 `pika2lerobot-managed`；
  - 在 `tools/pika2lerobot/tool.toml` 中登记真实指纹，并在 `multi_pika_data_params.yaml` 追加 `rdp: {fallback_task: ...}`；
  - 最后在平台登记 `pika_native` 数据源。

### 1.3 后端测试目录重构与分支清理（2026-11-22）

- 170 个后端测试模块及专用夹具已按功能模块整理至 `tests/<功能模块>/`（详见 `tests/README.md`），`tests/` 根目录只保留 `conftest.py`、`fixtures/` 及少数给 `scripts/drills/` 复用的兼容入口。
- 已按负责人指令删除废弃工作树与分支 `t/m46-subsets-01-migration`。

## 2. 部署、远端与本机现状边界

- **本地代码、远端与生产部署存在版本差**：截至本次文档同步，本地 `main` 领先 `origin/main` 与 `personal/main`（`90b32c4`）；本机运行中的部署 `~/.local/opt/rdp` 仍停留在 `0.1.0 (1517ad4)`。需经标准 `scripts/upgrade.sh` 升级并重启服务后，前端与 worker 才会具备 `727e52f` 的自定义目标路径、G2 去 `/data`、自动清理暂存及 Pika 支持。
- **已取消的旧预览作业**：`#1520`（旧版 G2 全量预览）与 `#1521`（Alpha 全量预览）均已取消停止；其中 `#1520` 在升级前取消时留下的 `/mnt/nas_platform/暂存/G2/1520` 旧目录需按需手动清理。
