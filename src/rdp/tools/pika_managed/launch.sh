#!/usr/bin/env bash
# 平台登记此脚本；不复用旧 CLI 的命令入口，也不写共享环境。
set -euo pipefail
HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
export PYTHONPATH="$HERE/scripts"
export PYTHONDONTWRITEBYTECODE=1
# 登记校验的是 Python 源码；从独占工作目录查缓存，避免加载工具库的旧字节码。
export PYTHONPYCACHEPREFIX="$PWD/.pika-pyc"
exec "$HERE/.venv/bin/python" -m pika_managed._entry "$@"
