# wanda_v21_to_v30

面向 **LeCAR-Lab/Wanda**（`agibot_g1`，LeRobot v2.1 合成数据）的专用转换与验收工具，可输出到新目录，也支持通过 `--in-place` 在原目录做**事务级原地转换**（不留第二份数据集），同时兼容：

- **LingBot-VLA 2.0 训练管线**（`lingbotvla` 环境：`lerobot 0.4.2` + `torchcodec 0.6.0` `seek_mode="approximate"` + `use_future_image=True` + `tolerance_s=1e-4`）
- **LeRobot 0.6.2**（`lerobot` 环境：`lerobot 0.6.2` + `torchcodec 0.10.0` + `DatasetInfo` 严格 schema）
- **PyAV / 浏览器（RDP 平台播放）**

## 为什么不能直接用官方 `convert_dataset_v21_to_v30.py`

实测 `LeCAR-Lab/Wanda/drop_trash` 存在 **6 处会导致转换失败或训练静默丢样本的问题**，本工具逐一修复：

1. **`meta/info.json` 缺少 `total_chunks` 且含多余路径键**（`metainfo_path` / `annotation_path`）→ 官方脚本直接 `KeyError`，本工具生成干净的标准 v3.0 `info.json`（`lerobot 0.6.2` 零告警）。
2. **`episode_index` 非 0 起连续编号**（`510010..544960`）→ 重映射为连续 `0..N-1`，原始映射保留在根目录 `source_episode_mapping.json`。
3. **`meta/tasks.jsonl` 编号不连续且文本重复**（`51..54` 均为同一句指令）→ 去重并重编号为连续 `0..K-1`，写入标准 `meta/tasks.parquet`。
4. **Parquet 缺少 `frame_index` 且 `index` 每集归零** → 补齐每集 `frame_index (0..L-1)` 并重写全局连续 `index (0..total_frames-1)`，同时将 `timestamp` 规范为 `float32`。
5. **标量特征 `shape: []`** → 修正为标准 `shape: [1]`（否则 `lerobot 0.4/0.5/0.6` 均报 `ValueError`），并为 20 维 `observation.state` / `action` 写入经过物理验证的字段名 `names`。
6. **源 HEVC 视频含 B 帧（`has_b_frames=2`）导致 `lingbotvla` 默认 `torchcodec 0.6.0` 解码失败**：
   - `lingbot-vla-v2` 的 `video_utils.py` 硬编码 `VideoDecoder(..., seek_mode="approximate")`，在 `torchcodec 0.6.0` 下对含 B 帧的 HEVC 查询未来帧（`t=49/30=1.6333s`）会偏 3 帧（`0.1000s > tolerance_s=1e-4`），直接触发 `AssertionError` 导致训练丢弃整条样本。
   - 默认模式 `--video-mode h264-nvenc` 利用双 RTX 3090 NVENC 去除 B 帧（`-bf 0 -g 4 -cq 28`），在保持精确帧数与零 PTS 漂移的同时，确保 `torchcodec 0.6.0`、`torchcodec 0.10.0`、`pyav` 与浏览器全部通过。

## 20 维 `observation.state` / `action` 物理语义（实测核验）

| 维度 | 字段名 | 量纲 / 范围（`drop_trash` 全量 3,496 集） | LingBot-VLA-V2 槽位 |
| --- | --- | --- | --- |
| `0` | `base_linear_vel_x` | m/s，`[0.0, 0.333]`（`a[t] == s[t+1]`） | `base.position` (`subtract_state: false`) |
| `1` | `base_angular_vel_z` | rad/s，`[-0.231, 0.231]`（`a[t] == s[t+1]`） | `base.position` (`subtract_state: false`) |
| `2..8` | `left_arm_joint_1..7` | rad，7-DoF 左臂 | `arm.position[0:7]` (`subtract_state: true`) |
| `9..15` | `right_arm_joint_1..7` | rad，7-DoF 右臂 | `arm.position[7:14]` (`subtract_state: true`) |
| `16` | `left_gripper` | state `[0, 0.217]`，action `[0, 0]` | `effector.position[0]` (`subtract_state: false`) |
| `17` | `right_gripper` | **state `[0, 119.8]`（原始编码器），action `[0, 1.0]`** | `effector.position[1]` (`subtract_state: false`) |
| `18` | `waist_pitch` | `[0, 0]`（本任务固定） | `waist.position[0]` (`subtract_state: true`) |
| `19` | `waist_lift` | cm，`[0, 34.94]`（腰部升降） | `waist.position[1]` (`subtract_state: true`) |

> **关键提醒**：
> - `right_gripper`（第 17 维）在原数据中 `observation.state` 为原始夹爪量程 `0..120`，`action` 为归一化目标 `0..1`。本工具**保持原数值无损不变**；进入 `lingbot-vla-v2` 时使用同目录的 [lingbot_wanda_drop_trash.yaml](lingbot_wanda_drop_trash.yaml)（`effector.position` 设 `subtract_state: false` 并通过 `compute_norm_stats.py` 分别计算 state/action 的 `meanstd`）即可直接训练。
> - `lingbot-vla-v2` 源码 `utils.py:232` 默认给 `subtract_state: true` 的动作设 `relative_type='quaternion_local'`，对非 `end.position` 动作会直接触发 `AssertionError`，因此 [lingbot_wanda_drop_trash.yaml](lingbot_wanda_drop_trash.yaml) 已为 `arm.position` 与 `waist.position` 显式写入 `relative_type: subtract` 并实测通过 `FeatureTransform.apply()` + `pad_and_concat()`。
> - `drop_trash` 中包含 28 条长度 `< 50` 帧的短轨迹（最短 27 帧，全部来自 `arm`/`nav` 纠偏片段），LeRobot `delta_timestamps` 会自动 pad 并在 `action_is_pad` 屏蔽 loss。

## 常用命令

```bash
T=/mnt/datasets/工具/wanda_v21_to_v30/bin/wanda_v21_to_v30

# 1. 只读巡检源目录
$T inspect /mnt/nas_platform/hotel_table_cleanup_extra/LeCAR-Lab/Wanda/drop_trash

# 2. 小样本试跑（5 集，输出到临时目录验证双环境加载 + FeatureTransform）
$T convert \
  /mnt/nas_platform/hotel_table_cleanup_extra/LeCAR-Lab/Wanda/drop_trash \
  ~/.cache/wanda_smoke_test/drop_trash_v30 \
  --max-episodes 5 --overwrite

# 3A. 原地转换（不保留第二份数据集，默认双 RTX 3090 h264-nvenc 去 B 帧，约 12–15 分钟，支持断点续跑）
# 流程：先写入同级隐藏目录 .drop_trash.v30.incoming -> 通过双环境验收 -> 原子替换 drop_trash -> 自动删除临时 .drop_trash.v21.old
screen -dmS wanda_v30 bash -lc '
  /mnt/datasets/工具/wanda_v21_to_v30/bin/wanda_v21_to_v30 convert \
    /mnt/nas_platform/hotel_table_cleanup_extra/LeCAR-Lab/Wanda/drop_trash \
    --in-place --workers 2 \
    2>&1 | tee ~/wanda_v30_convert.log
'

# 如希望原地替换后暂时保留旧版隐藏备份（.drop_trash.v21.old），额外加 --keep-backup

# 3B. 输出到新目录（保留原 v2.1 目录不变）
screen -dmS wanda_v30 bash -lc '
  /mnt/datasets/工具/wanda_v21_to_v30/bin/wanda_v21_to_v30 convert \
    /mnt/nas_platform/hotel_table_cleanup_extra/LeCAR-Lab/Wanda/drop_trash \
    /mnt/nas_platform/hotel_table_cleanup_extra/LeCAR-Lab/Wanda/drop_trash_v30 \
    --workers 2 \
    2>&1 | tee ~/wanda_v30_convert.log
'

# 查看后台进度
tail -f ~/wanda_v30_convert.log
screen -r wanda_v30

# 4. 仅需流式无损复制（不重编码，仅适用于 lerobot 0.6.2 / pyav，不兼容 lingbotvla torchcodec 0.6.0）
$T convert \
  /mnt/nas_platform/hotel_table_cleanup_extra/LeCAR-Lab/Wanda/drop_trash \
  /mnt/nas_platform/hotel_table_cleanup_extra/LeCAR-Lab/Wanda/drop_trash_v30_copy \
  --video-mode copy

# 5. 对已转换目录单独跑多环境验收
$T verify /mnt/nas_platform/hotel_table_cleanup_extra/LeCAR-Lab/Wanda/drop_trash
```

## 原地转换（`--in-place`）安全机制

1. **事务 staging，不边读边改**：转换期间所有输出都先写入同级隐藏目录 `.<目录名>.v30.incoming`，原目录全程只读不被修改；中途断电/中断可直接重跑续传（`--resume` 默认开启）。
2. **先验收、再原子切换**：必须通过 `lerobot 0.6.2` 与 `lingbot-vla-v2`（`torchcodec 0.6.0` + `FeatureTransform` 55D 槽位）验收后，才执行同文件系统原子重命名（`原目录 -> .<目录名>.v21.old`，`.<目录名>.v30.incoming -> 原目录`）；若第二步失败会自动回滚。
3. **自动清理旧备份**：切换成功并二次校验 `meta/info.json` 为 `v3.0` 后，默认自动删除 `.<目录名>.v21.old`，最终只剩原路径这**一份**数据集（转换期间会临时多占约 45–55 GB staging 空间，完成后立刻释放）。
4. **防误截断**：`--in-place` 禁止与 `--max-episodes` 联用。
5. **与下载器并发注意**：若原目录仍受后台断点续传下载服务清单托管（如 `hotel-cleanup-four-download.service`），请等该下载任务全部完成后再执行 `--in-place`，避免下载服务异常重启时按旧 v2.1 文件清单重新覆盖目录。

## 接入 LingBot-VLA 2.0 训练管线

1. 将 [lingbot_wanda_drop_trash.yaml](lingbot_wanda_drop_trash.yaml) 复制到 `/home/shawn/桌面/lingbot-vla-v2/configs/robot_configs/wanda_drop_trash.yaml`。
2. 在训练数据列表 `.txt` 中加入一行（以实际路径为准）：
   ```text
   wanda_drop_trash /mnt/nas_platform/hotel_table_cleanup_extra/LeCAR-Lab/Wanda/drop_trash
   ```
3. 运行 `lingbot-vla-v2/scripts/compute_norm_stats.py` 生成 `assets/norm_stats/wanda_drop_trash.json` 后即可直接开训。

## 测试

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /home/shawn/miniconda3/envs/lerobot_conv/bin/python -m pytest -v /mnt/datasets/工具/wanda_v21_to_v30/tests
```
