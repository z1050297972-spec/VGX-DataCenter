# `rdp-dl` — 机器人开源数据集 / 模型独立终端下载工具

零第三方依赖（纯 Python 3 标准库），既可直接在终端运行，也可通过 `/mnt/datasets/工具/_manifests/rdp-dl.toml` 接入 RDP（8601）纯 CLI 工具运行器。

## 核心特性

- **直连 `hf-mirror.com` 零代理干扰**：默认 `--proxy none`，忽略环境变量里的 `all_proxy=socks://...`；显式设置 `User-Agent: rdp-dl/0.1.0`，绕过 Cloudflare 1010 拦截。
- **安全多跳重定向**：支持 `301/302/307/308`（兼容 `/api/resolve-cache/...` 与 Xet CDN），同域自动保留 `Authorization`，跨出镜像主机立即剥离令牌。
- **不限单根 LeRobot**：支持根目录无 `meta/info.json` 的多子目录仓库（如 `MINT-SJTU/RW-RL-Dataset`、`configinc/HABIT`、`RealmanRobot/RealSource-World`）与非 LeRobot 归档/模型仓。
- **精准筛选**：支持 `--subdir`、`--strip-subdir`、`--include`、`--exclude`、`--exclude-video`、`--exclude-camera`（兼容 v3.0 / v2.1 / 子目录布局）。
- **流式校验与断点续传**：`.part` 原子落盘 + HTTP `Range` 续传 + 流式 SHA-256（LFS）/ Git blob SHA-1 校验 + NFSv3 瞬时抖动重试 + 全局 429 退避。
- **平台血缘回执**：全部完成后自动生成 `.download_receipt.json`，供 RDP 入库/建链自动识别来源与元信息。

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
rdp-dl cmd lerobot/libero_plus -o /mnt/nas_platform/下载/libero_plus --systemd
```
