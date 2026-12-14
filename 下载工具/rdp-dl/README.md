# `rdp-dl` — 机器人开源数据集 / 模型独立终端下载工具

零第三方依赖（纯 Python 3 标准库），既可直接在终端运行，也可通过 `/mnt/datasets/工具/_manifests/rdp-dl.toml` 接入 RDP（8601）纯 CLI 工具运行器。

## 核心特性

- **直连 `hf-mirror.com` 零代理干扰**：默认 `--proxy none`，忽略环境变量里的 `all_proxy=socks://...`；显式设置 `User-Agent: rdp-dl/0.2.0`，绕过 Cloudflare 1010 拦截。
- **公开仓匿名优先 + `--no-token` + 海外 CDN 护栏**：`resolve_revision()` 探测到 `gated=False & private=False` 时自动匿名下载（确保 `hf-mirror.com` 重定向至 `cas-bridge.xethub.hf.co` 走 `DIRECT` 零 VPN），仅在受限/私有仓或匿名遇到 `401/403` 时携带令牌；新增 `--no-token` 且显式空 `--token-file`（如 `/dev/null`）绝不回退；镜像模式下阻断公开匿名下载误跳 `us.aws.cdn.hf.co`。
- **受限仓 `403` 快速失败与 `inspect` 授权预检**：下载遇到 `401/403/404` 立即快速失败并停止整批；`rdp-dl inspect` 对 `gated != False` 仓库自动执行单文件 `HEAD` 预检并提示签署协议。
- **安全多跳重定向**：支持 `301/302/307/308`（兼容 `/api/resolve-cache/...` 与 Xet CDN），同域自动保留 `Authorization`，跨出镜像主机立即剥离令牌。
- **不限单根 LeRobot**：支持根目录无 `meta/info.json` 的多子目录仓库（如 `MINT-SJTU/RW-RL-Dataset`、`configinc/HABIT`、`RealmanRobot/RealSource-World`）与非 LeRobot 归档/模型仓。
- **精准筛选**：支持 `--subdir`、`--strip-subdir`、`--include`、`--exclude`、`--exclude-video`、`--exclude-camera`（兼容 v3.0 / v2.1 / 子目录布局）。
- **流式校验、智能低速重连与尾轮自动补拉**：`.part` 原子落盘 + HTTP `Range` 续传 + 流式 SHA-256（LFS）/ Git blob SHA-1 校验 + NFSv3 瞬时抖动重试 + 全局 429 退避 + 文件进度感知低速重连（小文件高速推进不误断）+ 主队列耗尽后瞬时失败自动 1 轮补拉。
- **轻量化平台血缘回执（`< 4 KiB`）**：全部完成后自动拆分为 `< 4 KiB` 顶层摘要 `.download_receipt.json`（保持 `schema_version: 1` 兼容 RDP 8601，附 `"manifest_file": ".download_files.jsonl"`）与 `.download_files.jsonl` 逐文件哈希清单，`rdp-dl verify` 双向兼容内联与拆分格式。

## 常用命令

```bash
# 1. 只读探测仓库规模、版本与相机列表
rdp-dl inspect lerobot/svla_so101_pickplace

# 2. 直接下载整个数据集（支持粘贴完整 HF / hf-mirror URL）
rdp-dl download https://huggingface.co/datasets/lerobot/svla_so101_pickplace -o /mnt/nas_platform/下载/svla_so101_pickplace

# 3. 精准单下多子目录仓库中的单个任务，并剥离顶层目录直接变为标准 LeRobot 根目录
rdp-dl download MINT-SJTU/RW-RL-Dataset \
  --subdir r1lite_tissue_box_replace --strip-subdir \
  --exclude-camera observation.images.camera_top_right \
  -o /mnt/nas_platform/下载/r1lite_tissue_box_replace

# 4. 下载模型权重（限速 20 MiB/s、12 并发）
rdp-dl download Qwen/Qwen2.5-0.5B --type model -j 12 --limit-rate 20 -o /mnt/nas_platform/models/Qwen2.5-0.5B

# 5. 离线核验已下载目录完整性（--hash 复算全部 SHA-256 / SHA-1）
rdp-dl verify /mnt/nas_platform/下载/svla_so101_pickplace --hash

# 6. 生成 systemd 后台运行命令（断开 SSH 不中断）
rdp-dl cmd lerobot/libero_plus -o /mnt/nas_platform/libero_plus --systemd
```

## 实测避坑与本机最佳实践（零 VPN / 绿联 NAS / LingBot 衔接）

### 1. 公开仓库零 VPN 下载（已内置匿名优先 + `--no-token`）
`rdp-dl >= 0.2.0` 对公开仓库（`gated=False, private=False`）**默认匿名下载**（不再携带 `~/.local/share/rdp-8601/hf_token`，避免 `hf-mirror.com` 重定向至 `us.aws.cdn.hf.co` 误耗 VPN），且提供显式 `--no-token` 开关与海外 AWS CDN 阻断护栏：

```bash
rdp-dl download <org>/<repo_name> \
  --type dataset \
  --endpoint https://hf-mirror.com \
  --proxy none \
  --no-token \
  --workers 8 \
  -o /mnt/dataset1/<dataset_name>

# 完成后全量哈希校验（兼容 v1 内联与 v2 拆分 .download_files.jsonl 回执）
rdp-dl verify /mnt/dataset1/<dataset_name> --hash
```

- **大仓按子目录与视角筛选**（直接剥离前缀生成标准 LeRobot 根目录）：
  ```bash
  rdp-dl download Dexora/Dexora_Real-World_Dataset \
    --type dataset --endpoint https://hf-mirror.com --proxy none --no-token --workers 8 \
    --subdir airbot_pick_and_place --strip-subdir \
    --exclude-camera observation.images.front --exclude '*depth*' --exclude '*mask*' \
    -o /mnt/dataset1/dexora_real_world/airbot_pick_and_place
  ```
- **受限（Gated）仓库**：先运行 `rdp-dl inspect <org>/<repo>` 做单文件 `HEAD` 授权预检；在 Hugging Face 页面同意协议后去掉 `--no-token` 即可自动读取平台 token（注意检查 Clash 路由，避免大流量误走 VPN）。
- **尾部 CDN 掉速与瞬时失败**：`0.2.0` 已内置文件进度感知低速重连（`Range` 自动换连接）与尾轮瞬时失败自动补拉；如需手动中断，按 `Ctrl+C` 后重跑同一命令即可断点续传。

### 2. 对齐现有 NAS 目录结构与绿联 NFSv3 权限修复
- 单数据集直放 `/mnt/nas_platform/<dataset_name>/`（与 `HIW-500-LeRobot/`、`wanda_drop_trash/` 一致）；多任务集合直放 `/mnt/nas_platform/<collection>/<task>/`（与 `agibot_world_alpha/<task>/` 一致）。
- 从本地高速盘同步到绿联 NAS 时，勿用 `rsync -a`（NFSv3 `all_squash` 会报 `chgrp Operation not permitted` 退出码 23），且落盘后补一次 `chmod -R 0777` 消除 NFS `mode=0000` 只读权限异常：
  ```bash
  rsync -rt --no-p --no-g --no-o --chmod=ugo=rwX \
    /mnt/dataset1/<dataset_name>/ /mnt/nas_platform/<dataset_name>/
  chmod -R 0777 /mnt/nas_platform/<dataset_name>
  ```
- 若直接下载到 `/mnt/nas_platform/<dataset_name>`，下载校验完成后同样执行一次 `chmod -R 0777 /mnt/nas_platform/<dataset_name>`。
