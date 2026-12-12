"""集中导入真实的 FastAPI 测试客户端，兼容项目目前声明的 httpx。"""

import warnings

from starlette.exceptions import StarletteDeprecationWarning

# 仅在导入期间处理 Starlette 对现有 httpx 后端的弃用提示。项目切换到 httpx2 后删除此兼容块。
# 不影响请求执行期或其他模块的任何告警。
with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore",
        message=r"^Using `httpx` with `starlette\.testclient` is deprecated; install `httpx2` instead\.$",
        category=StarletteDeprecationWarning,
        module=r"^fastapi\.testclient$",
    )
    from fastapi.testclient import TestClient as TestClient
