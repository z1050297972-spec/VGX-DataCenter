# egopro2lerobot

面向 **光轮智能 EgoSuite（`EgoProStandard` / `EgoProStandard-body` / `EgoProDemo`）** 的独立命令行转换工具：将原始 `.mcap` 单遍无损转换为**官方 LeRobot v3.0 单 episode 目录格式**，不写多余溯源或指纹文件。

输出目录结构严格沿用源盘层级：

```
<publish_root>/<源任务目录名>/<mcap文件名>/
├── annotation.json
├── bad_frame_ratio.json
├── data/chunk-000/file-000.parquet
├── meta/
│   ├── info.json
│   ├── stats.json
│   ├── tasks.parquet
│   └── episodes/chunk-000/file-000.parquet
└── videos/
    ├── observation.images.head_left/chunk-000/file-000.mp4
    ├── observation.images.head_right/chunk-000/file-000.mp4
    ├── observation.images.left_wrist/chunk-000/file-000.mp4
    └── observation.images.right_wrist/chunk-000/file-000.mp4
```

## 子命令一览

| 子命令 | 作用 |
|---|---|
| `inspect` | 只读巡检单盘/双盘任务数、MCAP 数、体积、磁盘分布、已发布进度与可选 summary 抽检 |
| `convert` | 转换单条或多条 MCAP 到本地目录（适合小样本试跑） |
| `stream` | **主力批量上 NAS 流水线**：本地 NVMe 逐集转换 + 校验 → 原子上传 NAS → 立即删除本地暂存，支持断点续跑 |
| `verify` | 四层校验（结构 + 4 路 MP4 `ffprobe` + Parquet/源 MCAP 无损像素比对 + `LeRobotDataset` 抽帧加载） |
| `publish` | 将单个本地已转换目录原子发布到 NAS（拒绝覆盖） |

## 运行环境

启动器 `/mnt/datasets/工具/egopro2lerobot/bin/egopro2lerobot` 直接复用本机已有的 `lerobot_conv` 环境（`mcap`、`mcap-protobuf-support`、`pyarrow`、`pandas`、`numpy`、`av`、`lerobot`），不新增依赖、不写 `__pycache__`。

## 权限、NFSv3 与内存保护设计（借鉴 AgiBot 工具生产经验）

- **源盘严格只读**：使用 `O_NOFOLLOW` 与 `O_NOATIME`（仅在跨属主/NFS 映射触发 `EPERM` 时回退普通只读），避免 `rw,relatime` 源盘产生无意义 `atime` 写入；自动跳过 `.aria2` / `.incomplete` / `.part`。
- **绿联 NAS NFSv3 抗抖动**：遇瞬时 `EACCES / ESTALE / EAGAIN / EINTR` 自动执行 **7 级总计 14.25s 退避重试**；遇 `EACCES / ESTALE` 时先用 `POSIX_FADV_DONTNEED` 驱逐父目录页缓存再交替执行 `scandir + lstat`（同 `ls -l`），避免大目录（>340 项）在自适应 `rdirplus` 下退化为不刷新 `0o000` 权限位的普通 `READDIR`。
- **NFS 安全写入**：全程禁用 `shutil.copy2`、`chmod` 与 `RENAME_NOREPLACE`；采用 8 MiB 分块写 + `fsync` + 远端字节数核对（可选 `--verify-hash` 加做读回 SHA-256）+ `.<uuid>.incoming/` 原子改名；写入 `/mnt/nas*` 前先校验确实为挂载点，防掉挂载写爆系统盘。
- **区分基础设施故障与坏文件**：遇到权限/NFS/断网/满盘等 `InfraIOError` 立即中止并保留 WAL 断点，绝不静默跳过；单条损坏 MCAP 记录到 `journal.jsonl` 并继续后续样本。
- **防 OOM 与 Page Cache 治理**：
  - 批处理默认 `--work-root ~/.cache/egopro2lerobot`（真实 NVMe），默认拦截将 `--work-root` 指到本机 `16 GiB tmpfs`（`/tmp`）；
  - 启动器固定 `MALLOC_ARENA_MAX=2` 与单线程 BLAS/OMP；
  - 进程池使用 `spawn` + 每 20 集轮换销毁子进程，每集结束调用 PyArrow 内存池释放 + `gc.collect()` + `malloc_trim(0)`；
  - 每条 MCAP 读完关闭前调用 `POSIX_FADV_DONTNEED` 驱逐内核页缓存，避免 9.4 TB 顺序读取挤爆 30 GiB 主机内存；
  - 派发前实时检查 `/proc/meminfo` `MemAvailable >= 2048 MiB` 与磁盘余量，默认按双块源盘交错派发（`--workers 2`，双盘自动每盘 1 并发）。

## 常用命令

```bash
T=/mnt/datasets/工具/egopro2lerobot/bin/egopro2lerobot

# 1. 双盘只读巡检
$T inspect \
  --raw-root /mnt/dataset1/EgoProStandard/mcap \
  --raw-root /mnt/dataset2/EgoProStandard/mcap

# 2. 小样本试跑（例如先转 2 个任务到 NAS 测试目录）
$T stream \
  --raw-root /mnt/dataset1/EgoProStandard/mcap \
  --raw-root /mnt/dataset2/EgoProStandard/mcap \
  --task "Staple Documents" \
  --max-episodes 3 \
  --publish-root /mnt/nas_platform/EgoSuite-LightWheel

# 3. 双盘全量流式转入 NAS（断点续跑直接重跑同一命令即可）
$T stream \
  --raw-root /mnt/dataset1/EgoProStandard/mcap \
  --raw-root /mnt/dataset2/EgoProStandard/mcap \
  --publish-root /mnt/nas_platform/EgoSuite-LightWheel \
  --workers 2

# 4. 校验已转换产物（可选联动 lerobot 0.6.2 环境验证 torchcodec）
$T verify /mnt/nas_platform/EgoSuite-LightWheel \
  --sample 10 \
  --extra-lerobot-python /home/shawn/miniconda3/envs/lerobot/bin/python
```

## 测试

```bash
/home/shawn/miniconda3/envs/lerobot_conv/bin/python -m pytest -v /mnt/datasets/工具/egopro2lerobot/tests
```
