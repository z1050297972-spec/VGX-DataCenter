# 0011 环境事实更新：Codex 运行与执行线

> - **类别**：输入（只追加，不改写）
> - **记录日期**：2026-10-22
> - **背景**：本文补充 `0006`、`0009`，记录规划与执行并行推进首日的现场实测。
> - **留存资产**：Codex 运行日志留在临时目录未入库；提示词与最终回复保存在 `.scratch/platform-v1/assets/job-queue-research/` 与 `.scratch/platform-v1/assets/16-dataset-browser/`。

## 模型与网关

- **默认配置**：`~/.codex/config.toml` 默认配置为 `model = "gpt-6-astra"`、`model_reasoning_effort = "high"`，`provider = "custom"`，`wire_api = "responses"`，`base_url` 为局域网地址 `http://192.168.0.180:8088`。
- **显式参数支持**：
  - 命令行显式传入 `-m gpt-6-astra -c model_reasoning_effort='"high"'` 可正常调用（只读冒烟测试返回 `OK`）；
  - `codex exec resume` 同样支持 `-m` 参数（核自 `codex-cli 0.163.0` 的 `--help`）。
- **一次网关故障（约 05:00）**：
  - 经代理 `127.0.0.1:7897` 访问网关超时（`curl` 等待 8 秒无响应），而直连 0.6 秒即返回 `302`；
  - Codex 报错 `stream disconnected before completion: error sending request`，重连至第 4/5 次后最终超时；
  - 经负责人处理后恢复正常，具体根因（代理规则或网络环境）未追查。
- **当日网络差异**：与 `0002`、`0007` 记录不同，当时 Wi-Fi `wlp3s0` 地址为 `10.1.179.3/16`，并多出一块网卡 `enxf681c4ced907`（`172.20.10.3/28`），疑似 USB 共享的手机热点。
- **无害警告**：配置中的 `disable_response_storage` 已被 Codex 忽略，每次运行均会打印一条警告，但不影响执行。

> 来源：`codex exec --help`、`codex exec resume --help`、`curl --noproxy '*'` 与经代理 `curl` 对比、`ip -br addr`、`ip route get 192.168.0.180`。

## 运行方式

- **非 git 仓库目录**：在此类目录运行 `codex exec` 必须添加 `--skip-git-repo-check`，否则报错 `Not inside a trusted directory and --skip-git-repo-check was not specified.`。
- **标准输入重定向**：未关闭或重定向 stdin 时，`codex exec` 会输出 `Reading additional input from stdin...` 并永久阻塞。调用时需附加 `< /dev/null`，或以 `- < prompt.md` 从文件喂入提示词。
- **沙箱禁止创建 socket**：
  - 在 `workspace-write` 沙箱下，`pnpm build` 会打印 `Failed to create stream fd: Operation not permitted`，但不影响构建产物；
  - 本地 HTTP 服务无法启动，导致 Codex 无法在沙箱内自行拉起页面做实测。
- **联网调研证据不全**：运行日志中的 `web_search` 事件仅记录查询词，不保存返回正文，无法仅凭日志核对 Codex 读到了什么内容。在作业队列调研中，Codex 共发起 14 次搜索，相关版本、发布日期与维护状态最终由 Claude 逐一补查核实。

## Claude 的使用额度

- **中途受限**：约 06:00 起，三个后台 agent 均因 Claude 会话额度耗尽（HTTP `429`，`You've hit your session limit`）暂停；额度于本机时间 07:10 恢复。
- **无缝续接**：已有成果未丢失，agent 上下文完好保留，发送续接消息即可断点继续。此前已派出的 Codex 进程亦不受影响，原型构建那一轮在 06:03 照常跑完。
- **工程启示**：执行线的每一步都必须将产出落盘为文件，绝不能仅留在 agent 上下文中（已补充至 `docs/agents/codex-workflow.md` 草稿）。

## 补充：本机的 `du` 实现差异

- 本机 `du` 来自 `uutils coreutils 0.8.0`，而非 GNU coreutils。
- 使用 `du -sb` 统计目录时，`uutils` **不计入目录条目本身的大小**：两层目录下仅放一个 10 字节文件，输出结果就是 `10`；而 GNU `du -sb` 会把每个目录自身（通常 4 KB）一并计入。
- **实现要求**：平台编写「统计大小」功能时，必须在代码中明确定义口径（例如只累加常规文件的表观字节数），不依赖特定 `du` 实现。`0010` 中「34 个数据集与快照偏差均在 1% 以内」的结论不受此差异影响。

> 来源：`du --version`；在临时目录创建 10 字节文件，对比 `du -sb` 输出与 Python 累加文件 `st_size` 的结果。
