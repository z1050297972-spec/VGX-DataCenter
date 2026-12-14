# LeRobot 统一 11 项校验

输入为一个 LeRobot v2.x 或 v3.x 数据集或子集的根目录。平台每次检查一个目录，在其中写入 `report.json`，与 `data/`、`meta/`、`videos/` 同级。报告不存入 SQLite。工具按行读取 JSONL，按批解码所有 Parquet 列并逐流解码 MP4 并计数，不修改原始数据。无需导入训练框架或指定模型架构。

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
bin/lerobot_validator "/path/to/subset" --report "/path/to/subset/report.json"
python -m pytest -q tests
ruff check .
ruff format --check .
```

平台按 `rdp-tool.toml` 传入 `--report <子集目录>/report.json`。全部检查完成后，工具在目标文件所在目录写完临时文件，再原子替换目标文件。重检时已有的完整报告不影响检查。写出成功时标准输出为空，`pass` 和 `fail` 均返回 0。执行或写入错误返回 2，此时不能把旧报告当作本次结果。

省略 `--report` 时只向标准输出写一份 JSON，不创建或更新报告文件。通过返回 0，数据不合格返回 1。

读取 `verdict` 获取结论，`coverage` 标记覆盖情况。11 项在 `l1_checks` 中，按 `number` 定位。行号从零开始，每项保留问题总数与前三个样例。

第 3 项的 `evidence.video_frames` 记录帧数对比及不一致样例。分段视频未声明总帧数时，`declared_frames` 写为 `null`，`decoded_frames` 记录实际可解码帧数。未声明本身不影响通过。每路相机的 `difference_from_data` 是其实际解码总帧数减去数据表行数，正数表示富余，仅供说明。该差值不能证明哪些帧被引用，也不能抵消单个文件的损坏。要发现传输后的截断，须校验接收端实际文件。

发布时通过工具库维护流程将本目录放到 `<nav_root>/工具/lerobot_validator/`，保留启动器执行权限。平台与工具分别发布。平台联测从相邻的 tool-ensemble 检出复制工具到假导航层，也可通过 RDP_TEST_VALIDATOR_DIR 指定本目录。
