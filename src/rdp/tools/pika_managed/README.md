# Pika 原生数据的 RDP 托管入口

本入口是独立命令行工具 `pika2lerobot` 的平台适配，不修改旧 CLI。
网页选择一个已登记的 `pika_native` 数据块，逐集预检、选择保留集并生成 LeRobot v3.0。
预检读取 HDF5 的数值和六路相机路径并检查文件可读，不得据此认定画面有效。

转换沿用 HDF5 的帧顺序，以 30 fps 编号，不同步、不插帧。先左后右，每侧写入位置、
旋转矩阵的前两列和开合角，一共 20 维。`action` 等于同帧实测状态，不是控制命令。
四路彩色以 H.264 编码，两个深度特征在 Parquet 中无损保存 uint16 毫米值。
入库前同时核对转换回执与集溯源，禁覆盖、禁写输入盘。

## 部署交接（需管理员按平台发布流程操作）

- 在**托管副本**中保留登记版本的 `scripts/hdf5_to_lerobot_v30.py`，把本目录的 Python
  文件复制到同级 `scripts/pika_managed/`。保持独立版 `bin/pika2lerobot` 不变。
- 将 `launch.sh` 复制为托管副本的 `bin/pika2lerobot-managed` 并赋予执行权限。
  使用独立版已验证的 Python 环境（含 h5py、Pillow、numpy、PyYAML 与锁定的 LeRobot）。
- 按 `tool.toml.example` 登记启动器大小、SHA-256 和整个 `scripts/` Python 源码树指纹。
  在登记包放有效双 Pika YAML，并添加顶层 `rdp: {fallback_task: "Grab the tube"}`。
  预检与转换使用这一份 YAML；可替换兜底任务文字，不可更改双机相机顺序。
- 通过受管导航接口登记解包目录为 `pika_native`。该目录直接包含 `episodeN/data.hdf5`
  及 HDF5 引用的相机文件。使用 worker 账户确认文件可读，并在登记的 NAS 可写区做验收。
  只复制代码，不会自动登记数据源或上线工具。

## 本地验收

常规 RDP 测试用临时伪工具验证平台协议，不在 RDP 虚拟环境安装 LeRobot。
如需验收真实 HDF5 和 V3 产物，在仓库根目录用已固定的独立工具环境运行：

```bash
TOOL_HOME=/path/to/standalone/pika2lerobot
export PYTHONPATH="$PWD/src"
export RDP_PIKA_TEST_KIT="$("$TOOL_HOME/.venv/bin/python" tests/conversion/pika_tool_kit.py "$TOOL_HOME")"
.venv/bin/pytest -q tests/conversion/test_pika_conversion_contract.py
```

验收包只写本机临时目录，可在测试完成后删除。真实样本包含源集 2、10 以及一个坏集，
验证不转换坏集、同帧状态/动作、时间戳、四路视频、两路 16 位深度值和入库血缘。
