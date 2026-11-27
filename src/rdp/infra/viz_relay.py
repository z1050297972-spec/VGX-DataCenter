"""M5-09 机器人离线依赖身份（基础层）；不下载、不安装、不连接机器人。"""

# 目标架构的离线 wheel 文件名与 SDK 版本；按 ADR 0012 不再硬编码 sha256 准入锁。
WHEEL_FILENAME = "foxglove_sdk-0.30.3-cp310-abi3-manylinux_2_28_aarch64.whl"
SDK_VERSION = "0.30.3"
