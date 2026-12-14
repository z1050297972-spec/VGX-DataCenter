# LeRobot 统一 11 项校验

输入为一个 LeRobot v2.x 或 v3.x 子集的根目录。工具只读数据集，按行读取 JSONL，按批解码所有 Parquet 列并逐流解码 MP4 并计数。无需导入训练框架或指定模型架构。

1. 目录可读，info、episodes、tasks、data 和声明视频时的 videos 齐备。
2. 权限、空文件及传输和编辑残留。
3. 全部 Parquet 分片和 MP4 可解析。逐个视频流比对实际解码帧数与文件声明的帧数，数量不相等、截断或损坏均不通过。
4. info、集表、帧表的集数与帧数一致。
5. 集编号从零连续，每集的行不交错。
6. 集内帧号、全局索引、半开区间与分片位置对齐。
7. 每帧引用的任务编号有效，对应文本去空白后非空。未引用的占位任务不影响结论。
8. 数据分片列名、类型与向量维度一致，无空值或变长行。
9. splits 区间有效且不越界。
10. 每集时间戳严格递增。
11. 相邻时间差与 1/fps 一致，数据集视频流帧率和声明相符。数据流按 `videos/` 或 `info.json` 的 `video_path` 布局识别，其他 MP4 仍检查容器完整性。相对误差容限为 0.1%，浮点时间戳另计一个最小可表示间隔的舍入误差。

运行环境需要 Python 3.12、PyArrow 和 PyAV。可通过 LEROBOT_VALIDATOR_PYTHON 指定解释器。未指定时优先使用工具目录的 .venv，否则使用工作站的 lingbotvla。测试在工具目录中运行。

```bash
bin/lerobot_validator --help
bin/lerobot_validator "/path/to/subset" --report /tmp/subset.validation.json
rdp inspect-lerobot "/path/to/subset" --report /tmp/subset.rdp.json
python -m pytest -q tests
```

终端向标准输出写一份 JSON。退出码 0 表示通过，1 且有完整报告表示数据不合格。独立工具的 `--report FILE` 在数据集外新建 JSON，文件已存在时不覆盖。此模式写出成功返回 0，包括数据不合格的报告。平台命令 `rdp inspect-lerobot --report FILE` 另存与标准输出相同的报告，通过返回 0，不合格返回 2，工具执行或报告异常返回 1。网页审核抽屉的「下载校验报告 JSON」保存当前账号可见的全部子集结果。读取 `verdict` 获取结论，`coverage` 标记覆盖情况。为兼容平台历史报告，11 项在 `l1_checks` 中，按 `number` 定位。行号从零开始，每项保留问题总数与前三个样例。

第 3 项的 `evidence.video_frames` 记录帧数对比及不一致样例。分段视频未声明总帧数时，`declared_frames` 写为 `null`，`decoded_frames` 记录实际可解码帧数。未声明本身不影响通过。每路相机的 `difference_from_data` 是其实际解码总帧数减去数据表行数，正数表示富余，仅供说明。该差值不能证明哪些帧被引用，也不能抵消单个文件的损坏。要发现传输后的截断，须校验接收端实际文件。

发布时通过工具库维护流程将本目录放到 `<nav_root>/工具/lerobot_validator/`，保留启动器执行权限。平台与工具分别发布。平台联测从相邻的 tool-ensemble 检出复制工具到假导航层，也可通过 RDP_TEST_VALIDATOR_DIR 指定本目录。
