"""支持 `python -m egopro2lerobot` 方式直接调用。"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
