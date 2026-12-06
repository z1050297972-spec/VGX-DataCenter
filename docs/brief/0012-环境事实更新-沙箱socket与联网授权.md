# 0012 环境事实更新：沙箱的 socket 限制与实现派工的联网授权

> - **类别**：输入（只追加，不改写）
> - **记录日期**：2026-10-23
> - **背景**：本文补充 `0006`、`0009`、`0011`，源于 M0 第 2 张工单「Web 骨架与前端检查链」派工 B 遇到的阻塞。详细复核见该工单的 `Comments`。

## 实测事实

- **`workspace-write` 沙箱禁止 socket 发送调用**（`codex-cli 0.163.0`，seccomp 拦截）：
  - `socket.socketpair()` 可以创建，但调用 `send` 会报 `PermissionError: [Errno 1] Operation not permitted`；
  - 对同一个 socket 调用 `os.write`、`recv` 正常，管道（pipe）也正常。
- **直接后果：沙箱内无法测试 FastAPI**：
  - `asyncio` 从其他线程唤醒事件循环（`call_soon_threadsafe`）依赖向 `socketpair` 执行 `send` 写入 1 字节；
  - Starlette 会将同步路由函数与 `StaticFiles` 文件读取派发到线程池，导致 `TestClient` 和 `httpx.ASGITransport` 永久挂死（不涉及多线程的 `asyncio.run` 则正常）；
  - `0011` 中记录的「`pnpm build` 报 `Failed to create stream fd`」和「本地 HTTP 服务起不来」，根源正是同一项限制。
- **有效配置**：启用 `-c 'sandbox_workspace_write.network_access=true'` 后，`send` 恢复正常，`TestClient` 测试可顺利跑完；但副作用是 Codex 内的命令也获得了真实联网能力（实测 `curl https://pypi.org/` 返回 `200`）。
- **无效配置**：单独打开 `network.allow_local_binding=true` 或 `sandbox_workspace_write.allow_local_binding=true`，`send` 依然被拦截。二进制内的 `allow_unix_sockets` 属于网络代理按路径放行机制，对 `socketpair` 无效。
- **放弃绕行方案**：在测试进程里将 `_write_to_self` 的 `send` 替换为 `os.write` 虽然技术可行，但 Codex 判定此举属于绕过沙箱安全控制而拒绝执行；主会话认同这一判断，明确不再尝试绕过路线。

## 负责人的决定（2026-10-23，N1）

- **放开实现票网络参数**：实现类工单的派工（派工 A、派工 B、修复轮）统一附加 `-c 'sandbox_workspace_write.network_access=true'`。这是经负责人明确授权的官方沙箱配置，不属于 `CLAUDE.md` 禁止的「绕过沙箱参数」。
- **写范围不变**：沙箱可写边界仍严格限定在该工单的工作目录内。
- **只读任务保持断网**：调研、盘点等非代码任务继续遵循 `codex-workflow.md` 第 8 节，使用 `-s read-only`。
- **配套三道防线**：
  1. **提示词明令禁止**：在派工提示的「边界」段明确写明不安装依赖、不主动联网。
  2. **审计运行日志**：评审时逐条检查执行日志，只要出现 `pip`、`uv add` / `uv pip`、`pnpm add` / `pnpm install`（未带 `--frozen-lockfile`）、`npm`、`npx`、`curl`、`wget`、`git clone`、`git fetch` 等安装或联网命令，整轮直接打回。
  3. **核对锁文件**：评审时照常检查依赖清单与锁文件是否存在非预期变更。
