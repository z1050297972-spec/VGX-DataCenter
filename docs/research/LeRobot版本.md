# LeRobot 版本调研：数据集格式 v2.1 vs v3.0 与配套库版本

> **导读**：本报告对比 LeRobot 数据集 v2.1 与 v3.0 两种存储格式的结构差异，梳理官方库版本兼容矩阵与主流 VLA/策略训练框架的读取现状，给出平台应锁定的规范格式与库版本建议。
>
> - **2026-12-05 状态说明**：本文保留为 2026-10-21 的版本与格式调研归档。2026-12-05 Platform v2（[ADR 0016](../adr/0016-多版本模型架构准入检测与权重仓库.md)）已交付零 `lerobot` 依赖的多版本只读准入检测内核 `rdp.jobs._lerobot_inspect`，统一覆盖 LeRobot `0.3.x`（`v2.0`）、`0.4.x`（`v2.1`）、`0.5.x`（`v3.0`）及 `0.6.x+`；各转换/清洗工具独立运行于 `<nav_root>/工具/`（详见 [ADR 0013](../adr/0013-极简工具接口与纯CLI流式接入.md) 与 `tool-ensemble` 孤儿分支）。
> - **对应决策票**：`.scratch/platform-v1/issues/07-lerobot-version.md`
> - **调研日期**：2026-10-21
> - **一手来源**：`huggingface/lerobot` 官方仓库（源码、文档、发布说明）、PyPI 及各训练框架官方仓库。`lerobot` 源码引用固定在 tag `v0.6.1`，第三方仓库固定在调研当天的 commit。
> - **本机核对**：只读查看 `/mnt` 下 4 个样本的 `meta/`，查询 conda `lerobot` 环境，并在 scratchpad 里对**拷贝出来的**小样本做了转换实验（见附录 A）。全程未写 `/mnt`，未安装或升级任何包。

## 核心结论

1. **v3.0 不是 v2.1 的小步升级，而是彻底换了存储模型**：v2.1 是「一个 episode 一个文件」；v3.0 改成「多个 episode 拼进大块分片文件，再靠 `meta/episodes/*.parquet` 里的偏移量定位」，同时 `meta/` 也从 JSONL 全面切换成了 Parquet（详见 §1）。
2. **`lerobot` ≥ 0.4.0 只读写 v3.0，遇到 v2.1 直接报错**：加载 v2.1 元数据会直接抛 `BackwardCompatibilityError`（本机 0.6.2 已实测）。官方仅提供单向的 v2.1 → v3.0 转换脚本，库里没有反向降级工具（详见 §2）。
3. **最新稳定版是 `lerobot` `0.6.1`（2026-08-03）**：`main` 分支上的 `0.6.2` 尚未发布。本机 `lerobot` 环境装的是 `main` 的开发快照（`0.6.2`，editable 安装，另带 3 个本地改动文件），并非发布版（详见 §3）。
4. **下游训练生态分成两大阵营**：`lerobot` 自带训练（ACT、Diffusion、pi0/pi0.5、SmolVLA、GR00T N1.7、X-VLA 等）只吃 v3.0；而 openpi、Isaac-GR00T 官方仓库、Galaxea G0.5（GalaxeaVLA）、AgiBot-World GO-1 仍只吃 v2.1（详见 §4）。
5. **平台推荐组合**：以 **v3.0** 作为唯一规范格式，配套 **`lerobot` `0.6.1`**（`lerobot[dataset]`，Python 3.12）；当需要喂给只认 v2.1 的训练框架时，再按需导出一份 v2.1 派生副本（详见 §5）。

---

## 1. v2.1 与 v3.0 的核心差别

v2.1 到 v3.0 的改动集中在四个方面：目录布局、`meta/` 元数据文件、`info.json` 字段定义，以及视频与数据的分块存储方式。

### 1.1 目录结构

```text
v2.1（一个 episode 一个文件）                      v3.0（多个 episode 拼进一个分片文件）
dataset/                                           dataset/
├── data/chunk-000/episode_000000.parquet          ├── data/chunk-000/file-000.parquet
├── videos/chunk-000/<video_key>/episode_000000.mp4├── videos/<video_key>/chunk-000/file-000.mp4
└── meta/                                          └── meta/
    ├── info.json                                      ├── info.json
    ├── episodes.jsonl                                 ├── episodes/chunk-000/file-000.parquet
    ├── episodes_stats.jsonl                           ├── stats.json
    └── tasks.jsonl                                    └── tasks.parquet
```

> **特别注意**：视频目录里 `chunk` 与 `<video_key>` 的层级顺序**正好对调**——v2.1 是 `videos/chunk-*/<key>/…`，v3.0 变成了 `videos/<key>/chunk-*/…`。

出处：官方 porting 文档的 v2.1/v3.0 对比 [S2]、转换脚本头部的 OLD/NEW 对照 [S6 L104 起]、路径常量 `DEFAULT_DATA_PATH` / `DEFAULT_VIDEO_PATH` / `DEFAULT_TASKS_PATH` / `LEGACY_*_PATH` [S4 L90–L111]。本机 4 个样本与此完全吻合（见附录 B）。

### 1.2 `meta/` 元数据文件

| 元数据内容 | v2.1 | v3.0 |
|---|---|---|
| 模式与路径模板 | `info.json` | `info.json`（字段有变化，见 1.3） |
| 单条 episode 长度与任务 | `episodes.jsonl`：`{episode_index, tasks, length}` | `episodes/chunk-*/file-*.parquet`，一行一条 episode（定位列见下） |
| 单条 episode 统计量 | `episodes_stats.jsonl` | 合并进上述 episodes parquet，列名形如 `stats/<feature>/<min\|max\|mean\|std\|count>` |
| 全局统计量 | 无独立文件，加载时由 `episodes_stats` 实时聚合（v2.1 起移除了 `stats.json` [S9-711]） | `stats.json`（重新恢复） |
| 任务表 | `tasks.jsonl`：`{task_index, task}` | `tasks.parquet`：以 `task` 字符串作索引，列为 `task_index` |

以本机 `libero_10` 为例（用 `lerobot` `0.6.2` 实测读出），v3.0 episodes parquet 中的定位列包括：

`episode_index`, `tasks`, `length`, `data/chunk_index`, `data/file_index`, `dataset_from_index`, `dataset_to_index`, `videos/<key>/chunk_index`, `videos/<key>/file_index`, `videos/<key>/from_timestamp`, `videos/<key>/to_timestamp`, …, `meta/episodes/chunk_index`, `meta/episodes/file_index`（出处：转换脚本的 `convert_data` / `convert_videos_of_camera` / `generate_episode_metadata_dict` [S6] 及附录 A 本机实测）。

**官方文档勘误（以代码为准）**：`lerobot-dataset-v3` 文档 [S1 L82] 和 v3 博客 [S3] 都把 v3.0 的任务表误写成了 `meta/tasks.jsonl`。实际上源码常量为 `DEFAULT_TASKS_PATH = "meta/tasks.parquet"` [S4 L102]，本机 3 个 v3.0 样本也全都是 `tasks.parquet`。

### 1.3 `info.json` 字段变化

| 字段 | v2.1 | v3.0 |
|---|---|---|
| `codebase_version` | `"v2.1"` | `"v3.0"` |
| `total_chunks`、`total_videos` | 有 | **删除** |
| `data_files_size_in_mb`、`video_files_size_in_mb` | 无 | **新增**：单个分片的大小上限 |
| `chunks_size` | 每个 chunk 目录放多少个 **episode** | 每个 chunk 目录放多少个 **文件**（默认 1000） |
| `data_path` | `data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet` | `data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet` |
| `video_path` | `videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4` | `videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4` |
| 非视频 feature | — | 转换时补上 `fps` |
| `fps` | 可能是 `float` | 转换时强制转为 `int` |

出处：转换脚本 `convert_info` [S6 L442]、`DatasetInfo` 定义 [S4 L115 起]。需要留意的是，`DatasetInfo.from_dict` **会静默丢弃未知的顶层字段**，仅打印一条 warning [S4 L181]，这对 §2.3 的存量数据转换有直接影响。

### 1.4 视频与分块方式

- **v2.1 存放方式**：每个 `(episode, camera)` 对应一个独立 MP4，按 episode 编号分进 `chunk-XXX` 目录。
- **v3.0 存放方式**：每路相机单独串成一列 MP4 分片，多条 episode 首尾拼接在同一个文件里；达到 `video_files_size_in_mb` 上限时再开新分片 `file-XXX`。Parquet 数据分片逻辑相同，上限由 `data_files_size_in_mb` 控制（默认 100 MB）。同一条 episode 在 data 分片和各路相机视频分片里的 `file_index` **可以互不相同**，必须查 episodes 元数据才能定位。
- **视频时间偏移规则**：Parquet 里的 `timestamp` 是 episode 内部的相对时间；解码视频帧时，必须叠加上该 episode 在视频分片里的起始时间 `videos/<key>/from_timestamp`，即 `shifted_query_ts = from_timestamp + ts` [S8 L279]。平台数据浏览器（票 16）自研视频解码时务必遵守此规则。
- **拼接不做重编码**：转换和聚合时用 `ffmpeg` concat demuxer 执行 stream copy，因此要求所有输入视频的分辨率、fps、codec、pix_fmt 完全一致，否则直接报错 [S7 L648]。
- **默认视频分片上限曾调整**：`0.4.0`–`0.4.1` 默认为 500 MB，自 `0.4.2` 起改为 200 MB（PR #2514）[S9-2514]。本机样本中 `aloha_mobile_cabinet` 为 500，`libero_10` 与 `R1_lite` 为 200，与各自生成时的库版本吻合。该参数随数据集写在 `info.json` 中，读取时以其为准，不影响跨版本兼容。
- **v3.0 也允许「一 episode 一文件」**：CB_Autolife 的「事务模式」每条 episode 都写新文件，其 README 明确说明 `VIDEO_FILES_SIZE_IN_MB`「不能用它合并 episode」[S16-README]。这依然是合法的 v3.0 数据集，平台代码不能假设一个分片里必定含多条 episode。

### 1.5 对平台的直接影响

- **episode 不再等于文件**：在 v3.0 中删除或抽取某条 episode 必须重写分片，不能直接删文件了事。官方为此提供了 `lerobot-edit-dataset`，支持 `delete_episodes` / `split` / `merge` / `remove_feature` / `modify_tasks` / `recompute_stats` / `reencode_videos` / `info` 等操作 [S10-edit L280 起]。
- **轻量统计只需读元数据**：统计「共有多少条 episode、每条多少帧」只需读取 `meta/episodes/*.parquet`，完全不必扫描 `data/` 目录。

---

## 2. 官方工具读写兼容与格式转换

### 2.1 新库（≥ 0.4.0）的读写行为

- **只写 v3.0**：`LeRobotDataset.create` 写死 `CODEBASE_VERSION = "v3.0"`，不提供写 v2.1 的开关 [S5 L60, L840]。
- **硬拒 v2.1**：`LeRobotDatasetMetadata._load_metadata` 启动时先调用 `check_version_compatibility`。一旦数据集主版本号低于库的主版本号，立即抛出 `BackwardCompatibilityError` 并提示先跑转换脚本 [S5 L214, S4 L32/L68/L304]——即便指定了本地 `root` 也不例外。
- **本机实测**：使用 `lerobot` `0.6.2` 加载智元 v2.1 样本拷贝，触发 `BackwardCompatibilityError`；加载 `libero_10` v3.0 的 `meta/` 拷贝，正常读出 379 个 episode、101,469 帧（详见附录 A）。

### 2.2 旧库（v2.1 时代）读 v3.0

旧版代码硬编码去读 `meta/tasks.jsonl` 和 `meta/episodes.jsonl`。面对 v3.0 目录时会先触发 `FileNotFoundError`，随后误判本地缺失、转头访问 Hugging Face Hub 查询版本并尝试在 `root/meta` 下建目录下载 `meta/`（核对自 openpi 锁定的 commit `0cf86487` 源码 [S12-pin]）。

**结论：完全读不了**，而且不会报「格式不支持」，只会莫名卡死在查 Hub 或建目录上。openpi 的社区 PR #972（尚未合并）正是为了把这种隐蔽报错改成明确提示："datasets produced by recent lerobot releases cannot be read by the pinned lerobot at all" [S12-972]。

### 2.3 官方 v2.1 → v3.0 转换脚本

- **脚本路径迁移**：`0.4.0`–`0.5.0` 位于 `lerobot/datasets/v30/convert_dataset_v21_to_v30.py`；从 `0.5.1` 起迁至 `lerobot/scripts/convert_dataset_v21_to_v30.py`（已用本机 git 各 tag 文件树核对）。v3 博客 [S3] 仍挂着旧路径，但 `0.6.x` 报错提示已更新为 `python -m lerobot.scripts.convert_dataset_v21_to_v30` [S4 L32]。
- **本地转换用法**：传入 `--repo-id=<任意名> --root=<本地数据集目录> --push-to-hub=false` 即可在离线本地转换 [S6 头部 docstring]。
- **实测行为与五个坑**（源码 [S6 L464 起] + 附录 A 本机实验）：
  1. **原地替换，要求父目录可写**：脚本会先输出到 `<root>_v30`，再把原目录改名为 `<root>_old`，最后把新目录改回 `<root>` [S6 L495 起]。因此 `/mnt` 上的只读数据绝不能原地跑，必须先拷贝到可写路径或改造输出目录。本机实验确实生成了 `agibot_sub_old/`。
  2. **丢弃非标准元数据**：智元 `info.json` 里的 10 个自定义顶层字段（`aid_info`、`camera_parameters`、`data_version`、`episode_ids`、`h5_path`、`high_level_instruction`、`instruction_segments`、`intervention_info`、`key_frame`、`take_over`）转换后**全部丢失**，仅打印 warning，根因是 `DatasetInfo.from_dict` 过滤掉了未知字段 [S4 L181]。同时，`meta/` 下的非标准文件（如智元的 `annotations.json`）也不会被拷进新目录，只留在 `<root>_old` 里（新目录仅由 `convert_info`/`tasks`/`data`/`videos`/`episodes_metadata` 写入 [S6]）。
  3. **视频零重编码拼接**：智元的 HEVC 视频通过 stream copy 顺利拼接，转换后 `lerobot` `0.6.2` 能正常解码首帧和末帧。v2.0 遗留键名 `video_info` 原样保留，新库可正常识别。
  4. **统计量直接聚合，不重算**：全局 `stats.json` 直接聚合原有的 `episodes_stats`。智元样本里图像统计原本就是占位值（`count: [0]`，全 0），转换后这 3 路图像在 `stats.json` 中变成了 **NaN**。这是源数据本身的问题而非脚本 bug，如需修复可用 `lerobot-edit-dataset` 的 `recompute_stats` 重算。
  5. **脚本头部 docstring 已经过时**：注释里仍写着「生成 `episodes_stats.jsonl`、删除 `stats.json`」，那是 v2.0 → v2.1 时代留下的旧文案，实际行为一律以代码为准。

### 2.4 反向转换（v3.0 → v2.1）

- **`lerobot` 官方不提供**：`v0.6.1` 文件树里没有任何 v30→v21 或 downgrade 脚本。
- **NVIDIA Isaac-GR00T 提供反向脚本**：其官方仓库内置 `scripts/lerobot_conversion/convert_v3_to_v2.py` [S13-conv]，写出 `codebase_version = "v2.1"`（L158），用 `ffmpeg -ss … -t … -c copy` 按 episode 切分视频（L336 起），并重建 `episodes.jsonl` 与 `episodes_stats.jsonl`。该脚本自带独立依赖环境（Python < 3.12，锁定 `lerobot` commit `c75455a6`）。
- **从原始 MCAP 直接重导**：若手里有原始 MCAP，也可直接调用 `mcap2lerobot --format v2.1` 重新导出（见 brief 0002 F8）。

---

## 3. 库版本与格式版本对应关系

### 3.1 版本演进表

| `lerobot` 版本 | 发布日期 | `CODEBASE_VERSION` | v2.1 → v3.0 转换脚本位置 |
|---|---|---|---|
| （格式 v2.0 引入，PR #461） | 2024-11-29 合入 | `v2.0` | v1 → v2 |
| （格式 v2.1 引入，PR #711） | 2025-02-25 合入 | `v2.1` | v2.0 → v2.1 |
| `0.3.2` / `0.3.3` | 2025-08-01 / 08-06 | **`v2.1`** | `datasets/v2/…`、`datasets/v21/…` |
| （格式 v3.0 引入，PR #1412） | 2025-09-15 合入 | `v3.0` | — |
| `0.4.0` | 2025-10-23 | **`v3.0`** | `datasets/v30/convert_dataset_v21_to_v30.py` |
| `0.4.1` – `0.5.0` | 2025-11-10 – 2026-03-09 | `v3.0` | 同上 |
| `0.5.1` | 2026-04-07 | `v3.0` | 迁至 `scripts/convert_dataset_v21_to_v30.py` |
| `0.6.0` | 2026-07-06 | `v3.0` | 同上 |
| **`0.6.1`（最新稳定版）** | **2026-08-03** | `v3.0` | 同上 |
| `0.6.2`（`main`，未发布） | — | `v3.0` | 同上 |

出处：各 tag 的 `CODEBASE_VERSION` 与文件树均通过本机 `lerobot` 克隆的 git 历史逐一核对（`git grep` / `git ls-tree`，命令见附录 C）；发布日期取自 PyPI JSON [S11-pypi] 和 GitHub Releases [S11-gh]，两者一致；格式引入 PR 见 [S9]。`v0.4.0` 发布说明列出了 "Dataset v3 (#1412)" [S11-040]，v3 博客也写明 "`LeRobotDataset:v3.0` will be released with `lerobot-v0.4.0`" [S3]。

**最新稳定版确认**：截至 2026-10-21 查询，PyPI 与 GitHub Releases 的最新稳定版均为 **`0.6.1`**（2026-08-03 上传）；`main` 的 `pyproject.toml` 虽已升至 `0.6.2`，但 `CODEBASE_VERSION` 仍维持 `v3.0` [S11]。

### 3.2 「v3.0」并非完全冻结：读端版本不能低于写端

虽然 `codebase_version` 从 `0.4.0` 起一直叫 `v3.0`，但期间持续加入了不少**可选新特性**：

| 新增特性 | 首次引入版本 | 出处 |
|---|---|---|
| 深度视频（`DepthEncoderConfig` / `RGBEncoderConfig`，且 `--dataset.vcodec` 更名为 `--dataset.rgb_encoder.vcodec`） | `0.6.0` | PR #3644 [S9-3644]、0.6.0 breaking changes [S11-060] |
| 语言列 `language_persistent` / `language_events`（feature dtype 为 `"language"`） | `0.6.0` | PR #3467 [S9-3467]、`language.py` [S10-lang] |
| `info.json` 中的 `tools` 字段 | `0.6.0` | `DatasetInfo.tools` [S4 L147] |

`0.4.x` 的 `get_hf_features_from_features` 会把未知 dtype 原样传给 `datasets.Value(dtype=…)`，而 `datasets.Value("language")` 会直接抛 `ValueError`（本机实测）。由此推断，**`0.6` 写出的含语言列的 v3.0 数据，`0.4.x` 读不了**（基于源码推论，未实际安装 `0.4.x` 运行）；不含这些可选特性的 v3.0 数据在 `0.4`–`0.6` 间理论上可互读。

此外，CB_Autolife 已用上 `0.6.0` 才新增的 `RGBEncoderConfig` / `DepthEncoderConfig` [S16-rec]，这与 brief 0002 F8 中「依赖 `lerobot` ≥ 0.6」的说法完全一致。**因此，平台不能只锁定「格式 v3.0」，还必须锁定配套库版本，并校验 feature 的 dtype 白名单。**

### 3.3 `0.6.x` 安装注意事项

- **数据集依赖不再随基础包装入**：从 `0.6.0` 起，`pip install lerobot` 不带数据集依赖，必须安装 `lerobot[dataset]`。该 extra 包含 `datasets>=4.8,<5`、`pandas`、`pyarrow>=21,<30`、`av`，以及按平台选择的 `torchcodec` [S11-060, S10-pyproject L97]。
- **运行环境门槛**：`0.5.0` 起要求 `requires-python >= 3.12`（PR #3023）；`0.6.0` 起要求最低 PyTorch `2.7` [S11-060]。

### 3.4 本机 `lerobot` 环境现状

- **安装形态**：`pip show lerobot` 显示 `0.6.2`，属于 **editable 安装**，源码位于 `/home/shawn/桌面/lerobot`。
- **源码状态**：克隆自 `gitee.com/mirrors/lerobot`，HEAD 为 `6adf5151`（2026-08-13，即 `v0.6.1-24-g6adf5151`），**不是正式发布版**。工作区另有 3 个本地修改文件——`motors/feetech/feetech.py`、`scripts/lerobot_record.py`、`utils/keyboard_input.py`，均与数据集读写无关。
- **相对 `v0.6.1` 的差异**：`datasets/` 目录下多了 7 个提交（语言 recipe、分位数统计聚合修复、视频时间戳容差 `<` 改为 `<=`、深度标记统一等），未改动格式版本。
- **当前配套依赖**：Python `3.12.13`、torch `2.10.0+cu126`、datasets `4.8.5`、pyarrow `25.0.1`、av `15.1.0`、torchcodec `0.10.0`、pandas `2.3.3`。

---

## 4. 主流训练框架读取版本现状

| 训练框架 / 代码库 | 支持的格式 | 一手证据 |
|---|---|---|
| **`lerobot` 自带训练**（`lerobot-train`，≥ 0.4.0）：ACT、Diffusion、pi0、pi0.5、pi0-FAST、SmolVLA、GR00T N1.7、X-VLA、VQ-BeT、TDMPC 等 | **只读 v3.0** | 共用同一套 `LeRobotDataset`（§2.1）；见 `v0.6.1` `policies/` 目录 [S10-pol]；pi0/pi0.5 于 `0.4.0` 加入 [S11-040] |
| **openpi**（Physical Intelligence 官方，pi0 / pi0.5 原版） | **只读 v2.1** | `pyproject.toml` 将 `lerobot` 锁在 commit `0cf86487`（2025-05-28，`CODEBASE_VERSION = "v2.1"`）[S12-pin]；升级 v3.0 的 issue #756、#818 至今 open，PR #972 也未合并 [S12] |
| **Isaac-GR00T**（NVIDIA 官方仓库） | **只读「GR00T LeRobot」= v2（v2.1）+ `meta/modality.json`** | 官方文档明确写道："GR00T currently uses the LeRobot v2 data format … We plan to support both v2 and v3 formats natively in a future release. For now, please convert v3 datasets to v2" [S13-doc L5–L15]，并附带 `convert_v3_to_v2.py` [S13-conv] |
| **GalaxeaVLA / G0.5**（Galaxea 官方 VLA，R1 Lite 厂商） | **只读 v2.1** | 仓库内嵌的 `lerobot` 为 `CODEBASE_VERSION = "v2.1"`，路径常量为 `episodes.jsonl` / `tasks.jsonl` [S14-vla]；配套的 GalaxeaDP、GalaxeaLeRobotToolkit 所依赖的 `GalaxeaLeRobot` fork 基于 commit `a5e0aae`（2025-07-08，v2.1）[S14-fork]。Galaxea 另建有 `GalaxeaLerobot3.0` fork，但未查到任何训练仓库依赖它 |
| **AgiBot-World GO-1**（智元） | **只读 v2.1** | README 写明："built on LeRobot (dataset `v2.1`, commit `2b71789`)" [S15] |

**格局小结**：截至 2026-10，Hugging Face 官方技术栈已全面转向 v3.0，但多个主流第三方 VLA 训练仓库（openpi、GR00T 官方、Galaxea G0.5、智元 GO-1）仍停留在 v2.1 且均未给出切换时间表。值得注意的是，与本平台直接相关的两家机器人厂商（Galaxea、智元），自家训练代码目前也都只读 v2.1。

---

## 5. 推荐版本组合与权衡

### 推荐方案

> **规范格式：LeRobot v3.0；配套库：`lerobot` `0.6.1`（PyPI 发布版，安装 `lerobot[dataset]`，Python 3.12）。**
> v2.1 仅作为**按需生成的派生导出格式**，提供给只认 v2.1 的训练框架使用，不作为平台的存储与校验基准。

### 四条核心依据

1. **存量数据与现有产线已是 v3.0**：本机 4 个样本中有 3 个是 v3.0（附录 B）；`mcap2lerobot` 的 `--format` 默认值就是 `v3.0`（`/mnt/datasets/工具/mcap2lerobot/src/convert.rs:59`）；CB_Autolife 录制器明确标称 "official LeRobotDataset v3"，其 `convert_dataset.py` 遇到非 v3.0 直接报错 "Only LeRobot v3.0 datasets are supported" [S16]。
2. **上游只维护 v3.0**：`lerobot` 自 `0.4.0` 起彻底放弃 v2.1 读写（§2.1），且仅提供单向升级脚本（§2.3）。若平台以 v2.1 为基准，等于把生态锁死在 2025-08 的 `0.3.x`，还会直接与 CB_Autolife（要求 ≥ 0.6）冲突。
3. **选 `0.6.1` 而非 `0.4.x` / `0.5.x`**：CB_Autolife 使用了 `0.6.0` 新增的深度编码配置（§3.2），读端版本不能低于写端，而 `0.6.1` 是当前最新稳定版。
4. **选 `0.6.1` 而非本机 `0.6.2` 开发快照**：正式发布版可复现、可锁定；本机克隆源自镜像且带本地改动（§3.4）。两者在格式上无差异，本机环境可继续用于核对，但平台依赖声明应写死 `lerobot[dataset]==0.6.1`。

### 代价与缓解措施

| 付出的代价 | 缓解办法 |
|---|---|
| openpi、GR00T 官方、Galaxea G0.5、智元 GO-1 只读 v2.1（§4） | 平台提供「导出 v2.1」派生能力：可调用 Isaac-GR00T 的 `convert_v3_to_v2.py`（独立环境），或用 `mcap2lerobot --format v2.1` 从原始 MCAP 重导。导出副本标记为派生物，不进入规范存储 |
| 智元等 v2.1 存量数据需转换；官方脚本原地替换、丢弃非标准元数据且照搬统计量（§2.3） | 先拷至可写目录再转并输出到新目录；转换前将 `info.json` 非标准字段与 `meta/` 非标准文件另存为旁注（sidecar）；转换后检测 `stats.json` 是否含 NaN，必要时执行 `recompute_stats`。具体契约留给票 11 |
| 「v3.0」在 `0.4` → `0.6` 持续加入可选特性（深度视频、语言列、`tools`），旧读端会报错（§3.2） | 平台锁定 `lerobot` 版本；入库校验检查 feature dtype 是否落在白名单内；把升级 `lerobot` 视为一次显式架构决策 |
| v3.0 中 episode 不再对应单文件，删改需重写分片（§1.5） | 复用 `lerobot-edit-dataset`（`delete_episodes` / `split` / `merge`）或平台等价实现；在数据集板块里明确界定「删掉坏 episode」的语义 |
| `0.6.x` 要求 Python ≥ 3.12、PyTorch ≥ 2.7，基础安装不含数据集依赖（§3.3） | 依赖显式声明 `lerobot[dataset]==0.6.1`；按 `AGENTS.md` 硬性规则 5，引入该依赖前须经负责人批准 |
| 官方文档有错误（将 v3.0 任务表误写成 `tasks.jsonl`）（§1.2） | 平台格式契约一律以 `v0.6.1` 源码常量与真实样本为准，不轻信文档 |

### 留给负责人拍板的事项

- 平台运行时究竟是直接依赖 `lerobot` 库，还是只把它当作测试阶段的「判定基准」（v3.0 的 `meta/` 本质上是普通 JSON/Parquet，单靠 `pyarrow` 即可读取）？此项归技术栈票（03）决策，本票不定。
- 是否将「导出 v2.1」做成平台内置功能；若要做，优先采用 GR00T 脚本还是 `mcap2lerobot`。

---

## 6. 未查实与待后续核对的事项

1. **CB_Autolife 真实产出**：本次仅核对了源码（`LeRobotDataset.create` 与 v3.0 校验），尚未拿到实际样本输出，也未知机器人上 `LEROBOT_PY`（`/home/ubuntu/miniconda3/envs/lerobot/bin/python`）装的具体版本。按源码推断必然产出 v3.0 且可能含深度视频。
2. **`0.4.x` 读 `0.6` 写出的 v3.0**：「含语言列必败」是由源码及本机 `datasets.Value("language")` 报错推出来的，受限于不安装包的约束未实际跑 `0.4.x`；深度视频在 `0.4.x` 下的表现同样未实测。
3. **GR00T `convert_v3_to_v2.py` 的帧边界精度**：该脚本用 `-ss` 加 `-c copy` 切分，理论上只能落在关键帧上。由于 `lerobot` 写 v3.0 时是每条 episode 独立编码后再拼接，episode 起点理应就是关键帧、切分应当准确，但尚未实测验证。
4. **openpi / GR00T 官方支持 v3.0 的进度**：目前仅有 open issue 与 "future release" 表态，没有明确时间表。
5. **其余训练框架覆盖度**：RDT、starVLA、Dexbotic、X-VLA 官方仓库等未逐一核查，本次仅覆盖上述 5 家。
6. **非标准 `meta/` 文件转换后去向**：智元 `annotations.json` 在转换时不会被拷入新目录的结论来自源码阅读，实验用的拷贝子集未包含该文件。

---

## 附录 A：本机转换实验记录（仅在 scratchpad 拷贝上执行）

- **实验环境**：conda `lerobot`，`lerobot` `0.6.2`（editable，`main@6adf5151`），设 `HF_HUB_OFFLINE=1`，`HF_HOME` 指向 scratchpad。
- **实验样本**：从 `/mnt/datasets/解压样本/agibot_world_2026_simulation_scoop_popcorn_lite` 拷出前 3 个 episode，仅保留 3 路 RGB 相机（`top_head`、`hand_left`、`hand_right`），去掉深度相机以控制体积（约 86 MB），并同步调整拷贝内 `info.json` 的 `total_*` 与 `features`。
- **实验结果**：
  - `LeRobotDatasetMetadata(root=<v2.1 拷贝>)`：直接抛出 `BackwardCompatibilityError`，提示运行 `python -m lerobot.scripts.convert_dataset_v21_to_v30 --repo-id=…`。
  - `LeRobotDatasetMetadata(root=<libero_10 meta 拷贝>)`：加载正常，确认为 v3.0，379 个 episode、101,469 帧，列名见 §1.2。
  - `convert_dataset(root=<v2.1 拷贝>, push_to_hub=False)`：生成 `data/chunk-000/file-000.parquet`、`meta/{info.json,stats.json,tasks.parquet,episodes/chunk-000/file-000.parquet}`，以及每路相机一个 `videos/<key>/chunk-000/file-000.mp4`；原目录被重命名为 `agibot_sub_old`。`info.json` 仅剩 13 个标准字段，10 个智元自定义字段全部被丢弃（带 warning）。
  - `LeRobotDataset(root=<转换后>)`：读出 1,883 帧、3 个 episode、fps 30。第 0 帧与第 1,882 帧的 3 路 HEVC 图像均解码正常；`ffprobe` 显示 `top_head` 分片为 `hevc, 30/1, 1883 帧`。
  - 转换生成的 `stats.json` 中，3 路图像统计量全为 NaN，原因是源数据图像 `episodes_stats` 本身即为占位值 `count: [0]`。

---

## 附录 B：本机 4 个样本只读核对

| 样本路径 | `codebase_version` | `meta/` 文件 | `video_files_size_in_mb` | 视频路径模板 |
|---|---|---|---|---|
| `/mnt/dataset1/libero_v3/libero_10` | `v3.0` | `info.json`, `stats.json`, `tasks.parquet`, `episodes/` | 200 | `videos/{video_key}/chunk-…/file-….mp4` |
| `/mnt/dataset2/R1_lite_table_withdrawing_lerobot` | `v3.0` | 同上 | 200 | 同上 |
| `/mnt/dataset1/aloha/aloha_mobile_cabinet` | `v3.0` | 同上 | 500 | 同上 |
| `/mnt/datasets/解压样本/agibot_world_2026_simulation_scoop_popcorn_lite` | `v2.1` | `info.json`, `episodes.jsonl`, `episodes_stats.jsonl`, `tasks.jsonl`, `annotations.json`（无 `stats.json`） | — | `videos/chunk-{episode_chunk}/{video_key}/episode_….mp4` |

智元样本的额外特征：视频 feature 使用旧键名 `video_info`（而非 `info`），编码为 `hevc`；共 6 路相机（含 3 路深度）；`info.json` 体积约 0.96 MB，主要由自定义字段撑大。

---

## 附录 C：复现命令

```bash
# 本机样本（只读）
python3 -I -c "import json;d=json.load(open('/mnt/dataset1/libero_v3/libero_10/meta/info.json'));print({k:v for k,v in d.items() if k!='features'})"
# 本机 lerobot 版本
conda run -n lerobot pip show lerobot
git -C /home/shawn/桌面/lerobot describe --tags --always
# 各 tag 的格式版本
cd /home/shawn/桌面/lerobot && for t in $(git tag --sort=creatordate); do echo "$t $(git grep -h '^CODEBASE_VERSION = ' $t -- src/lerobot lerobot | head -1)"; done
# 最新发布
curl -s https://pypi.org/pypi/lerobot/json | python3 -c "import json,sys;print(json.load(sys.stdin)['info']['version'])"
```

---

## 参考出处

`lerobot` 源码链接均固定在 tag `v0.6.1`：`https://github.com/huggingface/lerobot/blob/v0.6.1/<path>`。

- **[S1]** LeRobotDataset v3.0 文档：https://huggingface.co/docs/lerobot/lerobot-dataset-v3 ；源文件 https://github.com/huggingface/lerobot/blob/v0.6.1/docs/source/lerobot-dataset-v3.mdx#L82 （v3 目录说明，`tasks.jsonl` 的错误在此）、#L285（迁移一节）
- **[S2]** Porting Large Datasets to v3.0：https://huggingface.co/docs/lerobot/porting_datasets_v3 ；https://github.com/huggingface/lerobot/blob/v0.6.1/docs/source/porting_datasets_v3.mdx#L5
- **[S3]** HF 博客《LeRobotDataset:v3.0》（2025-09-16）：https://huggingface.co/blog/lerobot-datasets-v3
- **[S4]** `src/lerobot/datasets/utils.py`：https://github.com/huggingface/lerobot/blob/v0.6.1/src/lerobot/datasets/utils.py — `V30_MESSAGE` #L32、`BackwardCompatibilityError` #L68、路径与大小常量 #L88-L111、`DatasetInfo` #L115、`tools` #L147、`from_dict` #L181、`check_version_compatibility` #L304
- **[S5]** `src/lerobot/datasets/dataset_metadata.py`：https://github.com/huggingface/lerobot/blob/v0.6.1/src/lerobot/datasets/dataset_metadata.py — `CODEBASE_VERSION` #L60、`_load_metadata` #L214、`create` 写入 v3.0 #L840
- **[S6]** `src/lerobot/scripts/convert_dataset_v21_to_v30.py`：https://github.com/huggingface/lerobot/blob/v0.6.1/src/lerobot/scripts/convert_dataset_v21_to_v30.py — OLD/NEW 对照 #L104、`convert_info` #L442、`convert_dataset` #L464、原地替换 #L495
- **[S7]** `src/lerobot/datasets/video_utils.py` `concatenate_video_files`：https://github.com/huggingface/lerobot/blob/v0.6.1/src/lerobot/datasets/video_utils.py#L648
- **[S8]** `src/lerobot/datasets/dataset_reader.py`：https://github.com/huggingface/lerobot/blob/v0.6.1/src/lerobot/datasets/dataset_reader.py#L279
- **[S9]** 格式相关 PR：v2.0 https://github.com/huggingface/lerobot/pull/461 ；v2.1 https://github.com/huggingface/lerobot/pull/711 ；v3.0 https://github.com/huggingface/lerobot/pull/1412 ；视频分片默认值改为 200 MB https://github.com/huggingface/lerobot/pull/2514 ；深度视频 https://github.com/huggingface/lerobot/pull/3644 ；语言列 https://github.com/huggingface/lerobot/pull/3467
- **[S10]** `v0.6.1` 其他文件：`pyproject.toml` https://github.com/huggingface/lerobot/blob/v0.6.1/pyproject.toml#L97 ；`lerobot_edit_dataset.py` https://github.com/huggingface/lerobot/blob/v0.6.1/src/lerobot/scripts/lerobot_edit_dataset.py#L280 ；`language.py` https://github.com/huggingface/lerobot/blob/v0.6.1/src/lerobot/datasets/language.py#L24 ；`policies/` https://github.com/huggingface/lerobot/tree/v0.6.1/src/lerobot/policies
- **[S11]** 发布信息：PyPI https://pypi.org/project/lerobot/ （JSON：https://pypi.org/pypi/lerobot/json ）；GitHub Releases https://github.com/huggingface/lerobot/releases ；v0.4.0 https://github.com/huggingface/lerobot/releases/tag/v0.4.0 、https://huggingface.co/blog/lerobot-release-v040 ；v0.6.0 https://github.com/huggingface/lerobot/releases/tag/v0.6.0 、https://huggingface.co/blog/lerobot-release-v060 ；v0.6.1 https://github.com/huggingface/lerobot/releases/tag/v0.6.1
- **[S12]** openpi：锁定版本 https://github.com/Physical-Intelligence/openpi/blob/215abfb217dbac7d5f1273282331b9b1866c0479/pyproject.toml#L70 ；锁定的 lerobot commit https://github.com/huggingface/lerobot/tree/0cf864870cf29f4738d3ade893e6fd13fbd7cdb5 ；issue https://github.com/Physical-Intelligence/openpi/issues/756 、https://github.com/Physical-Intelligence/openpi/issues/818 、https://github.com/Physical-Intelligence/openpi/issues/706 ；PR https://github.com/Physical-Intelligence/openpi/pull/972
- **[S13]** Isaac-GR00T：数据准备文档 https://github.com/NVIDIA/Isaac-GR00T/blob/dac54b313160c201c450f97df0fd74ebd379c892/getting_started/data_preparation.md#L5-L15 ；转换脚本 https://github.com/NVIDIA/Isaac-GR00T/blob/dac54b313160c201c450f97df0fd74ebd379c892/scripts/lerobot_conversion/convert_v3_to_v2.py#L158 （写 v2.1）、#L336（ffmpeg `-c copy`）
- **[S14]** Galaxea：GalaxeaVLA 内嵌的 lerobot https://github.com/OpenGalaxea/GalaxeaVLA/blob/89f2322b4ad016e192437adc1a2c253b05bab246/src/g05/data/lerobot/lerobot_dataset.py#L84 、https://github.com/OpenGalaxea/GalaxeaVLA/blob/89f2322b4ad016e192437adc1a2c253b05bab246/src/g05/data/lerobot/datasets/utils.py#L54-L70 ；GalaxeaLeRobot fork https://github.com/OpenGalaxea/GalaxeaLeRobot/blob/7b0902adc7abecae90516f87a6e25d741a09c36c/README.md
- **[S15]** AgiBot-World README：https://github.com/OpenDriveLab/AgiBot-World/blob/98f136ea6b345db1a08451a2f543d67c1789a809/README.md#L121
- **[S16]** CB_Autolife_Data_Collector：`record_lerobot_official.py` https://github.com/lee1354774070-ai/CB_Autolife_Data_Collector/blob/0bbaa841e19eaebf9ea9a6f22865aadd68e0def7/record_lerobot_official.py#L2 （"official LeRobotDataset v3"）、#L57-L61（`RGBEncoderConfig` / `DepthEncoderConfig`）；`convert_dataset.py` https://github.com/lee1354774070-ai/CB_Autolife_Data_Collector/blob/0bbaa841e19eaebf9ea9a6f22865aadd68e0def7/convert_dataset.py#L220-L221 ；README（事务模式与分片说明）https://github.com/lee1354774070-ai/CB_Autolife_Data_Collector/blob/0bbaa841e19eaebf9ea9a6f22865aadd68e0def7/README.md#L192-L193
- **[S17]** `mcap2lerobot` 默认格式：`/mnt/datasets/工具/mcap2lerobot/src/convert.rs:59`（`default_value = "v3.0"`），本机只读
- **[S18]** 本机样本：上表 4 个路径下的 `meta/info.json`，只读
