# 0009 环境事实更新：Codex 续接与联网

> - **类别**：输入（只追加，不改写）
> - **记录日期**：2026-10-21
> - **背景**：本文补充 `0006-环境事实更新-Codex沙箱.md`，来自推进「Codex 协作规程」决策票时 Claude 的实测（`codex-cli 0.163.0`）。
> - **实验资产**：脚本与原始输出位于 `.scratch/platform-v1/assets/08-codex-workflow/`（`sandbox_probe.sh`、`sandbox_probe-20261021.txt`）。实验在临时目录新建的独立 git 仓库中执行，未触碰本仓库。

## 在 git worktree 里运行

- 执行 `codex exec -C <worktree> -s workspace-write` 时，Codex 可以在 worktree 内写入文件，也能正常运行 `git status`。
- 但 `git add` 与 `git commit` 都会失败：worktree 的索引位于主仓库的 `.git/worktrees/<名字>/` 下，在沙箱中为只读（报错 `Unable to create '.../index.lock': Read-only file system`）。
- 因此在 worktree 中，Codex 连暂存都无法完成，所有改动只能留在工作区。

## `codex exec resume` 在当前目录工作

- `codex exec resume` 不支持 `-C` 和 `-s` 参数。
- 续接会话会**在执行 `resume` 命令时所在的当前工作目录运行**，而不是首次 `-C` 指定的目录。
- **实测教训**：首轮在 worktree 中运行，随后两轮续接都在主仓库目录执行，导致新建文件全部落到了主仓库目录而非 worktree。Codex 回复「已创建」本身没错，只是写错了目录。
- 不带沙箱参数续接时依然具备写权限。为确保行为确定，续接时应通过 `-c 'sandbox_mode="..."'` 显式指定沙箱模式。

## 联网能力

- **联网搜索可用**：组合 `-s read-only` 与 `-c 'web_search="live"'` 时，Codex 可以使用内置联网搜索。实测成功检索了 `pypi.org` 上的 `lerobot` 页面，运行日志中有 `web_search` 事件记录。
- **命令行禁止联网**：在只读沙箱中执行 `curl https://pypi.org/...` 会报 `failed to open socket: Operation not permitted`，无法下载文件、克隆仓库或安装依赖。

## 读权限边界

- 只读沙箱可读取工作目录以外的路径：实测读到了 `/etc/os-release`，并列出了 `/mnt/dataset1`、`/mnt/dataset2`、`/mnt/datasets`。
- 这意味着 `AGENTS.md` 禁止参考的两个旧项目，沙箱在物理上拦不住（本次未实测读取它们）；此外，本机 `~/.codex/config.toml` 还把 `/` 和这两个旧项目都标为了 `trusted`。
- 因此「不读旧项目」这条约束只能依赖派工提示明确强调，并在事后审计运行日志中的实际命令。
