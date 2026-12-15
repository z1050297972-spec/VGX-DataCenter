# LeRobot 统一 12 项校验

输入为一个 LeRobot v2.x 或 v3.x 数据集或子集的根目录。平台每次检查一个目录，在全部检查完成后将 `report.json` 原子写入子集根目录，与 `data/`、`meta/`、`videos/` 同级（落盘前不预先写入 `status = "incomplete"` 的占位报告）。报告不存入 SQLite。工具按行读取 JSONL，按批解码所有 Parquet 列并逐流解码 MP4 并计数，不修改原始数据。无需导入训练框架或指定模型架构。

1. 目录可读，info、episodes、tasks、data 和声明视频时的 videos 齐备。
2. 权限、空文件及传输和编辑残留。
3. 全部 Parquet 分片和 MP4 可解析。逐个视频流比对实际解码帧数与文件声明的帧数，数量不相等、截断或损坏均告警。
4. info、集表、帧表的集数与帧数一致。
5. 集编号从零连续，每集的行不交错。
6. 集内帧号、全局索引、半开区间与分片位置对齐。
7. 每帧引用的任务编号有效，对应文本去空白后非空。未引用的占位任务不影响结论。
8. 数据分片列名、类型与向量维度一致，无空值或变长行。
9. splits 区间有效且不越界。
10. 每集时间戳严格递增。
11. 相邻时间差与 1/fps 一致，数据集视频流帧率和声明相符。数据流按 `videos/` 或 `info.json` 的 `video_path` 布局识别，其他 MP4 仍检查容器完整性。相对误差容限由必填参数 `--rate-tol` 指定（无默认值，须为有限非负浮点数），浮点时间戳另计一个最小可表示间隔的舍入误差。
12. `meta/info.json -> features` 中所有键名包含 `observation` 或 `action` 的条目均须声明有效 `names`（缺失 `names` 键、为 `null` 或列表/字典内部元素含 `null` 均告警，不含这两个词的条目如 `timestamp`、`episode_index`、`frame_index`、`index`、`task_index`、`next.reward`、`next.done` 等不检查）。

运行环境需要 Python 3.12、PyArrow 和 PyAV。可通过 LEROBOT_VALIDATOR_PYTHON 指定解释器。未指定时优先使用工具目录的 .venv，否则使用工作站的 lingbotvla。测试在工具目录中运行。

```bash
bin/lerobot_validator --help
bin/lerobot_validator "/path/to/subset" --rate-tol 0.001 --report "/path/to/subset/report.json"
python -m pytest -q tests
ruff check .
ruff format --check .
```

平台按 `rdp-tool.toml` 传入 `--report <子集目录>/report.json` 及必填浮点参数 `--rate-tol <值>`。全部 12 项检查完成后，工具在目标文件所在目录写完临时文件，再原子替换目标文件；任何前置文件缺失或损坏均不会中途停机或标记为 `incomplete`，关联下游项会写明具体前置原因并标为 `warn`，确保完成后的报告中每项仅出现 `pass` 或 `warn`（不存在 `fail`）。重检时已有的完整报告不影响检查。写出成功时标准输出为空，`pass` 和 `warn` 均返回 0。未传 `--rate-tol`、参数非法、目录不存在、无权限、磁盘满或运行时异常会向 `stderr` 打印异常类型、出错阶段/目标路径与完整 traceback 并返回 2，此时不能把旧报告当作本次结果。

省略 `--report` 时只向标准输出写一份 JSON，不创建或更新报告文件。`pass` 返回 0，存在 `warn` 时返回 1。

报告状态枚举仅保留 `pass`、`warn`、`incomplete`（仅表示“正在执行”，不会出现在落盘报告中）。顶层同时输出 `status` 与同步的 `verdict`（任意项为 `warn` 时两者均为 `warn`，否则均为 `pass`），`coverage` 固定为 `full`，`l1_warn_count` 记录告警项数，`incomplete_count` 为 `0`。12 项在 `l1_checks` 中，按 `number` 定位。行号从零开始，每项保留问题总数与前三个样例。

第 3 项的 `evidence.video_frames` 记录帧数对比及不一致样例。分段视频未声明总帧数时，`declared_frames` 写为 `null`，`decoded_frames` 记录实际可解码帧数。未声明本身不影响通过。每路相机的 `difference_from_data` 是其实际解码总帧数减去数据表行数的正差，仅供说明。该差值不能证明哪些帧被引用，也不能抵消单个文件的损坏。要发现传输后的截断，须校验接收端实际文件。

发布时通过工具库维护流程将本目录放到 `<nav_root>/工具/lerobot_validator/`，保留启动器执行权限。平台与工具分别发布。平台联测从相邻的 tool-ensemble 检出复制工具到假导航层，也可通过 RDP_TEST_VALIDATOR_DIR 指定本目录。
