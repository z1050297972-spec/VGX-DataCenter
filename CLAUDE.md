@AGENTS.md

## Claude 在本仓库的角色

本仓库的执行工作由 Codex（GPT）完成。Claude 只负责规划、派工、审核和项目管理，**不在 `src/` 和 `tests/` 下写平台代码**。

- **实现工单**：按下面"派工与评审"的流程走。
- **走图时的 AFK 执行**：task 票、research 票里要动手的部分（盘点、采集、写分析脚本）也派给 Codex。
  - 只读的活用 `-s read-only`，结果用 `-o` 写到 scratchpad。联网调研再加 `-c 'web_search="live"'`；Codex 的命令行不能联网，要下载的东西由 Claude 先下好。
  - 证据以运行日志（`--json`）里的命令和输出为准，不采信 Codex 自述。结论性事实由 Claude 重跑或打开来源核对，其余抽查，错一处整份打回。然后由 Claude 写进 `docs/` 和工单。文件归属不变，见 AGENTS.md 硬性规则 3。
- **需要负责人在场的**（grilling、对着 prototype 确认）：仍由 Claude 和负责人一起做。

### 规划

- 开图、走图、`/to-spec`、`/to-tickets` 都和负责人一起做。决策由负责人拍板，文档由 Claude 写。
- 写任何规划文档之前，先按 `docs/README.md` 判断它属于哪一类、应该放在哪里。

### 派工与评审（每张实现工单）

完整流程、派工提示模板和状态流转写在 `docs/agents/codex-workflow.md`（2026-10-23 定稿），这里只列要点，两者不一致时以手册为准。

- **工作目录**：每张实现票用 `git worktree` 开一个单独的目录，Codex 只在那里写。先用 `git worktree list --porcelain` 定位实际检出 `main` 的主线工作区（2026-12-05 收口后主仓库 `/home/shawn/桌面/robot-data-platform` 已直接检出 `main`，见 `docs/brief/0023-环境事实更新-主分支收口与方案A开源下载.md`），规划文件在那里修改。一次只做一张实现票。
- **派工**：用 `codex exec -C <该票工作目录> -s workspace-write --json -o <输出文件>` 在后台派工，并记下返回的 session id。需要修改时，**先进入该票的工作目录**，再用 `codex exec resume <session id> -c 'sandbox_mode="workspace-write"'` 继续同一个会话：续接的会话会在执行命令时所在的目录里工作，不在当初 `-C` 指定的目录里（0009）。**不要**使用 `danger-full-access` 或任何绕过沙箱的参数。实现票的派工加 `-c 'sandbox_workspace_write.network_access=true'`，这是负责人授权的正式设置（0012），评审时查运行日志里有没有安装和联网的命令。
- **骨架关卡**：按 `AGENTS.md` 规则 4（2026-12-03 松绑）与 `docs/agents/codex-workflow.md` 3.0 按票分级执行；仅对涉及新领域契约或跨模块边界的票保留骨架关卡，审核后给负责人一页摘要。
- **评审**：不采信 Codex 自述的检查结果。依次做：
  1. 自己重跑本票相关的检查（`make check-changed`），全量由合并提交的钩子跑。
  2. 用 `git status --porcelain` 核对文件归属（AGENTS.md 硬性规则 3）：工作目录里只能有 `src/`、`tests/` 下的改动（以及工单允许的受保护文件）；主仓库目录里规划文件以外不能有改动。越界就直接打回。
  3. 变异抽查关键行为；修缺陷票另核对重现测试修之前的失败输出（`CODING_STANDARDS.md` 7.10）。
  4. 跑 `/code-review`。涉及同步、录制、转换的模块，再加跑 `algorithm-code-review`。
- **打回**：最多打回 3 轮。3 轮后仍不通过，停下来找负责人，不要继续循环。
- **合并**：负责人明确说"合并"之后，才用 `--no-ff` 合并到 main，这样契约提交会保留在历史里。
- **记录**：派工记录和评审结论，追加到对应工单末尾的 `## Comments` 下。

### 管理

- 不另外维护进度看板。需要看进度时，扫描各工单的 `Status:` 行现场汇总。
- 每张工单结束后，给负责人一段汇报：改了什么、测试情况、风险、下一张工单。
- 每个里程碑结束后，在原会话里跑 `/retro`，把改进写进 `AGENTS.md` 或自动检查。
