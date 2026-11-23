# 环境事实更新：AgiBot 完整工作流与松灵 Pika 接入

核对日期：2026-11-22。本页追加补充 [0015](0015-环境事实更新-工作区与双远端发布.md) 与 [0016](0016-环境事实更新-AgiBot工具与部署.md)，不改写原记录；实际运行、代码与部署以本地 Git、工具登记目录与服务状态为准。

## 本地主线与工作流变化

1. **AgiBot Alpha 与 G2 网页完整工作流已合入本地 `main`**：
   - 工单 `m4.6-agibot-tool-workflows/01–04` 已全部完成并并入本地 `main`（至 `727e52f`）：从数据集详情页进入「AgiBot 清洗与转换」或「G2 清洗与转换」抽屉，只需先选择深度策略（`keep` / `remove`）即可触发完整受管预览与冻结报告。
   - **可选范围与区间编辑**：Alpha（`task_ids`）与 G2（`task_keys`）均支持可选任务范围（默认全量）；确认前支持安全编辑每集裁帧/删除区间，经 worker 复算保护帧（Alpha `action_config`、G2 单点/区间关键帧与接管标注等）与原始时间戳后重新冻结摘要。G2 在 `depth = "keep"` 时若尝试删除内部区间，因裁剪重编码无法保证 10 位深度无损而被服务端明确阻断。
   - **输出存储根、自定义目标路径与 G2 扁平输出（`727e52f`）**：打开抽屉时自动扫描 `/api/storage-roots`（带「重新扫描存储根」按钮），用户可选择在线可写存储根（`output_root`）及相对目标目录（`target_dir`，Alpha 默认 `agibot_world_alpha`、G2 默认 `agibot_world_2026`；API 省略时保留 `转换` 兼容）。每个任务作为独立数据集落盘在 `<存储根>/<目标路径>/<任务名称>/` 下；G2 自动剥离解包产生的末尾 `/data`，直接生成 `<存储根>/<目标路径>/<任务名称>/<episode_id>/{data, meta, videos}`。
   - **暂存自动清理**：Alpha / G2 单任务入库成功后自动清理本任务 `暂存/转换/<作业编号>`，同批可执行任务全部入库后自动清理对应 `暂存/工作流/<预览作业编号>` 或 `暂存/G2/<预览作业编号>`；预览作业取消时一并清理预览暂存目录。MCAP 常规 `cleaned/` 暂存行为保持不变。
   - **NFSv3 兼容性加固**：`3a039dd` 与 `1517ad4` 分别补充 `O_NOATIME` 遭 `EPERM` 时的普通打开回退、入库换名 `_rename_noreplace` 在 NFSv3 返回 `EINVAL` 时的核查回退，并隔离 G2 父子重叠登记源、移除仓库中遗留的 `tools/agibot2lerobot-g2/`。

2. **松灵 Pika 托管转换接入已从 `t/m4.7-01-pika-integration` 并入本地 `main`**：
   - 外置独立工具位于 `/mnt/datasets/工具/pika2lerobot/`；平台托管适配代码位于 `src/rdp/tools/pika_managed/`，平台作业契约、产物核验与前缀移动入库位于 `src/rdp/jobs/pika.py`、`src/rdp/jobs/cleaning/_pika.py`、`src/rdp/jobs/conversion/_pika_product.py` 等模块，格式目录登记增加 `pika_native`（无版本层）。
   - **登记前置条件**：由于 `/mnt/datasets/工具/` 对开发代理只读，代码合并仅包含 `src/rdp/tools/pika_managed/` 与后端/前端适配；生产上激活 `pika2lerobot`，需管理员按 `src/rdp/tools/pika_managed/README.md` 制作只读托管副本（`pika2lerobot-managed`）并在 `tools/pika2lerobot/tool.toml` 登记真实指纹、在 `multi_pika_data_params.yaml` 追加 `rdp: {fallback_task: ...}`，再登记 `pika_native` 数据源。

3. **后端测试目录重构与分支清理（2026-11-22）**：
   - 170 个后端测试模块及专用夹具按功能整理至 `tests/<功能模块>/`（详见 `tests/README.md`），根目录仅保留 `conftest.py`、`fixtures/` 与少数给 `scripts/drills/` 复用的兼容入口。
   - 已按负责人指令删除废弃工作树与分支 `t/m46-subsets-01-migration`。

## 部署、远端与本机现状边界

- **本地代码 vs 远端 vs 生产部署**：截至本次文档同步，本地 `main` 领先 `origin/main` 与 `personal/main`（`90b32c4`）；本机运行中的部署 `~/.local/opt/rdp` 仍停留在 `0.1.0 (1517ad4)`，需经标准 `scripts/upgrade.sh` 升级并重启服务后，前端与 worker 才会具备 `727e52f` 的自定义目标路径、G2 去 `/data`、自动清理暂存及 Pika 支持。
- **已取消的旧预览作业**：`#1520`（旧版 G2 全量预览）与 `#1521`（Alpha 全量预览）已取消停止；`#1520` 在升级前取消时留下的 `/mnt/nas_platform/暂存/G2/1520` 旧目录需按需手动清理。
