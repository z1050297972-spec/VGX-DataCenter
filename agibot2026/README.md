# agibot2026

面向 **AgiBot World 2026（G2 / `g2a`，保持 LeRobot `v2.1` 格式）** 的统一命令行处理与三层多模态清洗工具。按照与 [mcap2lerobot](../mcap2lerobot/README.md) 相同的工程规格整理，将原本分散的「断点续跑解压」、「深度视频与元数据剔除」、「`task_<ID>` 共有任务名重命名」以及经 **Gemini 4 Argon + GPT-6.2-Astra** 四轮交叉审核与六路相机多模态会诊达成的「三层漏斗静止/异常帧清洗」统一为一个命令行程序。

| 子命令 | 作用 |
|---|---|
| `info` | 查看单个子集或总目录概要：子集数、版本分布、总集数/总帧数、相机通道、深度剔除状态、`(state, action)` 维度分布 |
| `extract` | 断点续跑将 `/mnt/dataset1/agibot_world_2026` 下的 `.tar.gz` 与 `.tar.gz.000` 分卷解压到目标盘，支持直接跳过仿真 `depth_patch` |
| `remove-depth` | 预览、隔离、恢复或永久删除 LeRobot `v2.1` 深度视频目录，并原子更新 `meta/info.json` 与 `meta/episodes_stats.jsonl` |
| `rename-tasks` | 读取各 `task_<ID>` 下子集的 `meta/tasks.jsonl` 交集，将 `task_<ID>` 重命名为共有任务名（支持重名后缀、全留后缀、同名合并及下划线化） |
| `verify` | 按双模型共识的**三层漏斗规则**只读检查子集，输出可删首尾/段中静止区间、慢漂/缺位姿复核项，并支持自动导出 **6 路相机联审拼图 PNG** |
| `clean` | 按三层规则（或 `verify --result` 生成的报告）安全裁剪静止帧，输出干净的 LeRobot `v2.1` 子集（未裁剪集视频零重编码） |
| `pipeline` | 一键串联 `extract` → `remove-depth` → `rename-tasks` → 可选 `verify`（默认只读预览，加 `--apply` 执行） |

---

## 运行环境

启动器 `bin/agibot2026` 固定使用 `/home/shawn/miniconda3/envs/lerobot/bin/python -B`（含 `numpy`、`pyarrow`、`av`、`Pillow`），开启 `PYTHONDONTWRITEBYTECODE=1`，不修改 conda 环境。

---

## 命令与选项

先从 `info` 或 `verify` 开始；涉及解压、去深度、重命名和清洗的写入操作，只对获准使用的工作副本与输出目录执行。不要在原始数据目录或已入库数据上就地运行 `--apply`、`--purge` 或 `--force`。`pipeline` 的可选 `verify` 只检查，不会代替 `clean` 生成清洗产物。

```bash
# 1. 查看总目录或单子集概要
bin/agibot2026 info [/mnt/nas_platform/agibot_world_2026]

# 2. 断点续跑解压（默认跳过已完成归档；可加 --skip-depth-patch 直接跳过仿真深度补包）
bin/agibot2026 extract [--src /mnt/dataset1/agibot_world_2026] [--dst /mnt/nas_platform/agibot_world_2026] \
  [--category ImitationLearning] [--skip-depth-patch] [--dry-run]

# 3. 批量剔除深度数据并清理备份目录（默认只读预览）
bin/agibot2026 remove-depth /mnt/nas_platform/agibot_world_2026 --batch
bin/agibot2026 remove-depth /mnt/nas_platform/agibot_world_2026 --batch --apply --skip-blocked
bin/agibot2026 remove-depth /mnt/nas_platform/agibot_world_2026 --batch --purge --confirm-permanent --remove-backup-dir

# 4. 按 meta/tasks.jsonl 共有名重命名 task_<ID>（默认只读预览对照表）
bin/agibot2026 rename-tasks /mnt/nas_platform/agibot_world_2026 [--mode conflict-id|always-id|merge] [--no-spaces] [--apply]

# 5. 三层漏斗清洗检测（支持 -v/-vv、导出 JSON 报告与 6 路相机联审拼图）
bin/agibot2026 verify -c configs/agibot_g2.cleaning.toml -v \
  [--trim-scope head-tail|all] [--long-static-s 3.0] [--min-delete-s 3.0] [--buffer-frames 15] \
  [--export-contact-sheets /tmp/contact_sheets] [--result /tmp/verify_report.json] \
  <子集或总目录>

# 6. 执行 v2.1 静止帧裁剪并输出干净的 v2.1 子集
bin/agibot2026 clean -c configs/agibot_g2.cleaning.toml \
  [--from-report /tmp/verify_report.json] [--trim-scope head-tail|all] [--force] \
  <源子集路径> -o <新输出子集路径>

# 7. 一键全流程（NAS 格式化重跑时可一条命令预览 / 执行全套流程）
bin/agibot2026 pipeline [--src /mnt/dataset1/agibot_world_2026] [--dst /mnt/nas_platform/agibot_world_2026] \
  [--rename-mode conflict-id|always-id|merge] [--no-spaces] [--with-verify] [--apply]
```

---

## 可调参数一览（也可用于平台 Web 端选项映射）

### `rename-tasks` 选项

| 选项 | 可选值 / 默认值 | 说明 |
|---|---|---|
| `--mode` | `conflict-id`（默认）、`always-id`、`merge` | `conflict-id`：仅同级目录重名时附带 `task_<ID>` 后缀；`always-id`：所有任务均保留 `task_<ID>` 后缀；`merge`：将同级同名 `task_<ID>` 下的子集归并到同一目录 |
| `--no-spaces` | 默认关闭 | 开启后将任务名中的空格和标点统一替换为下划线 `_` |
| `--apply` | 默认关闭（只读预览） | 确认预览对照表无误后实际执行重命名 |

### `verify` / `clean` 三层漏斗清洗选项（配置文件：`configs/agibot_g2.cleaning.toml`）

| 选项 | 默认值 | 说明 |
|---|---|---|
| `--trim-scope` | `head-tail` | `head-tail`：仅自动裁剪贴着集首或集尾的净静止段，保持集内时间连续；`all`：同时裁剪段中静止并写入 `cut_boundaries` |
| `--long-static-s` | `3.0`（90 步） | 触发长静止候选段的最短持续秒数 |
| `--min-delete-s` | `3.0`（90 步） | 扣除动作/交互侧缓冲帧后，净删除区间仍需满足的最短秒数（按步数 `d_b - d_a` 核验） |
| `--buffer-frames` | `15`（0.5 秒） | 靠近动作或视觉交互边界保留的过渡缓冲帧数 |
| `--min-episode-frames` | `30`（1.0 秒） | 裁剪后单集最少保留帧数；若原集 `≥ 30` 帧而裁后 `< 30` 帧，自动撤回该集裁剪 |
| `--step-threshold` | `0.001` | 第一层：全身 `observation.state` 位姿与 `action` 目标单步最大绝对差、底盘欧氏步长、归一化四元数最短转角及底盘速度阈值 |
| `--window-span-threshold` | `0.003` | 第一层：候选段内部 1 秒（30 帧）滑动窗口最大极差阈值（拦截慢速漂移） |
| `--segment-span-threshold` | `0.005` | 第一层：候选段整段最大跨度阈值（拦截 10 秒级微速蠕动） |
| `--visual-global-threshold` | `2.0` | 第二层：工作区三路相机（`top_head`、`hand_left`、`hand_right`）`0.1s` 帧对全画面平均像素差阈值 |
| `--visual-patch-threshold` | `6.0` | 第二层：工作区三路相机 `0.1s` 帧对 `8×8` 局部网格最大块平均像素差阈值（捕捉远处顾客走近、夹爪/衣物余摆） |
| `--visual-confirm-steps` | `2`（0.2 秒） | 第二层：抗单帧压缩噪点/灯光闪烁的连续确认采样步数 |
| `--no-visual` | 默认关闭 | 跳过第二层视频抽帧，仅跑第一层数值与事件门（秒级快速初筛） |
| `--allow-unobservable-base` | 默认关闭 | 对缺少 `state/robot/position` 的 37 个固定点位子集允许同样按上肢+视觉门自动裁剪 |
| `--export-contact-sheets` | 不导出 | 指定输出目录后，自动为检出的可删段与争议段生成 **6 路相机 × 5 采样帧联审拼图 PNG** |

---

## 双模型共识三层漏斗清洗规则说明

1. **第一层（数值与事件保护门）**：
   - `meta/info.json` 中的 `key_frame`（除整集 `Task Frame` 外，如 `Success Frame`、`2D Bounding Box`、`Intervention Frame`）、`take_over` 以及 RL 终止列（`done/succeed/truncated/intervened != 0`）拥有**最高不可删优先级**（含受保护事件的 `<30` 帧短集绝不整集剔除）。
   - 单步门同时检查全身 `observation.state` 位姿（双臂 14 维、左右夹爪、头 3 维、腰 5 维、底盘三维位置与单位四元数最短转角）和 `action` 控制目标及 `action/robot/velocity`。
   - 仅在已通过单步门的连续候选段内部计算 30 帧滑窗极差（`< 0.003`）与整段跨度（`< 0.005`），避免跳变帧反向污染前序静止帧。
   - `action_jump > 0.5` 仅记入报告（实测全库跳变均为控制指令重新对齐实测位置，删单帧反而破坏对齐）。
2. **第二层（工作区三路相机 `0.1s` 密集 `8×8` 局部 ROI 视觉定界门）**：
   - 对数值候选段 `[s_a, s_b]`，在工作区相机（`top_head`、`hand_left`、`hand_right`，排除拍身后遥操员的 `head_back_fisheye`）上按每 3 帧（`0.1s`）构造帧对 `(f_k, f_{k+1})`；
   - 三路相机须在同一帧对上全部满足 `global_mean_diff < 2.0` 且 `8×8_max_patch_diff < 6.0`（支持连续 2 步确认抗单帧噪点），取全部通过的帧对闭区间 `[v_a, v_b] = [f_p, f_{q+1}]`（不含越界帧对远端），并核验步数 `v_b - v_a ≥ 90`。
3. **第三层（动作侧 15 帧缓冲与净步数二次核验）**：
   - 在 `[v_a, v_b]` 靠近动作或视觉交互的一侧留出 `15` 帧（`0.5s`）缓冲，得到最终删除闭区间 `[d_a, d_b]`；
   - 再次按**步数**核验 `d_b - d_a ≥ 90`（`3.0s`），且在默认 `head-tail` 模式下要求 `[v_a, v_b]` 本身贴着集首（`0`）或集尾（`N-1`）。

---

## 在数据平台里的使用

截至 2026-11-20，本机平台已登记本工具并移除旧的 `agibot2lerobot-g2` 归档合并工具；平台 Git 主线尚未纳入新版登记。**工具库显示「可用」只代表登记与指纹通过，不代表网页能完成新版 G2 的预览、转换和入库。**

- **登记名与登记包**：工具本体在 `/mnt/datasets/工具/agibot2026/`；平台登记名为 `agibot2lerobot-2026`，本机部署清单在 `~/.local/opt/rdp/tools/agibot2lerobot-2026/`。登记副本也留在开发工作区，未纳入主线提交。
- **指纹锁定**：`tool.toml` 通过启动器 `bin/agibot2026` 的 `sha256` 以及 `agibot2026/` 源码树的 `tree_sha256` 锁定版本；修改源码后需重新计算指纹并更新 `tool.toml`。
- **说明与配置展示**：在平台 Web 页面的「数据 → 工具库」中点击 `agibot2lerobot-2026` 行可查看完整参数配置与命令模板，点击「说明」直接渲染本 `README.md`。
- **网页与 CLI 的区别**：部署清单将 `convert` 映射到 `clean`，仅接受 `--format v2.1`，且未声明网页 `preview` 命令。现阶段用本页的独立 CLI 入口处理已解压子集：`verify` 检查，`clean` 输出新子集。不把该输出称作 v3.0，也不把独立处理当成平台自动入库。
- **与旧工具的关系**：旧 `agibot2lerobot-g2` 从归档流式合并到 v3.0，已从本机工具库和部署登记中移除；当前工具输出保持 v2.1。G2 单子集 v2.1 → v3.0 的无删帧迁移是独立开发，不是本工具的子命令。

