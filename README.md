# VGX-DataCenter

面向工作站与 NAS 的机器人数据管理平台，通过统一 Web 界面把**数据集浏览、开源数据下载、机器人登记、工具转换、实时预览和采集录制**串到一起。

技术栈为 Python + React，原生运行在 Linux 上；Python 包名、运维命令和 systemd 服务名沿用 `rdp`。

[首次阅读](Read_First_What%27re_Files_Meaning%3F.md) · [架构与数据流](docs/manual/架构与数据流手册.md) · [API 参考](docs/manual/API参考手册.md) · [系统截图](#系统截图与终端示例) · [安装](#环境安装) · [功能与路线](#功能介绍) · [运行与升级](#代码运行方式) · [使用示例](#使用示例) · [使用手册](docs/manual/使用手册.md)

---

## 核心能力一览

- **数据集与导航层管理**：多维筛选、双布局浏览、就地编辑 14 项说明与原文件只读预览。
- **动态存储根与用户级彻底隔离**（[ADR 0014](docs/adr/0014-动态存储根与用户级彻底隔离.md)，2026-12-05 交付）：
  - 存储根迁入 SQLite（首次空表启动自动从 `config.toml` 导入），宿主机挂载后可在 `/storage-roots` 通过 **5 项只读探针**（5 秒超时、绝不写盘）校验并免重启热登记；
  - 支持同一 NAS 下互不嵌套兄弟子目录继承 `mount_point`；
  - `/storage-roots` 与 `/accounts` 双向提供「按盘 / 按人」配权抽屉，Web 与 Worker 双端落实 `none` / `read` / `read_write` 彻底隔离。
- **一键扫描存储根与两阶段动态同步**（[ADR 0015](docs/adr/0015-存储根一键扫描与批量动态同步.md)，2026-12-05 交付）：
  - `/datasets` 顶栏与 `/consistency` 面板提供仅管理员可见的「一键扫描存储根」宽审阅抽屉（分 6 组展示差异，新增默认来源「未知」并支持顶部批量设置）；
  - 支持同构拆合不跨根、路径迁移折叠、三层动态排除，以及疑似整库移除默认不勾选（确认后安全移入 `已移除/<dataset_id>_<name>/`，绝不删真实数据）；
  - 配套跨进程 `fcntl.flock` 导航写锁、锁内 `prepare_locked` 100% 保留人工标注、批前轻量导航快照与 `rdp restore-nav` 停服恢复。
- **多版本模型架构准入检测与 NAS 权重仓库**（[ADR 0016](docs/adr/0016-多版本模型架构准入检测与权重仓库.md)，2026-12-05 交付，2026-12-10 底座升级）：
  - 底部主菜单新增 `/models`（含「架构与规则」「数据准入矩阵」「权重仓库」三页签），并在 `/datasets/$id` 详情页嵌入「模型架构准入与关联权重」卡片；
  - 内置 6 套预置模板（含 `LingBot-VLA v2` 与 LeRobot `0.3.x`–`0.6.x+`），零 `torch` / `lerobot` 依赖，采用 `pyarrow` + 进程内 `av`（PyAV，未知字段回退有界 `ffprobe`）输出 L1/L2/L3 报告，支持全量时间线与视频段核验、`stats_validity` 数学边界与异常 z-score 定位、拆分键同帧拷贝探测及 `incomplete` 截断阻断；
  - 新增 `rdp inspect-lerobot --deep <dir>` 本地路径直检 CLI（与 `/models` 共用同一内核，无需登记数据库即可检验本机暂存目录）；支持 `partial_pass`、ACL 过滤清单导出、`data_signature` 失效联动与一级权重目录扫描（带 `transferring` 防呆）。详见 [Platform v2 交付基线](docs/brief/0022-环境事实更新-Platform-v2三功能交付.md)。
- **开源下载（方案 A：`rdp-dl` 终端工作台）**：零依赖 `rdp-dl` CLI + 平台一键纯 CLI 后台执行，校验通过后自动写入 `.download_receipt.json` 实现下载血缘溯源。
- **极简通用工具库与实时流式运行**（[ADR 0012](docs/adr/0012-去掉工具与离线包的硬编码指纹准入锁.md) / [ADR 0013](docs/adr/0013-极简工具接口与纯CLI流式接入.md)）：`/tools` 提供 3×3 九宫格卡片视图、多字段即搜、分类胶囊与独立详情页（带一键复制终端命令与失败摘要），支持 `gpu_count` 多卡透传、原位工具 `modifies_input` 完工自动刷 `data_revision` 签名，以及存储/准入扫描统一跳过 `.incoming*` / `.rdp-staging` 暂存目录；通过声明式 TOML 动态接入全部 14 个工具（含 `mcap2lerobot`、`agibot2lerobot`、`egopro2lerobot`、`rdp-dl`、`lerobot_lingbot_adapters`、`lingbot_pretrain_utils` 等）。
- **机器人登记、人工血缘与 R1 Lite 实时预览**：支持设备登记、采集词表、连接检查与自托管 Lichtblick 真机预览。采集录制（M6）规划中。

> **分支与部署现状（2026-12-10 底座升级同步）**
> - 本地与双远端（`origin` / `personal`）仅保留两条长期分支：唯一平台主线 **`main`**（数据库迁移头 `0023_platform_v2_foundation`，已含 `/tools` 九宫格重构与 WP2 全量静态检查/PyAV/`rdp inspect-lerobot` CLI）与独立工具源码孤儿分支 **`tool-ensemble`**（已含 WP1/WP3/WP4 通用适配器、统一 `.dataset_seal.json` 封版、FP64 `norm-stats`、单源 `build-release`、原子 `publish-nas` 与集群实读签收，两者互不合并）。
> - 本机当前单实例部署运行在 **`8601`** 端口（`~/.local/opt/rdp-8601`）；全新执行 `scripts/setup.sh` 的默认路径与端口仍为 `~/.local/opt/rdp` 与 `8600`。
> - 详见 [主分支收口与方案 A 开源下载基线](docs/brief/0023-环境事实更新-主分支收口与方案A开源下载.md)。

> 提示：点击下方带箭头的标题可展开或收起；长篇说明默认折叠，不删减任何操作步骤与已知限制。

<details>
<summary>阶段进度与部署快照（2026-11-11，历史记录）</summary>

**当时阶段（2026-11-11）**：M0 基础平台、M1 数据集管理、M1.5 第 01–19 张、M2 开源下载、M3 机器人与采集登记、M4 工具库与格式转换、M4.5 转换前数据清洗，以及 M5 的机器人连接检查与 R1 Lite 实时预览均已合入主分支。

- 当时约定：MCAP 转换须先做清洗预览，从报告勾选保留或剔除的文件与 episode，再执行转换、检查与入库；转换与下载均支持空间估算参数。
- M5 支持平台公钥、网络/登录/就绪检查、自托管 Lichtblick 以及手动开启/停止预览，并留有 R1 Lite 真机画面与按钮启停演练记录（见使用手册第 12 章、运维手册 8.4 与 11.10 的历史编号）。
- 当时尚待完成：开启预览时的数据流检查（第 12 张，待真机实测）、AutoLife 接入、M6 采集录制、本地备份与恢复，以及 M2 真实下载入库实测。
- 部署核对快照：2026-11-11 本机部署代码为 `0680704`（含 M4.5 与上述 M5 功能；核对提交号不等同于重做运行验收）。其他安装实例需自行升级，拉取或推送源码不会自动更新运行中的服务。

</details>

---

## 系统截图与终端示例

以下界面截图于 **2026-12-05** 基于版本 **`0.1.0 (f800888)`** 在 `1440 × 900`（2x HiDPI，`2880 × 1800`）浅色「暖色有机」主题下实机采集（其中「工具库」截图已于 **2026-12-10** 基于 **`0.1.0 (29602e4)`** 补采为最新 3×3 九宫格视图；均使用隔离只读演练实例挂载真实 `/mnt/datasets` 导航层与动态工具库，不影响线上状态与数据盘）。图片保持原始比例，点击可看大图；图中的数量、路径与状态仅代表采集时刻。

### 平台概览工作台（`/`）

顶栏提供 `VGX / DATA` 回首页入口与当前账号角色，主体为 9 宫格业务快捷工作台，底部为悬浮珊瑚红胶囊主菜单。

![平台概览工作台：后端健康状态与 9 宫格快捷入口，2026-12-05](docs/manual/images/workbench.png)

### 数据集浏览（`/datasets`）

支持「分栏树表 / 目录大表」双布局切换、按格式/按任务/按场景视图树与 5 维筛选；管理员顶栏可直接点「一键扫描存储根」打开两阶段批量动态同步抽屉。

![数据集浏览：分栏树表、多维筛选与管理员一键扫描存储根入口，2026-12-05](docs/manual/images/dataset-browser.png)

### 模型与权重（`/models`，Platform v2）

底部主菜单新增 `/models`，集成「架构与规则」（内置 `LingBot-VLA v2` 与 LeRobot `0.3.x`–`0.6.x+` 共 6 套预置模板）、「数据准入矩阵」与「权重仓库」三个页签。

![模型与权重：架构准入模板、规则版本与全局默认权重目录配置，2026-12-05](docs/manual/images/models-hub.png)

### 开源下载（`rdp-dl` 终端工作台，`/downloads`）

粘贴 Hugging Face / `hf-mirror.com` 链接并选择目标可写存储根与过滤参数，右侧实时生成可直接复制的 `rdp-dl download / inspect / verify` 终端命令，也支持通过平台纯 CLI 工具引擎一键后台执行。

![开源下载：rdp-dl 实时终端命令生成与平台一键后台执行工作台，2026-12-05](docs/manual/images/downloads-workbench.png)

<details open>
<summary>展开更多界面截图：数据集详情、工具库、存储根热管理、调度与 R1 Lite 真机预览</summary>

### 数据集详情与模型准入卡片

原地展示并支持就地编辑导航层人工信息、14 项数据集说明、采集信息、上下游血缘关系，内嵌「模型架构准入与关联权重」卡片与一键「使用工具处理」入口。

![数据集详情：导航层人工信息、14 项说明、采集信息与转换关系，2026-12-05](docs/manual/images/dataset-detail.png)

### 极简通用工具库（`/tools`，ADR 0012 / ADR 0013）

动态扫描 `<nav_root>/工具/` 下的 `<工具名>/rdp-tool.toml` 与 `_manifests/*.toml`，无需改代码或重启即可渲染 3×3 九宫格卡片目录（支持全文搜索、6 类胶囊筛选、`GPU`/`2×GPU`/`原位` 徽章与分页），点选卡片后进入详情页切换模式、填写参数并复制完整 CLI 命令。

![极简通用工具库：3×3 九宫格卡片目录、全文搜索、6 类筛选胶囊与多卡/原位徽章，2026-12-10](docs/manual/images/tools-library.png)

### 存储根动态热管理（`/storage-roots`，Platform v2）

存储根迁入 SQLite，按用途（`dataset` / `model_weights` / `mixed`）与成员权限（`none` / `read` / `read_write`）隔离；管理员支持 5 项可视化只读挂载探针、按盘配权与免重启热登记。

![存储根动态热管理：挂载状态、用途许可、5 项探针与按盘配权入口，2026-12-05](docs/manual/images/storage-roots.png)

### 并发与调度（`/scheduling`）

只读展示每类作业的并发上限、GPU 名额占用、跨进程导航层写锁以及每日定时维护作业（清除过期报错、清除过期日志）。

![并发与调度：并发上限、GPU 名额、导航层写锁与定时维护作业，2026-12-05](docs/manual/images/scheduling.png)

### R1 Lite 实时预览（2026-11-10 真机演练）

展示头部左目、左右手腕三路相机画面及关节观测/目标曲线布局。图中为内嵌 Lichtblick 查看器，而非带平台「开启预览 / 停止预览」按钮的外层页面；静态截图也不代表所有目标通道均有数据。来源：[M5 第 03 张演练记录](.scratch/m5-live-preview/issues/03-viz-relay.md)（原图 `1920 × 1200`）。

![R1 Lite 真机实时预览：三路相机与关节曲线，2026-11-10](.scratch/m5-live-preview/assets/03-relay/robot-live.png)

</details>

<details>
<summary>终端示例：当前版本、服务状态与运维命令（2026-12-05 本机 8601 实测）</summary>

以下为 **2026-12-05 本机活跃 8601 单实例**只读巡检的实际输出（未做任何安装、迁移、重启、重建索引或机器人连接）。如果是默认 `setup.sh` 安装的实例，请将路径、服务名与端口分别替换为 `~/.local/opt/rdp`、`rdp-web` / `rdp-worker` 与 `8600`。

```console
$ ~/.local/opt/rdp-8601/.venv/bin/rdp --version
0.1.0 (f800888)

$ systemctl --user is-active rdp-8601-web rdp-8601-worker
active
active

$ curl --noproxy '*' -fsS http://127.0.0.1:8601/api/health
{"status":"ok"}

$ RDP_CONFIG=~/.config/rdp-8601/config.toml ~/.local/opt/rdp-8601/.venv/bin/rdp status
平台版本：0.1.0 (f800888)
配置文件：/home/shawn/.config/rdp-8601/config.toml
数据库迁移：已最新（0023_platform_v2_foundation，路径：/home/shawn/.local/share/rdp-8601/rdp.sqlite3）
Web 监听：0.0.0.0:8601（可达，服务正在监听）
Worker 状态：在线（单实例锁已持有）
活跃作业数：1
日志目录：/home/shawn/.local/share/rdp-8601/logs（已存在）
最近报错：无
```

- `active` 表示对应 systemd 用户服务运行中；
- `{"status":"ok"}` 仅说明 Web 接口有响应；想一次看齐 worker 存活、数据库迁移头、活跃作业与最近报错，直接跑无参数 `rdp status`。

查看全部运维子命令及帮助（只读，不改动状态）：

```bash
~/.local/opt/rdp-8601/.venv/bin/rdp --help
~/.local/opt/rdp-8601/.venv/bin/rdp status --help
~/.local/opt/rdp-8601/.venv/bin/rdp drain --help
~/.local/opt/rdp-8601/.venv/bin/rdp restore-nav --help
```

当前 `rdp --help` 全部子命令：

```text
  {web,worker,migrate,create-admin,reset-password,status,drain,rebuild-index,restore-nav,install-lichtblick,install-viz-relay-wheel}
    web                 启动 Web 服务（支持 --api-only / --no-stderr）
    worker              启动后台作业 worker
    migrate             升级数据库到当前版本
    create-admin        创建首个管理员
    reset-password      重置账号密码并撤销旧会话
    status              只读检查摘要、作业、worker 锁或监听端口
    drain               通知 worker 完成当前运行中作业后停止领取新作业并退出
    rebuild-index       停止 worker 后清空并重建数据集索引
    restore-nav         停止 worker 后从轻量快照恢复导航层
    install-lichtblick  从本地 tar.gz 校验并安装 Lichtblick 网页
    install-viz-relay-wheel
                        从本地 whl 校验并存放机器人预览依赖
```

准备离线组件和首次授权的完整步骤见下方「使用示例」。迁移数据库、重建索引、快照恢复与重置密码属于高影响运维操作，动手前请先读 [运维手册](docs/manual/运维手册.md)。

</details>

---

## 更新（features、bugs）

<details>
<summary>展开更新记录：功能、修复与历史变更</summary>

### 2026-12

- **[2026-12-05] 主分支收口（`main` + `tool-ensemble`）与文档/截图全量同步**
  - 原 `rdp-tools-optimization` 正式更名为唯一平台主线 `main` 并推送至 `origin` 与 `personal` 双远端，清理旧 8600 专用线及已收尾特性分支；
  - 双远端统一仅保留 `main`（平台）与 `tool-ensemble`（非实验自研工具源码孤儿分支），本机生产部署收口至 `8601` 单实例（`~/.local/opt/rdp-8601`）；
  - 新增 [brief 0023](docs/brief/0023-环境事实更新-主分支收口与方案A开源下载.md)，同步更新全部手册、术语、规范及 8 张 `0.1.0 (f800888)` 1440×900 暖色有机实机截图。
- **[2026-12-05] 开源下载重构（方案 A：`rdp-dl` 终端优先工作台）**
  - 退役约 8,600 行旧版内置 `aria2c`/urllib 下载引擎与旧下载页；
  - 独立发布零依赖终端工具 `rdp-dl`（`/mnt/datasets/工具/rdp-dl`，支持 `hf-mirror.com`/官方站断点续传、流式 SHA-256/SHA-1 校验、多子目录与相机过滤及 `.download_receipt.json` 血缘回执）；
  - 扩展 `tool_runner` 支持 `requires_input = false`、`default_target_dir` 及 `allow_network = true` 时的 `HF_TOKEN` 安全环境变量注入，打通 `tool_ingest` 与存储根扫描器对 `.download_receipt.json` 的「开源下载」自动识别；
  - 重做 `/downloads` 为实时终端命令生成器 + 一键纯 CLI 平台执行工作台；修复 `monitoring/mirror.py` 缺失 `User-Agent` 导致的 Cloudflare 403/1010。
- **[2026-12-05] Platform v2 三项核心能力交付**
  - 新增 8 张永久业务表（迁移头 `0023_platform_v2_foundation`，基于共享 DDL 模块 `_platform_v2_ddl.py`）与 5 类后台作业；
  - `/storage-roots` 升级免重启热管理与 5 项只读探针，`/accounts` 与 `/storage-roots` 双向配权抽屉，Web + Worker 双端彻底隔离；
  - `/datasets` 顶栏与 `/consistency` 面板新增管理员「一键扫描存储根」宽审阅抽屉、跨进程 `fcntl.flock` 导航锁、批前轻量导航快照与 `rdp restore-nav`；
  - 底部主菜单新增 `/models` 三页签及 `/datasets` 详情嵌入卡片。ADR `0014`–`0016` 转正，详见 [brief 0021](docs/brief/0021-三项新功能需求与架构协调基线.md) 与 [brief 0022](docs/brief/0022-环境事实更新-Platform-v2三功能交付.md)。
- **[2026-12-02] 共享工具库整理、停用旧版 Pika 样例并接入 `egopro2lerobot`**
  - 整理 `/mnt/datasets/工具/`：顶层仅保留 4 个正式转换工具与 `_manifests/`，6 个人体重建实验目录迁入 `实验/人体重建/`；
  - 移除旧版 `pika2lerobot`（改用系统终端命令 `pika`）及 `docs/tools/examples/pika2lerobot.toml`，补齐 `docs/tools/examples/egopro2lerobot.toml` 与契约测试，同步更新 [brief 0020](docs/brief/0020-环境事实更新-工具库整理与Pika停用.md) 及各手册。

### 2026-11

- **[2026-11-27 – 2026-11-28] 极简外部工具库接入架构重构与纯 CLI 流式输出（ADR 0012 / ADR 0013）**
  - 废除硬编码指纹准入锁及专用二次清洗对齐/逐帧区间编辑逻辑，建立统一声明式清单接入规范（`工具/<工具名>/rdp-tool.toml` 与 `工具/_manifests/<工具名>.toml` 动态扫描）；
  - 新增按字节增量读取的实时流式日志查看器、可复制终端复现命令行、只记录不阻断的工具版本/Git HEAD/SHA-256 血缘追踪，以及同根 O(1) 改名入库与原地断点续跑；同期部署 `8601` 独立实例用于安全演练。
- **[2026-11-22] M4.7 松灵 Pika 原生托管转换接入**
  - 合并 `t/m4.7-01-pika-integration`，新增 `pika_native` 格式登记、`pika2lerobot` 预检/选集/转 LeRobot v3.0（20 维双臂位姿+夹爪、4 路 RGB H.264 + 2 路 uint16 mm 深度、逐集 `hdf5_sha256` 溯源与前缀移动入库）及 `src/rdp/tools/pika_managed/`。
- **[2026-11-22] AgiBot 自定义目标路径、G2 扁平输出、自动清理暂存与测试目录重构**
  - Alpha 与 G2 抽屉开启时自动扫描 `/api/storage-roots` 可写存储根并支持填写相对目标路径（G2 默认 `agibot_world_2026`，Alpha 默认 `agibot_world_alpha`，预览前与确认前均可改）；
  - G2 自动剥离末尾多余 `/data`，直接输出为 `<存储根>/<目标路径>/<任务名称>/<episode_id>/{data, meta, videos}`；单任务入库后清理 `暂存/转换/<job_id>`，全批入库或预览取消后清理 `暂存/工作流` / `暂存/G2`；
  - 将 170 个后端测试按功能模块重组到 `tests/<模块>/`（见 [tests/README.md](tests/README.md)）。
- **[2026-11-21 – 2026-11-22] M4.6 工单 01–04（Alpha 与 G2 完整受管工作流）**
  - 接通 Alpha（`agibot2lerobot` v0.4.0）与 G2（`agibot2lerobot-2026` v0.1.0）网页预览、可选任务勾选、确认前安全区间编辑与事件/关键帧重映射（含 G2 130→30 单点关键帧重建与 `depth=keep` 禁裁防线）、无拷贝分卷归档 bwrap 挂载、TB 级分层指纹优化与 NFSv3 `O_NOATIME`/`_rename_noreplace` 兼容修复；移除遗留 `tools/agibot2lerobot-g2/`。
- **[2026-11-20，本机]** Alpha v0.4.0 和 G2 2026 v0.1.0 的工具本体与部署登记已核对，见 [历史核对记录](docs/brief/0016-环境事实更新-AgiBot工具与部署.md)。
- **历史 M4.6 验收**：旧版 G2 处理同任务 v2.1 归档，流式合并后转 v3.0，保留附加标注并补算无效统计。当时后端 3,120 项、前端 441 项及两条真实工具沙箱入库演练通过，见 [当时的验收证据](.scratch/m4.6-agibot/assets/verification-results.md)（非新版 G2 验收）。
- **[2026-11-11]** 清洗报告新增六步「清洗流程」，阈值与统计取自报告；工具库新增「说明」抽屉读取工具目录 README；LeRobot 卡片与工具详情精简指纹/源码展示但保留后端校验。
- **[2026-11-11]** 实时预览改用带 H.264 等待修复的 Lichtblick `1.30.0-rdp1`；R1 Lite 就绪检查新增 `/HDAS` 节点发现；存储根页新增默认收起的「NAS 接入流程」只读说明。
- **[2026-11-11]** M5 第 12 张：开启预览时增加数据流检查（连接检查第 4 层）。转发程序新增只订阅不开端口的探测模式，数 5 秒各路源话题；相机和观测低于标称一半判警告、0 条判失败（转发程序保持运行），目标 0 条仅提示（当时尚未真机实测）。
- **[2026-11-11]** M5 第 06 张：使用手册新增「机器人连接与实时预览」，运维手册补充状态目录、两条离线安装命令、实时预览运维（含从机器人删干净的命令）与排查章节。
- **[2026-11-10]** README 补充 M4.5 清洗转换、M5 真机预览截图与终端巡检文本，并按主题折叠长篇说明。
- **[2026-11-10]** M5 第 01–04、08、09 张合并：上线 RobotProfile 事实配置、平台 SSH 公钥与三层连接检查、自托管 Lichtblick 1.30.0、机器人侧 `viz_relay` 及网页「开启预览 / 停止预览」按钮（默认看 R1 Lite 头部左目、左右手腕三路画面和关节曲线，不含控制或录制）。
- **[2026-11-10]** R1 Lite 完成真机画面、带宽/CPU 与平台启停实测：转发程序装在机器人普通用户目录 `~/rdp_viz/`，依赖直接解压校验过的 wheel（不建 venv、不调 pip、不用 sudo），停止后核对进程和端口释放。
- **[2026-11-10]** M4.5 转换前数据清洗合并并升级：详情页「转换」升级为「清洗预览」，只读检查 MCAP 对齐切段（与 `mcap2lerobot` verify 62 项一致）和画面/数值异常；报告支持按文件/episode 勾选剔除，有剔除时通过 LeRobot 0.6.2 `delete_episodes` 删段并沿用原编码器（R1 Lite 用 `hevc_nvenc`）。新增迁移 0022 与依赖 `mcap`、`zstandard`、`lz4`、`Pillow`。
- **[2026-11-10]** 修复：systemd 下运行 worker 缺失 `TERM` 导致工具不输出进度条、误报「连续 30 秒未解析出进度」；改为分配伪终端时固定注入 `TERM=xterm-256color`。
- **[2026-11-09]** M4 第 07 张合并并升级：转换在建暂存、跑工具前按本次所选数据块估算剩余空间；转换表单与下载高级参数支持填百分比（0–1000 整数）与偏置（0–1024 GiB），分别默认 `25% + 1 GiB`、`100% + 1 GiB`。
- **[2026-11-09]** 作业详情只对成功或带警告成功的转换显示「检查并入库」，无可写根时明确提示管理员；Vitest 默认超时调至 15 秒以缓解高负载误报。
- **[2026-11-08]** M3 第 01–06 张完成：机器人登记、采集词表、数据集采集信息与筛选、新建采集任务（「计划中」可不带链接，不替用户在数据盘建目录）、人工登记转换血缘。
- **[2026-11-08]** M4 第 01–06 张完成：工具登记、沙箱执行、逐帧进度、MCAP → LeRobot v3.0/v2.1、四层入库检查与血缘追溯；修复默认名追加作业号仍误判占用的问题。
- **[2026-11-08]** 移除已完成上线迁移使命的「回填数据集信息」入口、接口和作业类型，FPS 与数据来源改在详情页编辑维护；保留历史回填记录、旧迁移及原文件比对提示。
- **[2026-11-08]** 操作日志与登录日志支持只填日期或不带秒/时区的时间（缺时区按浏览器本地补全）；网络与资源页「立即检查」返回新结果后立即刷新结论和时间。
- **[2026-11-08]** 检查链新增增量入口 `make check-changed`（静态检查全跑，后端 testmon + 前端 Vitest related 只跑受影响测试）；交付前继续跑一次全量 `make check`。
- **[2026-11-08]** README 首次加入真实前端截图、终端输出示例及只读运维命令。
- **[2026-11-07]** 完整统计后自动同步第 4 项「数据大小」（字节数不变不改写；按 1000 进制显示，满 1 TB 才并列 GB/TB）；移除全部用户撤回入口，保留写入日志、变更记录与失败恢复。
- **[2026-11-06]** 型号、FPS、数据来源、场景、任务五维筛选统一读 `数据集信息.json` 并提示与原文件差异；`来源.json` 第 2 版只存血缘与采集关联；取消每 10 分钟自动排查，新增「排查」说明与「管理场景/任务」。
- **[2026-11-06]** 场景支持多选，修复长子任务保存失败；上线 Studio 外观、本地打包字体与等宽数据展示。
- **[2026-11-05]** 14 项信息移至详情页顶部，支持点击「编辑」就地修改并统一预览确认；机器人型号并入第 5 项、场景与任务并入第 6 项；子任务改为多行记事本。
- **[2026-11-04]** 场景和任务支持直接输入自定义值并复用；数据集操作提交后留在当前页，右下角用作业卡片展示进度。
- **[2026-11-03]** 统一「密码」措辞并在输入框旁提示规则；移除作业页示例提交入口，补充调度页 GPU、导航层写锁与定时作业说明。
- **[2026-11-02]** 优化全站分组、间距与信息层次；新增跟随系统自动切换的浅/深色模式。
- **[2026-11-01]** M2 开源下载合并：支持下载预览、下载作业、网络与资源监控及下载后入库。

### 2026-10

- **[2026-10-30]** M1 数据集管理完成；M1.5 补齐字段编辑、场景与任务分类、原文件查看、视频转码与 Parquet 预览。
- **[2026-10-29]** M0 基础平台完成（账号登录、审计日志、后台作业、GPU/并发调度、存储根检查、运维命令与 systemd 用户服务）；使用手册和运维手册初版定稿。
- **[2026-10-28]** 完善安装和升级流程，加入问答式一键部署，修复服务收尾、状态目录并发初始化与 systemd 路径处理问题。

</details>

---

## 环境安装

<details>
<summary>展开安装说明：环境要求、一键安装与默认目录</summary>

### 运行环境要求

| 项目 | 要求或当前约定 |
|---|---|
| 操作系统 | Linux（glibc 发行版，`x86_64` 或 `aarch64`） |
| Python | 3.12（由 `uv` 自动管理） |
| 前端工具链 | Node.js `22.23.2`、pnpm `11.22.0` |
| Python 环境工具 | uv `0.13.5` |
| 基础命令 | `bash`、`git`、`curl`、`tar`、`sha256sum`、`findmnt`、`ip`、`flock` 及常用 coreutils |
| 服务管理 | 默认使用 systemd 用户服务；前台试用可加 `--no-systemd` |
| GPU | 普通浏览不需要；需用 GPU 的作业由调度器按配置分配 |
| M5 工作站侧 | OpenSSH 客户端（`ssh`、`ssh-keygen`、首次授权用 `ssh-copy-id`）；另需安装 Lichtblick 网页包和机器人用 Foxglove SDK wheel；浏览器在工作站本机通过 `localhost` 打开 |
| M5 机器人侧 | 当前验证型号为 R1 Lite：`aarch64`、Python 3.10、ROS 2 Humble，平台公钥已授权且满足 Profile 就绪条件；工作站可连机器人 SSH 与预览端口 `8765` |

Node.js、uv 与 pnpm 的准确版本以 [`scripts/setup.sh`](scripts/setup.sh) 为准；Python 与前端依赖分别由 `uv.lock`、`src/web/pnpm-lock.yaml` 锁定。实时预览所需的两个离线包需按版本约定单独准备。

### 一键安装

克隆源码并运行问答式安装脚本：

```bash
git clone https://github.com/Wanggcong/VGX-DataCenter.git VGX-DataCenter
cd VGX-DataCenter
bash scripts/setup.sh
```

脚本会依次引导检查基础工具、生成配置、指定导航层和存储根、构建前后端、迁移数据库并创建首个管理员账号。若缺少指定版本的 Node.js、uv 或 pnpm，脚本会先说明下载来源再征求确认；系统基础命令与 systemd 需提前装好。

安装过程中需要填写**已准备好的导航层绝对路径**（目录结构、软链接和 JSON 约定见 [导航层手册](docs/manual/导航层手册.md)）。

### 默认目录位置

| 内容 | 默认路径（`setup.sh`） |
|---|---|
| 部署目录 | `~/.local/opt/rdp/` |
| 配置文件 | `~/.config/rdp/config.toml` |
| 数据库与运行状态 | `~/.local/share/rdp/` |
| Web 运行日志 | `~/.local/share/rdp/logs/web.log` |
| Worker 运行日志 | `~/.local/share/rdp/logs/worker.log` |

> **注意**：部署目录是源码仓库的独立 Git worktree，安装完成后**不要删除或移动源码仓库**。如果需要开机自启或在退出 SSH/桌面登录后保持运行，需开启用户 `linger`（安装脚本会自动检查并提示）。

更完整的安装、配置与排错指南见 [运维手册](docs/manual/运维手册.md)。

</details>

---

## 功能介绍

<details>
<summary>展开功能与路线：已实现能力、M0–M6 进度及已知限制</summary>

### 已实现：M0 基础平台

| 模块 | 核心能力 |
|---|---|
| 账号与登录 | 管理员、成员两级角色；账号管理、长效会话（365 天闲置保留）、会话撤销、密码重置（长度 4–128 字符）与 Hugging Face Token 管理 |
| 操作与登录日志 | 管理员按账号、时间、操作类型筛选审计记录，可配置日志保留期 |
| 后台作业 | 提交、排队、实时进度、日志查看、取消、重新提交与异常中断恢复 |
| 调度与资源 | 按作业类型控并发、GPU 名额分配、跨进程导航层写锁与每日定时维护作业 |
| 存储根状态 | 动态登记存储根，检查挂载来源、在线状态、5 项只读探针与访问超时 |
| 诊断与报错 | 五段式统一诊断、错误编号与完整报错查询 |
| 部署与运维 | 一键安装、停服升级、数据库迁移、版本展示与 Web/worker 服务管理 |

日常作业都从对应业务页面发起（重新检查、字段编辑、下载、工具运行、入库等），再统一到「作业」页查看进度、日志与结果。后端仍保留示例作业类型用于测试，但网页不放示例提交按钮。

### 页面设计与交互约定

- **外观与主题**：全站采用浅色「暖色有机」风格（暖白画布、细边框大圆角卡片、顶部毛玻璃 `VGX / DATA` 信息条、底部悬浮珊瑚红胶囊主菜单 `.app-menu`、深橙强调色与本地打包字体）。浅色/深色自动跟随访问设备的系统外观，不设手动切换开关，也不按时间切换。
- **工作台与账号体验**：首页（`/`）集中展示后端健康状态和 9 宫格快捷入口；新建账号或重置密码后不再硬拦普通页面，用户可随时从菜单「修改密码」更新密码。
- **不跳页的作业反馈**：数据集页面提交后台操作后停留在原页面，右下角弹出作业卡片实时显示状态与进度。关闭卡片或刷新页面只会藏起提示，**不会**取消后台作业，随时可在作业列表里接着看。
- **只读调度视图**：`/scheduling` 展示并发上限、GPU 占用、跨进程导航层写锁和每日定时作业，一眼看清作业为什么在排队。
- **省心的时间筛选**：操作日志和登录日志支持简写日期或时间（如 `2026-11-08`、`2026-11-08 09:30`）；缺省时分秒自动补零，不带时区按浏览器本地时间解析，带时区则保留原值。范围采用左闭右开（含开始时间、不含结束时间），查完整一天填当天到次日即可。

### 开发路线总览

| 阶段 | 范围 | 当前状态 |
|---|---|---|
| **M0** | 基础平台 | 基础工单完成；本地备份与恢复尚未开工 |
| **M1** | 数据集索引、浏览、筛选、一致性检查与导航层受控写入 | 已有工单全部完成 |
| **M1.5** | 就地编辑、统一筛选、多场景、手动排查、分类值管理、大小同步与原文件预览 | 19 张工单全部完成并合并；一次性回填入口已移除 |
| **M2 → 开源下载方案 A** | 零依赖终端 CLI `rdp-dl`、`/downloads` 终端命令生成与一键纯 CLI 后台执行、`.download_receipt.json` 自动溯源、网络与镜像监控 | 已重构交付（2026-12-05 退役旧版 `aria2c` 引擎，见 ADR 0013 与 [brief 0023](docs/brief/0023-环境事实更新-主分支收口与方案A开源下载.md)） |
| **界面优化** | 全站布局、样式规范、深色模式、Studio 重设计与暖色有机浅色换肤 | 9 张工单全部完成（含 9 宫格工作台与双布局浏览） |
| **M3** | 机器人登记、采集词表、采集信息、新建采集任务与人工转换血缘 | 6 张工单完成并合并；真实设备与数据集关联由负责人在页面维护 |
| **极简工具接口（ADR 0012 / 0013）** | 动态扫描 `rdp-tool.toml` / `_manifests/*.toml`、通用多模式表单、受控子进程实时流式输出、退出码 0 整包 O(1) 入库与原地续跑 | 已完成并收口为主线 `main`；移除旧 M4–M4.7 每工具硬编码平台代码与指纹准入锁，外部工具留在 `/mnt/datasets/工具/`，自研工具源码归档于 `tool-ensemble` 孤儿分支 |
| **Platform v2** | 动态存储根热管理与用户级 ACL 彻底隔离（F3）、管理员一键扫描与两阶段动态同步（F1）、多版本模型架构准入检测与 NAS 权重仓库（F2） | M0–M3 全部交付（ADR 0014–0016 已转正，迁移头 `0023_platform_v2_foundation`，见 [brief 0022](docs/brief/0022-环境事实更新-Platform-v2三功能交付.md)） |
| **M5** | 机器人连接与实时预览 | 第 01–04、06、08–12 张合并；R1 Lite 真机与启停演练完成、手册已补；第 12 张数据流尚待真机实测，AutoLife 接入待补 |
| **M6** | 采集录制 | 规划中 |

实际落地行为以各阶段工单、后续决定记录及最新版手册为准：M5 进度见 [M5 地图](.scratch/m5-live-preview/map.md) 与 [工单](.scratch/m5-live-preview/issues/)；M6 将参照 [原始里程碑规划](docs/brief/0003-初步建议与开图草案.md) 与 [平台规划总览](.scratch/platform-v1/map.md) 在开工前细化方案。

#### M0：基础平台

**目标**：平台可部署、可登录、可稳定运行和管理后台作业。**状态**：01–11、13、14 号工单完成；12 号「本地备份与恢复」未开工。

- 搭好前后端骨架、统一检查链、接口类型同步、函数契约与测试规范；
- 落地配置与状态目录、SQLite 数据库迁移、统一日志和五段式诊断报错；
- 实现账号、长效会话、角色权限、操作日志和登录日志；
- 建立独立 worker、作业状态机、进度日志、取消与中断恢复、并发限制、GPU 分配及定时维护；
- 补齐存储根检查、假导航层测试样本、安装升级脚本、systemd 服务及使用/运维手册；
- **待补项**：本地备份与恢复尚未开工，NAS 备份待环境事实确定；数据库迁移前自动备份不能替代完整备份方案。

参考：[M0 阶段计划](.scratch/m0-foundation/spec.md) · [M0 复盘](.scratch/m0-foundation/retro.md)。

#### M1：数据集板块

**目标**：在网页上安全浏览、核查和维护现有数据集。**状态**：全部工单完成。

- **扫描与索引**：worker 启动时全量扫描，导航层写入后局部刷新受影响数据集，其余时候按需点「排查」或「重新检查」（取消了每 10 分钟自动扫）；大小统计改为入库/有效变动后增量触发及按需手动提交，不再每晚 03:00 全量扫 NAS。
- **多维浏览与筛选**：支持按任务、按格式、按场景分组，提供「分栏树表」与「目录大表」两种布局；型号、FPS、数据来源、场景、任务五维筛选统一读 `数据集信息.json` 顶层字段，不解析 14 项说明正文。
- **受控写操作**：支持索引重建、建链、新增数据集、本地盘间改指向与数据来源标注；坚持「先只读、再受控写」的交付节奏。

参考：[M1 阶段计划](.scratch/m1-datasets/spec.md) · [M1 工单](.scratch/m1-datasets/issues/)。

#### M1.5：数据查看、编辑与分类

- **14 项就地编辑**：详情页顶部直接展示 14 项说明，点「编辑」后标题、可编辑字段和子任务记事本原地变成输入框；点「预览改动」核对差异，由管理员确认写入。只改 `数据集信息.json`，不再提供独立编辑器、数据块分节或用户一键撤回。
- **统一筛选与原文件比对**：数据来源在第 3 项选、型号在第 5 项填、场景和任务在第 6 项多选、正整数 FPS 在第 8 项填；结构化筛选值和说明文字分开存。原始 `meta/info.json` 的型号/FPS 仅用于一致性比对提醒，不参与筛选、也不改原文件。一次性回填工具已移除。
- **场景与任务管理**：支持多选或直接输入自定义值，多场景数据集会在各个场景分组下同时展示；「管理场景/任务」可预览并批量从使用它的数据集中移除某个值（内置词表项保留，自定义值无人用时自动从候选消失）。
- **新建即填信息**：「新增数据集」支持顺手填写 14 项说明（除自动计算的第 4 项外均选填，后续随时可在详情页补充）。
- **大小自动统计与同步**：
  - 第 4 项只读（未统计显示「未统计」）；完整统计后自动把大小、口径和日期同步到导航层（字节数不变不写，离线或统计不完整时保留旧值）；
  - 统计口径：LeRobot 只计 `data/` 下 Parquet、`videos/` 下 MP4 与 `meta/` 文件（忽略隐藏目录），其他格式按全目录统计；有数据块时不计块外文件，无数据块时按整个目标统计；
  - 展示口径：按 1000 进制显示，不到 1 TB 只写 GB，达到 1 TB 才同时写 GB/TB（详见 [使用手册](docs/manual/使用手册.md)）。
- **子任务记事本**：多行纯文本存到 `数据集信息.json` 的 `subtask_notes`（作业参数总上限 1 MiB，超限会明确报错）；旧 `子任务.json` 原样不动，网页不再展示它；记事本不参与搜索，也不影响任务筛选。
- **只读原文件预览**：支持 JSON、文本、视频和 Parquet 预览；浏览器播不了 AV1 视频时自动提供转码预览；原始数据盘文件始终只读。
- **手动排查与写入保护**：一致性面板提供「排查」按钮、上次排查时间和折叠说明（全程只读）。虽移除用户一键撤回，但写入失败/断电后的自动回滚、恢复与历史变更记录全部保留。

参考：[M1.5 决定记录](.scratch/m1.5-edit-view-classify/decisions.md) · [工单](.scratch/m1.5-edit-view-classify/issues/)。

#### M2 → 开源下载方案 A（`rdp-dl` 终端工作台与网络监控）

**目标**：用「终端优先、平台轻调度」实现稳定、可断点续传、自动留血缘的开源数据集与权重下载。**状态**：2026-12-05 已退役旧版 `aria2c`/urllib 内置引擎，全面切换至 `rdp-dl` 方案 A。

- **独立零依赖 CLI（`rdp-dl`）**：纯 Python 3 标准库实现，支持 `hf-mirror.com` 与官方站并发断点续传、流式 SHA-256 / Git SHA-1 校验、多子目录与 `--strip-subdir` 剥离、按相机/视频/Glob 过滤、NFSv3 写入重试与显式代理控制（`--proxy none|auto|<url>`）。
- **终端优先工作台（`/downloads`）**：粘贴 Hugging Face / `hf-mirror.com` 链接（自动拆解 `/tree/<rev>/<subdir>`），选好可写存储根和过滤参数，右侧实时生成可直接复制的三条命令：`rdp-dl download`（支持一键包上 `systemd-run --user` 防断连）、`rdp-dl inspect`（只读探测）和 `rdp-dl verify --hash`（离线复算）。
- **平台一键后台执行**：只要 `<nav_root>/工具/_manifests/rdp-dl.toml` 就绪，`/downloads` 即可走 ADR 0013 统一工具引擎拉起 `rdp-dl`，在作业详情页实时流式看日志；管理员在 `/accounts` 配置的 Hugging Face Token 仅通过子进程环境变量 `HF_TOKEN` 安全注入，绝不落入命令预览或日志。
- **`.download_receipt.json` 自动溯源**：下载校验通过后自动写出回执；无论走平台后台自动入库，还是终端直下后去 `/datasets` 点「一键扫描存储根」，平台都会自动把数据集来源设为「开源下载」并记下仓库、commit 和工具版本；下好的模型权重直接去 `/models` 权重仓库扫一下即可入账。
- **网络与资源监控（`/monitoring`）**：查看代理/VPN 状态、磁盘空间、GPU 占用与镜像连通性（已补齐 `User-Agent` 修复 Cloudflare 403/1010）；点「立即检查」由 worker 探测并回写结论与时间。

参考：[ADR 0013（2026-12-05 演进）](docs/adr/0013-极简工具接口与纯CLI流式接入.md) · [brief 0023](docs/brief/0023-环境事实更新-主分支收口与方案A开源下载.md) · [早期 hf-mirror 调研](docs/research/hf-mirror下载机制.md)。

#### M3：机器人与采集任务登记

**目标**：统一管理机器人档案与采集元信息，把采集任务纳入数据集体系。**状态**：第 01–06 张完成并合并。

- **机器人与词表**：「机器人」页维护名称、型号、序列号、多网卡 MAC、地址、SSH 用户与端口（编号永久不复用，平台不存机器人密码，型号沿用 `robot_model` 文本不另建表）；「采集词表」维护采集方式（关联数据来源）和用途，支持停用与恢复，被引用后禁止删除。
- **采集任务就是数据集**：在 `数据集信息.json` 顶层 `collection` 保存状态（`计划中` / `采集中` / `已完成`）、采集方式、用途和所用机器人，并在数据中心提供这四个筛选条件。登记对象存数据库，采集信息存导航层。
- **计划中不占盘**：「新建采集任务」复用 14 项信息，第 2 项写计划存放地址；处于「计划中」时允许先不填链接，后续有了真实数据再建链，平台不会替你在数据盘建目录。
- **人工补录血缘**：详情页可人工登记转换来源，预览确认后写入 `来源.json` 并在上下游双向展示；人工补录的关系允许删除，worker 自动写入的关系不可删除。
- **能力边界**：登记采集任务不触发录制；实际录制留在 M6。

参考：[M3 决定记录](.scratch/m3-robots-collection/decisions.md) · [工单](.scratch/m3-robots-collection/issues/) · [使用手册第 10 节](docs/manual/使用手册.md)。

#### M5：机器人连接与实时预览

**目标**：在网页上检查机器人连接，并实时查看相机画面及关节观测/目标曲线。**状态**：第 01–04、06、08–12 张合并，R1 Lite 真机与平台启停已演练（操作见使用手册第 11 章、运维手册 8.3 与 11.10）；AutoLife 接入（第 07 张）未开。

- **RobotProfile 事实档**：按型号维护 `profiles/` 下的 TOML，描述关节来源、顺序、单位、相机编码、ROS 接入方式与就绪条件。目前登记了 R1 Lite 与 AutoLife（有配置不代表已接入，AutoLife 尚待现场补测）。
- **三层连接检查**：在机器人页提交后台作业，依次检查「网络 → 平台公钥登录 → Profile 就绪条件」，前一层失败即停（无 Profile 时跳过就绪检查并给警告）。平台不存机器人密码，私钥只放状态目录，网页仅展示公钥，首次授权需负责人手动执行。
- **自托管实时查看**：工作站自托管打了补丁的 Lichtblick `1.30.0-rdp1`（按 Profile 自动生成布局：默认展示 R1 Lite 头部左目、左右手腕三路画面与关节曲线，不含头部右目）。因受 `window.isSecureContext` 限制，本阶段**仅支持工作站本机访问 `http://localhost:<端口>`**（默认 `8600`，本机当前 `8601`），暂不提供远程 HTTP 或 HTTPS 预览方案。
- **第 4 层数据流检查**（仅在「开启预览」启动程序后执行）：
  - 先预热 2 秒、再计数 5 秒各路源话题频率（不开 WebSocket、不解码不转发）；
  - 相机与观测话题：有数据且达标称频率 50% 通过，低于 50% 判警告，0 条判失败（标称未知时有数据即通过）；目标话题 0 条仅提示；
  - 探测异常降为警告；即便因某路 0 条导致作业失败，转发程序仍保持运行，不用时务必手动点「停止预览」。第 12 张尚待真机实测。
- **手动启停与只读转发**：
  - 「开启预览」通过 SSH 把 `viz_relay` 装到机器人普通用户目录 `~/rdp_viz/` 并启动；「停止预览」先断查看器再停进程。打开网页不会自动启动，**关闭标签页也不等于停止程序**，正式采集前必须手动点「停止预览」（升级旧包也需先停再开）。
  - `viz_relay` 纯只读订阅转发，不向 ROS 发布消息、不调服务、不改参数、不用 `sudo`、不改厂商配置和 DDS XML；有人订阅才读取；头部 H.264 只换封装不重编码，腕部 JPEG 原样转发，关节上限 50 Hz。
- **实测数据与已知限制**：
  - R1 Lite 真机样本下，默认三路相机加关节约 `111.6 Mbit/s`，转发进程约占单核 CPU 60%（仅代表该次实测，Wi-Fi 带宽不足仍可能卡顿）；
  - 预览占用机器人 `8765` 端口，应仅在可信网络开放；机器人 DHCP 换 IP 后需手动改登记，暂不支持按 MAC 自动找 IP；
  - 第 10 张已将 Lichtblick 每帧 H.264 解码等待放宽至 100 ms（浏览器需开启硬件加速）；第 11 张为就绪检查补充了「本机发现服务器可见 `/HDAS`」。

参考：[M5 地图](.scratch/m5-live-preview/map.md) · [第 03 张转发程序](.scratch/m5-live-preview/issues/03-viz-relay.md) · [第 09 张平台启停](.scratch/m5-live-preview/issues/09-preview-start-stop.md) · [ADR 0007 RobotProfile](docs/adr/0007-RobotProfile按型号共用且只写事实.md) · [M5 预览组件选型](docs/research/M5-预览组件选型.md)。

#### M6：采集录制

**目标**：为不同机器人和采集工具提供一致的网页/键盘录制体验与结果归档。**状态**：规划中，录制状态机与会话模型尚待细化。

- 通过适配器对接原厂录制工具和自研采集程序的不同命令、信号或管道协议；
- 统一启动、保存、丢弃、停止等操作，网页按钮与键盘快捷键触发同一套动作；
- 复用 RobotProfile，理清录制配置、时间语义以及与预览、转换的衔接；
- 梳理录制会话、采集任务、episode 和产出数据集之间的对应关系及中断处理；
- **待定项**：录制状态机、异常场景、验收原型，以及 UMI、ego 采集与仿真数据接入细则。

参考：[初始需求](docs/brief/0001-初始需求.md) · [平台规划总览](.scratch/platform-v1/map.md)。模型训练与数据标注不在当前平台范围内。

### 数据与运行核心约定

- **导航层是事实源**：目录、软链接和 JSON 表达数据集事实；数据库里的数据集索引随时可重建。
- **真实数据与导航层分离**：已有真实数据只读；平台写入只由 worker 执行，且只落到登记为「可写」的存储根、只新建产物。
- **Web 与 worker 分工**：Web 负责接请求和交作业，耗时操作全部交给独立 worker，通过 SQLite 作业表协调。
- **信息与血缘分开**：五维筛选字段和 `collection` 采集信息存在 `数据集信息.json` 顶层；`来源.json` 专注存身份与转换血缘。采集任务就是数据集本身，不再使用独立 `collection_task_id`；一次性回填已移除，历史记录与旧文件读取兼容照常保留。
- **数据库永久表也要备份**：机器人、采集词表、动态存储根、成员权限、扫描忽略、路径迁移、模型架构、模型权重与准入审核记录都存在数据库永久表里（不在导航层），重建数据集索引不会恢复它们。只备导航层不能替代数据库和状态目录备份。
- **写入全程可追溯**：人工修改走预览与确认；自动大小同步虽免人工确认，同样受写锁、写入日志与变更记录保护。已移除用户一键撤回，但故障自动回滚照常有效。

> **安全提醒**：当前使用明文 HTTP，默认监听 `0.0.0.0:8600`，请仅部署在可信局域网内；若只需本机使用，安装问答时选 `127.0.0.1` 即可。详见 [运维手册](docs/manual/运维手册.md)。

</details>

---

## 代码运行方式

<details>
<summary>展开运行说明：服务管理、前台运行与升级</summary>

### 管理已安装的服务

默认安装（`scripts/setup.sh`）会注册并启动 `rdp-web` 和 `rdp-worker` 两个 systemd 用户服务（默认监听 `8600` 端口）：

```bash
systemctl --user status rdp-web rdp-worker
curl http://127.0.0.1:8600/api/health
```

> **本机当前生产部署提示**：本工作站已将运行实例收口至单实例 **`8601`** 端口——部署目录 `~/.local/opt/rdp-8601`，配置 `~/.config/rdp-8601/config.toml`，服务名 `rdp-8601-web` / `rdp-8601-worker`（旧 `8600` 服务已停用）。在本机做日常运维时，请将下方命令中的路径、服务名和端口换为 `8601` 对应值，或加上 `RDP_CONFIG=~/.config/rdp-8601/config.toml`。

Web 正常时健康接口返回 `{"status":"ok"}`（仅代表 Web 活着；完整巡检请跑无参数 `rdp status`）。打开安装脚本打印的地址，用首个管理员账号即可登录。

```bash
# 停止服务
systemctl --user stop rdp-web rdp-worker

# 启动服务
systemctl --user start rdp-worker rdp-web
```

### 前台运行与本地开发联调

首次安装如果不想用 systemd，可以选前台监管模式（需保持终端不关，按 `Ctrl+C` 同时停掉两个进程）：

```bash
bash scripts/setup.sh --no-systemd
```

已经安装好、且确认 systemd 服务已停掉时，也可以在两个终端里手动分别启动：

```bash
# 终端一：Web（纯 API 联调可加 --api-only）
~/.local/opt/rdp/.venv/bin/rdp web

# 终端二：worker
~/.local/opt/rdp/.venv/bin/rdp worker
```

本地开发调试可以直接在仓库根目录运行 `make dev`，单终端同时拉起纯 API Web、worker 与 Vite HMR 热更新。若使用非默认配置文件，两个终端记得设成同一个 `RDP_CONFIG`。

### 停服升级

在源码仓库的 `main` 分支拉取最新代码后执行：

```bash
git pull --ff-only
bash scripts/upgrade.sh --drain

# 本机 8601 生产实例升级命令：
# bash scripts/upgrade.sh --deploy-dir ~/.local/opt/rdp-8601 --commit main --drain
```

- 默认部署本地 `main`，也可用 `--commit <提交或Tag>` 指定版本；
- 加上 `--drain` 会先让 worker 跑完手里正在执行的作业再停服升级；
- **拉代码不会自动更新线上服务**；若升级出错，脚本会保留现场和数据库迁移前备份，按输出提示和运维手册排查即可。

</details>

---

## 使用示例

<details>
<summary>展开操作指南：数据集、开源下载与工具运行、机器人预览</summary>

### 1. 浏览数据集并查看后台作业

1. 用管理员账号登录，在「账号管理」里新建成员账号。
2. 成员首次登录后按提示改密码，进入「数据集」，按任务或格式点开任意数据集。
3. 在详情页点「重新检查」——页面留在原地，右下角弹出作业卡片。
4. 直接在卡片上看状态和进度，或点「查看详情」读完整日志；检查成功后数据自动刷新。
5. 点卡片右上角关闭只会藏掉提示，不会取消作业，随时可以在「作业」页查记录。

### 2. 就地编辑数据集信息

1. 在数据集详情页点页头「编辑」，直接在原位置修改标题、14 项说明或子任务记事本。
2. 按对应项填好结构化筛选值：第 3 项数据来源、第 5 项机器人型号、第 6 项多选场景与任务、第 8 项正整数 FPS（第 4 项大小只读）。
3. 点「预览改动」核对差异，由管理员点「确认写入」，在当前页通过作业卡片跟进结果。
4. 写入完成后自动切回查看模式并刷新页面；写错了重新编辑一次即可。「取消」只丢弃未提交草稿，不影响已经确认的后台作业。

> 这些编辑只改导航层 JSON，数据盘上的原始 JSON、视频和轨迹文件全程只读。

### 3. 新建数据集并填信息

1. 在数据集页点「新增数据集」，填数据集名称、数据来源和第一条链接，按需勾选格式入口。
2. 展开「14 项数据集信息（可选）」补充说明——除自动计算的第 4 项外都选填，之后随时可以回来补。
3. 生成预览、核对差异后确认写入，通过作业卡片或作业详情看最终结果。

### 4. 登记机器人并规划一次采集

1. 先到「机器人」页登记设备，再到「采集词表」核对采集方式和用途（这两个操作都不会连机器人）。
2. 到数据中心点「新建采集任务」，填名称、第 2 项计划存放地址、采集方式、用途和机器人；还没开始采时保持「计划中」，不用填第一条链接。
3. 预览后由管理员确认写入。实际录制仍由现有采集工具完成，平台暂不代录。
4. 真实数据落盘后，回到这个数据集点「建链」并更新采集状态；如果要补记历史转换产物的来历，在产物详情页点「登记转换来源」预览确认即可。

### 5. 检查机器人连接并开启实时预览

**第一步：先准备工作站侧的两个离线组件。** 准备好与机器人运行时匹配的 Lichtblick `1.30.0`（`lichtblick-web.tar.gz`）以及 Foxglove SDK aarch64 wheel（如 `0.30.3`）。下面两条命令会校验包结构并将组件装进平台状态目录（按 ADR 0012 不再设硬编码 SHA-256 准入锁，安装时自动记录实际摘要到日志），全程不联网、不连机器人；请把文件路径替换成实际位置：

```bash
~/.local/opt/rdp/.venv/bin/rdp install-lichtblick /本地路径/lichtblick-web.tar.gz
~/.local/opt/rdp/.venv/bin/rdp install-viz-relay-wheel /本地路径/foxglove_sdk-0.30.3-cp310-abi3-manylinux_2_28_aarch64.whl
```

> **提示**：Lichtblick 安装器会对官方 `1.30.0` 包自动打上 H.264 解码等待补丁，输出到 `lichtblick/1.30.0-rdp1/`；早期未打补丁的实例需要重跑一次上述安装命令，光升级源码不够。浏览器须启用硬件加速；非默认实例请先设好一致的 `RDP_CONFIG`（本机 8601 为 `~/.config/rdp-8601/config.toml`）。

**第二步：按顺序操作页面。**

1. 在「机器人」页核对型号、IP、SSH 用户和端口。首次点「检查连接」时 worker 会生成平台 SSH 密钥；若尚未授权，打开「平台公钥」弹窗复制命令，由负责人在工作站终端手动执行（**严禁把密码或私钥写进仓库**）。
2. 再点一次「检查连接」，在作业详情看网络、登录、就绪三层结果；有就绪警告时先按诊断查明原因，不要把「SSH 能登」当成相机和关节都正常。
3. 在工作站本机用 `http://localhost:<端口>`（默认 `8600`，本机当前 `8601`）登录，进入该机器人的「实时预览」，手动点「开启预览」。平台会通过 SSH 把转发程序装到机器人 `~/rdp_viz/` 并启动，操作前先确认机器人处于可预览状态。
4. 启动完成后会自动做数据流探测，成功或带警告成功后页面连上查看器（如果转发程序已经在跑，点「连接」只重连查看器）。默认看三路相机加关节曲线；型号未知的单位以页面提示为准。
5. 看完或正式采集前，**务必点「停止预览」并等停止作业成功**。直接关浏览器标签页停不掉机器人上的进程；若停止失败，按作业诊断处理，别随手杀其他机器人进程。

> 本阶段不支持控制机器人或发起录制。「检查连接」只做前三层，数据流探测在「开启预览」中执行；数据流失败**不会**自动停转发程序，且频率通过也不等于解码和画面一定正常，请以查看器肉眼确认为准。详见 [使用手册第 11 章](docs/manual/使用手册.md) 与 [运维手册 8.3、11.10](docs/manual/运维手册.md)。

### 6. 开源下载（`rdp-dl`）与外部工具运行

1. **开源下载（`/downloads`）**：粘贴 Hugging Face / `hf-mirror.com` 仓库标识或 URL，选好有写权限的存储根、分类目录及可选的子目录/相机过滤参数：
   - **大仓库推荐直接在服务器终端运行**：复制右侧生成的 `rdp-dl download ...`（可一键套 `systemd-run --user` 防断连）、`rdp-dl inspect ...` 或 `rdp-dl verify ... --hash` 命令执行。下完后去 `/datasets` 点「一键扫描存储根」，平台会凭 `.download_receipt.json` 自动识别为「开源下载」；如果是模型权重，去 `/models` 权重仓库扫一下即可入账。
   - **本机零 VPN 直连下载 + 安全同步绿联 NAS 实用模板**（公开仓库隔离 `~/.local/share/rdp-8601/hf_token`，避免 `hf-mirror.com` 重定向去走代理的 `us.aws.cdn.hf.co`，让全部流量走 `cas-bridge.xethub.hf.co` 直连）：
     ```bash
     # 1) 公开单数据集直连下载（0 VPN 流量；如需限速加 --limit-rate 25）
     mkdir -p /tmp/rdp_no_token
     env -u HF_TOKEN -u HUGGING_FACE_HUB_TOKEN -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY \
       HOME=/tmp/rdp_no_token \
       rdp-dl download <org>/<repo_name> \
         --type dataset --endpoint https://hf-mirror.com --proxy none --workers 8 \
         -o /mnt/dataset1/<dataset_name>

     # 2) 多任务大仓按子目录与相机过滤（--strip-subdir 直接落成标准 LeRobot 根目录）
     env -u HF_TOKEN -u HUGGING_FACE_HUB_TOKEN -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY \
       HOME=/tmp/rdp_no_token \
       rdp-dl download <org>/<multi_task_repo> \
         --type dataset --endpoint https://hf-mirror.com --proxy none --workers 8 \
         --subdir <task_subdir> --strip-subdir \
         --exclude-camera observation.images.front --exclude '*depth*' --exclude '*mask*' \
         -o /mnt/dataset1/<collection>/<task_subdir>

     # 3) 全量哈希校验并安全同步到绿联 NAS（避开 rsync -a 触发 NFS chgrp 报错与 mode=0000）
     rdp-dl verify /mnt/dataset1/<dataset_name> --hash
     rsync -rt --no-p --no-g --no-o --chmod=ugo=rwX \
       /mnt/dataset1/<dataset_name>/ /mnt/nas_platform/<dataset_name>/
     chmod -R 0777 /mnt/nas_platform/<dataset_name>
     ```
     受限（Gated）仓库请去掉 `HOME=/tmp/rdp_no_token` 以读取平台 Token；如果末尾最后 1–3 个文件掉速，按 `Ctrl+C` 重跑同一命令即可断点续传换新连接快速收尾。更多参数见 `/mnt/datasets/工具/rdp-dl/README.md`。
   - **平台一键后台执行**：确认 `<nav_root>/工具/_manifests/rdp-dl.toml` 就绪后，直接点「在平台后台下载」或「平台在线预检（inspect）」并在作业详情页实时看流式日志；受限仓库的 Hugging Face Token 由管理员在 `/accounts` 配置，仅以子进程 `HF_TOKEN` 环境变量注入，绝不落日志。
2. **外部转换/清洗工具（`/tools`）**：工具清单放在 `<nav_root>/工具/<工具名>/rdp-tool.toml` 或 `<nav_root>/工具/_manifests/<工具名>.toml`（样例见 [docs/tools/examples/](docs/tools/examples/)）。在网页上选工具、切模式、调参数，核对底部 CLI 预览后提交，在 `/jobs/<id>` 约每 500 ms 实时刷看 stdout/stderr；退出码为 0 时按模式整包 O(1) 改名入库，或保留在暂存区供原地续跑、改名入库或清理。

### 7. 存储治理、模型准入与排查诊断

- **一致性与一键扫描**：在一致性面板点「排查」查全量数据集，或在详情页点「重新检查」查单个数据集（原文件型号/FPS 差异只提示不自动改）。管理员还可在 `/datasets` 顶栏或 `/consistency` 点「一键扫描存储根」，两阶段审阅并批量同步新发现目录、同根改名、路径迁移与安全移入 `已移除/`。
- **动态存储根与配权**：在「存储根」页查看自己有权访问的存储根用途、权限与在线状态。管理员可在宿主机 `mount` 完之后，直接在这里跑 5 项只读探针并免重启热登记、编辑或解绑存储根，按盘/按人配置成员权限及管理扫描忽略路径；展开「NAS 接入流程」可查看宿主机挂载准备说明。
- **模型准入与权重仓库**：在「模型与权重」（`/models`）切换「架构与规则」「数据准入矩阵」「权重仓库」三个页签，管理预置/自定义准入模板（含 `LingBot-VLA v2` 与各代 LeRobot）、执行多版本准入检测/人工审核/导出通过子集清单，以及按放法 1 扫描登记一级权重目录。
- **调度与排错**：在「调度」页看并发上限、GPU 占用与定时维护作业。遇到报错先看五段式诊断（对象、规则、实际与期望、后果、下一步）；提问题时记得带上错误编号和页面底部的平台版本号。

更多操作细节见 [使用手册](docs/manual/使用手册.md)。

</details>

---

## 参考代码、文献

<details>
<summary>展开参考资料：需求、架构决策、调研与术语</summary>

项目的设计依据、技术调研与核心约定集中在仓库内：

| 主题 | 入口 |
|---|---|
| 原始需求与约束 | [初始需求](docs/brief/0001-初始需求.md) |
| 技术栈与选型理由 | [ADR 0002：技术栈](docs/adr/0002-技术栈.md) |
| Web 与前端路线 | [ADR 0001：React 单页应用](docs/adr/0001-只做Web的React单页应用.md) |
| 作业执行与写入边界 | [ADR 0005：独立 worker](docs/adr/0005-作业由独立worker执行且是导航层唯一写者.md) |
| 数据集事实与索引 | [ADR 0006：导航层](docs/adr/0006-导航层是数据集的唯一事实来源.md) |
| 极简工具库与纯 CLI 接入 | [ADR 0012：移除硬编码指纹锁](docs/adr/0012-去掉工具与离线包的硬编码指纹准入锁.md) · [ADR 0013：极简工具接口](docs/adr/0013-极简工具接口与纯CLI流式接入.md) |
| Platform v2 需求与交付基线 | [需求与协调基线（0021）](docs/brief/0021-三项新功能需求与架构协调基线.md) · [三功能交付基线（0022）](docs/brief/0022-环境事实更新-Platform-v2三功能交付.md) · [主分支收口与方案 A 下载（0023）](docs/brief/0023-环境事实更新-主分支收口与方案A开源下载.md) |
| Platform v2 架构决策 | [ADR 0014：动态存储根与隔离](docs/adr/0014-动态存储根与用户级彻底隔离.md) · [ADR 0015：一键扫描动态同步](docs/adr/0015-存储根一键扫描与批量动态同步.md) · [ADR 0016：模型架构准入与权重库](docs/adr/0016-多版本模型架构准入检测与权重仓库.md) |
| 技术调研与来源出处 | [调研目录](docs/research/) |
| 统一术语表 | [术语表](GLOSSARY.md) |
| 系统架构与数据流图谱 | [架构与数据流手册](docs/manual/架构与数据流手册.md)（1 张全景 + 7 张模块三合一矢量图及载荷明细） |
| HTTP 接口文档 | [API 参考手册](docs/manual/API参考手册.md)（中文可读索引，140 OpenAPI + `/lichtblick`） · [OpenAPI 导出](src/web/src/api/openapi.json)（随代码生成，唯一机器契约） |
| 全仓文档分类 | [文档地图](docs/README.md) |

</details>

---

## 开发与版本管理

<details>
<summary>展开开发说明：协作约定、贡献者、检查链与项目结构</summary>

### 协作与分支约定

- **职责分工**：负责人（王广聪）把控需求、验收与交付确认；开发人员负责实现、测试与日常维护。
- **分支策略**：现阶段开发人员可直接维护 `main`，不必每次小改动都走审核；较大功能或复杂改动建议拉 `feat/*` / `fix/*` 分支，验证通过后合并回 `main` 并写清改了什么、怎么验的。
- **质量底线**：关键逻辑、接口参数和复杂算法写清中文注释；AI 生成的代码与冲突解决结果必须人工复核验证，始终保持 `main` 可运行；README 随功能更新。
- **红线提醒**：重大架构或接口变动先和负责人沟通；严禁随意强推或改写 `main` 历史；数据集、模型权重、大日志与含密钥的配置写入 `.gitignore`，绝不入库；重要里程碑打 Tag 记录环境、配置和版本。

### Contributors

| 贡献者 | 职责 |
|---|---|
| [王广聪（Wanggcong）](https://github.com/Wanggcong) | 需求、验收与交付确认 |
| [z1050297972-spec](https://github.com/z1050297972-spec) | 代码实现、测试与日常维护 |

### 开发环境与检查链

装好基础工具后，在源码根目录同步锁定依赖：

```bash
uv sync --frozen
(cd src/web && pnpm install --frozen-lockfile)
```

开发过程中使用增量检查（`WEB_CHANGED` 填相对 `src/web` 的改动文件，多个用空格隔开）：

```bash
# 只改后端时
make check-changed

# 改了前端时（按实际改动替换）
make check-changed WEB_CHANGED="src/time.ts src/audit/Pages.tsx"
```

增量检查会跑完所有静态检查和 OpenAPI 过期检查，但后端只跑 `pytest-testmon` 命中的测试、前端只跑 Vitest related 命中的测试（未传 `WEB_CHANGED` 时不跑前端测试）。`testmon` 的本地记录存在 `.testmondata*`（不提交），首次无记录时会先跑一遍全量后端测试。

交付前统一跑一次全量检查到全绿，不在每次小改后反复跑全量：

```bash
make check
```

`make check` 覆盖安装/升级脚本语法检查与 11 步前后端检查：`ruff` 格式与静态检查、`basedpyright`、`import-linter`、并行 `pytest`、OpenAPI 类型同步检查、TypeScript 严格检查、ESLint、Prettier、stylelint 及 Vitest 测试。本地联调可直接用 `make dev` 单终端启动纯 API Web、worker 和 Vite HMR。

启用 Git 预提交钩子：

```bash
git config core.hooksPath .githooks
```

预提交钩子按暂存文件自动分流：
- 纯规划文档提交：跳过检查；
- 仅改后端/测试 Python 文件和前端源码：跑 `make check-changed`；
- 合并提交、根目录 README、脚本、配置与依赖改动：跑全量 `make check`（可直接当作交付前全量验收，不必重复跑）。

测试遵循「只测关键可观察行为、不跨层重复、不锁死内部实现细节」的原则；修缺陷先写失败用例再修，新功能在评审阶段通过变异抽查验证测试有效性。详细工程规范见 [代码规范](docs/standards/CODING_STANDARDS.md)，AI 协作规则见 [AGENTS.md](AGENTS.md)、[CLAUDE.md](CLAUDE.md) 与 [协作流程](docs/agents/codex-workflow.md)。

### 项目结构

```text
src/rdp/                         Python 后端：接口、账号、日志、存储隔离、模型仓库、作业、基础设施与运维入口
src/web/                         React + TypeScript 前端（含 /models、/storage-roots、/downloads、/tools 等）
tests/                           按功能模块组织的 Python 测试与假导航层（见 tests/README.md）；前端测试随源码存放
scripts/                         安装、升级、一键部署与 systemd 服务模板
profiles/                        按机器人型号维护的 RobotProfile 事实配置
src/rdp/robot_side/viz_relay/    部署到机器人侧的只读预览转发程序
docs/                            需求（brief）、架构决策（adr）、工具样例清单（tools/examples）、调研、手册、规范与协作说明
.scratch/                        随版本管理的规划、阶段计划、工单与评审记录
GLOSSARY.md                      统一术语表
```

独立自研的数据转换、清洗、重打包与 L4 管线工具源码另存在同仓库的独立孤儿分支 `tool-ensemble`（与 `main` 互不合并，运行期通过 `<nav_root>/工具/` 动态清单解耦接入）。

想查阅各阶段详细实现范围，可从 [M1 数据集计划](.scratch/m1-datasets/spec.md)、[M1.5 决定记录](.scratch/m1.5-edit-view-classify/decisions.md)、[M2 下载计划](.scratch/m2-downloads/spec.md)、[M3 决定记录](.scratch/m3-robots-collection/decisions.md)、[M5 地图](.scratch/m5-live-preview/map.md) 和 [Platform v2 规格](.scratch/platform-v2/spec.md) 开始；细粒度进度以对应工单的 `Status:` 为准。

</details>
