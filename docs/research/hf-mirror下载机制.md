# hf-mirror 下载机制调研：M2「开源下载」的技术选型与作业编排

> **导读**：本报告实测了 `hf-mirror.com` 在本机网络与代理环境下的真实路由行为，横向对比了 `huggingface_hub`、`hfd.sh`、`git-lfs` 与「自写编排 + `aria2c` RPC」四种下载路径，并分析 Hugging Face Xet 存储后端对镜像下载、断点续传与 LeRobot v3.0 大体量仓库的影响。
>
> - **2026-12-05 状态说明**：本文保留为 2026-10-28 针对早期 M2 内置 `aria2c` 下载引擎的调研归档。2026-12-05 起平台已退役旧版内置 `aria2c` 引擎，全面切换至零依赖独立 CLI `rdp-dl` + `/downloads` 终端工作台方案 A，详见 [ADR 0013](../adr/0013-极简工具接口与纯CLI流式接入.md) 与 [brief 0023](../brief/0023-环境事实更新-主分支收口与方案A开源下载.md)。文中关于 `hf-mirror.com` API、Xet/LFS 校验与代理/TUN 重定向的一手实测结论仍具参考价值。
> - **调研日期**：2026-10-28（本机时区 −06:00；实测请求的服务器时间为 2026-10-29 03:00 UTC 前后）
> - **对应决策票**：`docs/brief/0003` 开图草案的 R-01（本图 `map.md` 将其列为 Out of scope，留给 M2 开图使用）；下游对接 G-07「下载流程与入库到导航层」。
> - **需求来源**：
>   - `docs/brief/0001`：需求 (1) 经 `hf-mirror` 下载开源数据集和权重，使用 `aria2` 并以 `curl` 兜底，两者均须支持断点续传；需求 (2) 检查 VPN 是否关闭、显示网速。
>   - `docs/brief/0003` 第 (1) 条推荐答案：先列文件、大小与 sha256 并做容量预检，`aria2 -c` 续传，失败回退 `curl -C - --retry`，校验 sha256 后入库；显式控制代理；`aria2` 跑 RPC 模式。
>   - ADR 0005：下载属 worker 作业，中断恢复方式为「续跑」，取消不清理产物、重新提交接着下；ADR 0008：产物先进暂存区，检查通过才入库；决策票 07：平台规范格式为 LeRobot v3.0。
> - **调研方法**：核查 `hf-mirror` 首页、`hfd.sh` gist、`huggingface_hub` 官方文档与发布说明、Hub Xet 文档、`aria2` 手册与 `lerobot` `v0.6.1` 源码；只读检查本机 `/home/shawn/miniconda3` 中的 `huggingface_hub` `1.30.0` 与 `hf-xet` `1.6.0`（未安装或升级任何包）；对 `hf-mirror.com` 发 4 次、对 `huggingface.co` 发 10 次只读请求（`/api/...`、`HEAD`、100 字节 `Range`），并用 PyPI JSON 查版本（未下载大文件，未改代理配置）。
> - **标注约定**：**已核对** = 亲自打开一手来源或本机实测且结果一致；**未核对** = 仅来自二手说法、用户评论或逻辑推论。

## 核心结论

1. **本机当前网络下，`hf-mirror` 实际上没有生效**：经 Clash（出口日本，`loc=JP`）请求 `hf-mirror.com` 时，API 与 `resolve` 一律返回 **308 重定向回 `huggingface.co`**；哪怕加上 `--noproxy '*'`，Clash TUN 模式仍会接管流量（已核对，实测见 §1.3）。想让镜像生效必须让 `hf-mirror.com` 走国内直连，这也印证了 `brief/0001` 要求「检查 VPN 是否关闭」的必要性（负责人已于文末明确拍板）。
2. **推荐方案：自写一层很薄的标准库编排 + 已安装的 `aria2c`（RPC 模式）+ `curl` 单文件兜底，不引入 `huggingface_hub`**：先通过 Hub HTTP API 解析分支对应的 commit 并列出完整文件树（含路径、大小、sha256），再逐文件下 `resolve/<commit>/<path>`；大文件由 `aria2` 的 `checksum=sha-256=…` 校验，小文件算 git blob sha1。断点续传、运行中调限速、`tellStatus` 进度和 `forceRemove` 取消均由 `aria2` 原生提供，零新增 Python 依赖。
3. **`huggingface_hub`（`snapshot_download` / `hf download`）不适合作为主力下载器**：自 `1.18` 起跨进程不再续传半截文件（每次用随机后缀临时文件，失败即删，仅同进程重试续传）；没有限速参数；进度只能挂 `tqdm` 钩子；线程内无法取消；`2.x` 换了 `httpx2` 且在 x86_64 强制拉入 `hf-xet`，还会与 `lerobot` `0.6.1` 的 `huggingface-hub<2.0` 区间冲突。
4. **Xet 后端不阻塞 `aria2` / `curl` 的 HTTP 续传**：Hub 上 LeRobot 大文件（parquet、mp4）已全在 Xet 中，但普通 HTTP 访问 `resolve` 会 302 跳到 `cdn.hf.co` 的 `xet-bridge`，实测支持 `Range` 并返回 `206`。若走 `hf_xet` 经镜像下载，token 虽从 `HF_ENDPOINT` 领，但分块实际拉取自 token 返回的 CAS 地址，镜像是否代理这部分**未查实**；故用 `huggingface_hub` 走镜像时应设 `HF_HUB_DISABLE_XET=1`。
5. **LeRobot v3.0 仓库文件少、单文件大，非常适合按文件粒度续传**：目录仅含 4 类 `meta/` 文件、`data/` 分片和各路相机 `videos/` 分片，体积几乎全在视频上（如 `aloha_mobile_cabinet` 共 1.74 GB，视频占 99%）。支持先下几 MB 的 `meta/` 做预览与容量预检，再按分片反查下载，但最小下载粒度为整片文件。
6. **必须防范的六项关键风险**：第三方镜像会限流（用户报 429）；gated 仓库的 HF token 会发给镜像；本机经代理连 Hub 偶发 TLS 握手失败（实测 10 次败 2 次）；单文件超 50 GB（智元 tar 分卷有 53.5 GB）走 `xet-bridge` 的行为未实测；若暂存目录按作业编号命名，取消后重提将无法续跑。

---

## 1. `hf-mirror.com` 机制与本机实测

### 1.1 镜像站定位与已知过时命令

- **站点定位**：`hf-mirror.com` 是面向国内用户的 `huggingface.co` 镜像站，首页列出了五种用法：设置 `HF_ENDPOINT`、使用官方 CLI、使用自家脚本 `hfd.sh`、为单个脚本设环境变量、网页直接下载（已核对：[hf-mirror 首页](https://hf-mirror.com/)）。
- **非官方属性**：它不是 Hugging Face 官方服务——HF 官方文档未提及该站，首页也未署名运营方；配套脚本 `hfd.sh` 作者为 gist 用户 `padeoe`（未核对：运营主体及 SLA 均未查到一手说明）。
- **鉴权方式**：镜像不支持账号登录。下载 gated 仓库需先在 `huggingface.co` 申请权限并创建 token，再将 token 交给下载工具（CLI 用 `--token`，`hfd.sh` 用 `--hf_username --hf_token`）（已核对：[hf-mirror 首页](https://hf-mirror.com/) gated 说明）。
- **首页命令已过时**：首页仍写着 `huggingface-cli download --resume-download …`。但 `huggingface-cli` 已在 `huggingface_hub` `2.0.0` 中移除并更名为 `hf`（已核对：[v2.0.0 发布说明](https://github.com/huggingface/huggingface_hub/releases/tag/v2.0.0)），本机 `1.30.0` 的 `hf download --help` 也已不含 `--resume-download` 选项（已核对：本机实测）。

### 1.2 `HF_ENDPOINT` 如何生效

- **导入时一次性读取**：`huggingface_hub` 在 `import` 时读取 `HF_ENDPOINT`（默认 `https://huggingface.co`），所有 API 与 `resolve` 请求均据此拼接为 `{ENDPOINT}/{repo_id}/resolve/{revision}/{filename}`（已核对：本机 `huggingface_hub/constants.py` L67–L70；[环境变量文档](https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables) 明确说明 "All environment variables are read at import time"）。
- **认证头转发边界**：`HF_ENDPOINT` 指向的主机会被加入 `HF_URL_HOSTS`，跟随重定向访问这些主机时会**携带 `Authorization` 头**，直到跳转到 CDN 时才剥离（已核对：本机 `constants.py` L76–L90 注释 "The auth header is forwarded to these hosts: only add trusted ones"；[v2.3.0 `file_download.py`](https://github.com/huggingface/huggingface_hub/blob/v2.3.0/src/huggingface_hub/file_download.py) `_is_same_or_hub_host`）。这意味着一旦配了 `HF_ENDPOINT=https://hf-mirror.com`，gated 仓库的 token 就会发往镜像站。
- **Xet token 地址改写**：Xet token 刷新路径为 `…/xet-read-token/<rev>`；若服务端返回的是 `huggingface.co` 地址，`huggingface_hub` 会将其改写成 `HF_ENDPOINT`（已核对：本机 `utils/_xet.py` L73–L75）。但实际拉取分块数据的目标主机由 token 响应里的 CAS 地址决定（见 §3.2）。
- **非 Python 工具的用法**：`hfd.sh`、`aria2`、`curl` 只是把主机名替换为 `hf-mirror.com`，路径规则与官方 Hub 完全一致：`/api/datasets/<id>`、`/api/datasets/<id>/tree/<rev>`、`/datasets/<id>/resolve/<rev>/<path>`（已核对：[hfd.sh](https://gist.github.com/padeoe/697678ab8e528b85a2a7bddafea1fa4f)）。

### 1.3 本机实测结果：Clash TUN 下镜像全部 308 回官方站

| 测试请求 | `hf-mirror.com` 响应 | `huggingface.co` 响应 |
|---|---|---|
| `GET /api/datasets/lerobot/pusht` | **308** → `https://huggingface.co/api/datasets/lerobot/pusht`（`server: Caddy`） | `200`，JSON 含 `sha`、`gated`、`siblings` |
| 同上，加 `--noproxy '*'` | **308**，同上（`remote_ip` 为 TUN 假地址 `2001:2::9`） | — |
| `HEAD /datasets/lerobot/pusht/resolve/main/meta/info.json` | **308** → `huggingface.co` 相同路径 | — |
| `HEAD /`（首页） | `200` | — |

实测中还观察到以下网络事实：

- **实际出口在日本**：访问 `https://www.cloudflare.com/cdn-cgi/trace` 返回 `loc=JP`，加不加 `--noproxy` 结果相同。虽然 Wi-Fi 的 IPv6 前缀是 `240c:`（本机位于国内），但流量已被 Clash TUN 接管并送往日本出口（已核对：实测）。
- **308 机制推论（未核对）**：推测镜像站对境外出口来源的请求统一 308 重定向回官方站（官方无公开文档说明）。无论原因如何，结论确定：**当前 Clash 规则下，设 `HF_ENDPOINT=https://hf-mirror.com` 实际仍经代理直连 `huggingface.co`**——虽能因自动跟随 308 下完，但完全没享受到镜像加速，反而白多一跳。
- **代理链路 TLS 不稳定**：本机经代理对 `huggingface.co` 发起的 10 次请求中，有 2 次报 `TLS connect error: unexpected eof`，重试后恢复（已核对：实测）。因此下载与列清单环节都必须配重试机制。
- **直连表现待实测**：受限于上述 308，本次无法实测国内直连镜像时 Xet 下载与 `git clone` 是否正常，留待网络调整后作为 M2 首项实测（见 §6 第 1 条）。

### 1.4 社区反馈的已知限制（均来自 `hfd.sh` gist 评论区，未核对）

- **429 限流（2025-10）**：作者解释系上游收紧频率限制，建议附带用户名与 token。
- **大仓库文件列表被截断（2025-10）**：作者确认是旧版 bug，后续版本改为跟随 `Link: rel="next"` 分页遍历 `tree`。
- **Xet 文件下载异常**：2025-12 有用户反馈 `cas-bridge.xethub.hf-mirror.com` 返回 `Invalid range header`；2026-01 有用户反馈部分 Xet URL 直接跳往 `xethub.hf.co`、未走镜像。

出处均为 [hfd.sh gist 评论区](https://gist.github.com/padeoe/697678ab8e528b85a2a7bddafea1fa4f)。

---

## 2. 四种下载方案横向对比

参与对比的三种现成手段为：**A** = `huggingface_hub`（`snapshot_download` / `hf_hub_download` / `hf download`，本机 `1.30.0`，最新 `2.3.0`）；**B** = `hfd.sh`（封装 `aria2c` 或 `wget`）；**C** = `git clone` + `git-lfs`。同时列出推荐方案 **D**（自写编排 + `aria2c` RPC，`curl` 兜底）作参照。

| 维度 | A：`huggingface_hub` | B：`hfd.sh` | C：`git` + `git-lfs` | D：自写编排 + `aria2c` RPC（推荐） |
|---|---|---|---|---|
| **断点续传** | **仅限同进程**：`http_get` 遇错/超时最多带 Range 续 5 次；**换进程不续**——临时文件命名为 `<etag>.<uuid8>.incomplete`，失败在 `finally` 里直接删除（自 `1.18` PR #4306 起如此）。已完成文件不重下；Xet 已无本地分块缓存（`HF_XET_CHUNK_CACHE_SIZE_BYTES` 失效） | 支持：`aria2c -c` 配 `.aria2` 控制文件（或 `wget -c`）；每次按清单比对本地大小，缺文件或大小不符才重下 | 未核对：`git-lfs` 大文件续传未查一手资料；`clone` 本身中断需重头来 | 支持：`aria2 -c` 配 `.aria2` 控制文件；兜底 `curl` 用 `-C -` |
| **并发控制** | `max_workers=8` 按文件并发；Xet 自适应 1–64 路 | `-j` 并发文件数（1–10，默认 5），`-x` 单文件连接数（1–10，默认 4） | `git-lfs` 有并发参数（未核对细节） | `max-concurrent-downloads` 与 `-x` / `-s` 完全可控 |
| **带宽限速** | **无内置限速参数**；Xet 仅能设固定并发（`HF_XET_FIXED_DOWNLOAD_CONCURRENCY`），非带宽上限 | 脚本未暴露限速参数 | 无直接限速选项（未核对） | `--max-overall-download-limit` 且支持运行中 `aria2.changeGlobalOption` 动态调；`curl` 用 `--limit-rate` |
| **进度汇报** | 只能传入 `tqdm_class` 汇总进父进度条；Xet 有网络/写盘两套字节计数；跨进程只能解析 stderr | 调 `aria2c` 时加了 `--quiet=true` 并把输出重定向至 `/dev/null`，平台拿不到逐字节进度 | 进度打在 stderr 上给人看，不适合程序解析 | `aria2.tellStatus` 直接返回 `completedLength`、`totalLength`、`downloadSpeed`、`status`；`getGlobalStat` 返回总速率 |
| **完整性校验** | 默认**只校验大小**（`Consistency check failed`），下完不算 sha256；`local_dir` 下本地有文件缺元数据时才算一次 sha256；完整校验需另跑 `hf cache verify --local-dir` | **只比对大小**，不算 sha256 | git 对象有 sha1，LFS 对象按 sha256 命名并校验（未核对细节） | `aria2` 原生支持 `checksum=sha-256=<lfs.oid>`（本机 `aria2c -v` 已核对含 sha-256）；非 LFS 小文件由 `hashlib` 算 git blob sha1 核对 `tree` 的 `oid` |
| **Xet 兼容** | 默认走 `hf_xet`（`2.x` x86_64 必装）；可用 `HF_HUB_DISABLE_XET=1` 退回普通 HTTP，但普通 HTTP 拒收 > 50 GB 单文件 | 未专门处理 Xet，走 `resolve` 普通 HTTP；社区有报 Xet URL 异常（§1.4） | 下载走 LFS bridge 向后兼容（官方说法）；上传需 `git-xet` | 走 `resolve` → `xet-bridge` 普通 HTTP，支持 Range（实测 206） |
| **gated 认证** | `token=` 或 `HF_TOKEN`，会随请求发往 `HF_ENDPOINT` 主机 | `--hf_username --hf_token` | 写入 git credential 或 URL | `aria2` 用 `--header="Authorization: Bearer …"`（跳转 CDN 时是否剥离该头**未核对**） |
| **取消后的残留** | 线程里停不下来；子进程 `hf download` 收 `SIGTERM` 会删临时文件，收 `SIGKILL` 留 `*.incomplete` 孤儿且下次不复用 | 强杀后 `.aria2` 与半截文件保留，下次接着下 | 遗留半个仓库与 `.git/lfs/tmp`（未核对） | `aria2.forceRemove` 或 `SIGTERM` 均保留控制文件供 `-c` 续传；被 `SIGKILL` 时控制文件按 `--auto-save-interval`（默认 60 秒，未核对手册默认值）落盘，最多损失一个周期 |
| **本机现状** | conda base 装有 `1.30.0` + `hf-xet` `1.6.0`，但**不是平台依赖** | 未安装，需另下脚本 | **`git-lfs` 未装**（0002 F10） | **`aria2c` `1.37` 与 `curl` `8.18` 均已就绪**（0002 F10） |

### 关键补充判断

- **为何直接排除 C（`git + git-lfs`）**：一方面它要**占两倍磁盘空间**（先下进 `.git/lfs/objects`，再检出到工作区），另一方面**无法按文件筛选**（[`_snapshot_download.py` docstring](https://github.com/huggingface/huggingface_hub/blob/v2.3.0/src/huggingface_hub/_snapshot_download.py) 也写明 "It is also not possible to filter which files to download when cloning a repository using git"）。面对 TB 级数据集，这两条直接一票否决。
- **B（`hfd.sh`）的思路可借鉴，但不能直接照搬**：先列清单、再生成 `aria2` 输入文件、按大小续跑的思路非常实用，可惜它屏蔽了进度输出、不做 sha256 校验，还依赖 `.hfd/last_download_command` 记录指纹。方案 D 本质上就是把这套思路搬进 worker，再补齐 RPC 进度与 sha256 校验。

### 本节出处

- **A**：本机 `file_download.py` 的 `http_get`（L326–L477）与 `_download_to_tmp_and_move`（L1930–L2003）；[v2.3.0 `file_download.py`](https://github.com/huggingface/huggingface_hub/blob/v2.3.0/src/huggingface_hub/file_download.py)（逻辑一致）；[PR #4306](https://github.com/huggingface/huggingface_hub/pull/4306)（"resuming a failed download is no longer possible"，随 `v1.18.0` 发布）；[下载指南](https://huggingface.co/docs/huggingface_hub/guides/download)（`local_dir` 的 `.cache/huggingface/`、`dry_run`、`allow_patterns`）；[环境变量文档](https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables)（`HF_HUB_DISABLE_XET`、chunk cache 已失效）；本机 `hf download --help` 与 `hf cache verify --help`（均已核对）。
- **B**：[hfd.sh gist](https://gist.github.com/padeoe/697678ab8e528b85a2a7bddafea1fa4f)，含调用命令 `aria2c --quiet=true … -x "$THREADS" -j "$CONCURRENT" -s "$THREADS" -k 1M -c -i "$fileslist_file" >/dev/null`（已核对）。
- **C**：[Using Xet Storage](https://huggingface.co/docs/hub/en/xet/using-xet-storage)（`git-xet` 与 LFS bridge 向后兼容）；`git-lfs` 自身行为未查一手资料。
- **D**：[aria2 手册](https://aria2.github.io/manual/en/html/aria2c.html)（`--checksum`、`--continue`、`--max-overall-download-limit`、`--enable-rpc`、`tellStatus`、`remove`/`forceRemove`、`changeGlobalOption`、`--save-session`）及本机 `aria2c -v`（已核对）。

---

## 3. `huggingface_hub` 版本现状与 Xet 后端影响

### 3.1 版本与依赖关系（已核对：PyPI JSON 接口，2026-10-28）

| 包名 | 最新版本 | 发布日期 | 本机现状 | 依赖备注 |
|---|---|---|---|---|
| `huggingface_hub` | **`2.3.0`** | 2026-10-23 | conda base `1.30.0`；`lerobot` 环境 `1.27.0` | `2.0.0` 发布于 2026-09-24 |
| `hf-xet` | **`1.7.1`** | 2026-10-28 | `1.6.0` | `huggingface_hub` `2.3.0` 在 x86_64 上**强制依赖** `hf-xet>=1.6.0,<2.0.0` |
| `lerobot` `0.6.1` | — | — | — | 要求 `huggingface-hub>=1.6.0,<2.0.0` |

**`2.0.0` 的三项破坏性变更**（已核对：[v2.0.0 发布说明](https://github.com/huggingface/huggingface_hub/releases/tag/v2.0.0)）：HTTP 栈由 `httpx` 换为 `httpx2`（异常类型随之变化）；默认改用操作系统证书库；彻底删除 1.x 所有已弃用 API（含 `huggingface-cli` 命令）。

> **版本隔离提示（推论，未核对）**：尽管平台运行时不依赖 `lerobot`（ADR 0003）、技术上不会冲突，但若平台引入 `huggingface_hub` `2.x`，开发机上的平台环境与 `lerobot` 环境将处于不同大版本。

### 3.2 Xet 后端对经镜像下载的影响

- **大文件已全面迁入 Xet**：实测 `lerobot/pusht` 和 `lerobot/aloha_mobile_cabinet` 的 `tree` 接口，所有 parquet 与 mp4 条目均带有 `xetHash`，同时保留了 `lfs.oid`（sha256）（已核对：实测）。官方文档亦明确声明 "the Hub is fully powered by the Xet storage backend"（已核对：[环境变量文档](https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables) `HF_HUB_ENABLE_HF_TRANSFER` 条目）。
- **普通 HTTP 依然畅通且支持 Range**：
  - `HEAD resolve/main/data/chunk-000/file-000.parquet` 返回 `302`，`location` 指向 `us.aws.cdn.hf.co/xet-bridge-us/...`，响应头同时携带 `x-linked-etag`（即 sha256）、`x-linked-size`、`x-xet-hash` 与 `Link`（含 `xet-read-token` 和 CAS 地址）。
  - 跟随 302 发送 `Range: bytes=0-99` 返回 **`206`** 与 `content-range: bytes 0-99/2265`（已核对：实测）。因此 `aria2` 和 `curl` 的多线程断点续传对 Xet 文件完全有效。
  - **续传 URL 提醒（推论）**：302 跳转得到的是带有效期的签名 CDN URL，因此每次续传都应从原始 `resolve` URL 重新发起，切勿持久化缓存 CDN URL。
- **`hf_xet` 经镜像的真实路径不明**：
  - `hf_xet` 先从 `{HF_ENDPOINT}/api/.../xet-read-token/<rev>` 领 token（§1.2），再向 token 返回的 CAS 地址请求重建信息，最后从预签名 URL 拉取 xorb 分块（已核对：[下载指南 Faster downloads 节](https://huggingface.co/docs/huggingface_hub/guides/download)）。
  - 分块是否真正走镜像，完全取决于镜像站是否改写 CAS 与预签名域名；从 gist 评论看表现不一且有报错（§1.4），**未能查实**。因此用 `huggingface_hub` 走镜像时应设 `HF_HUB_DISABLE_XET=1` 强制走普通 HTTP（代价是触发下一条的 50 GB 上限）。
- **50 GB 单文件上限**：`huggingface_hub` 走普通 HTTP 时，单文件超过 50 GB 会直接抛 `ValueError` 要求改用 `hf_xet`（已核对：本机 `constants.py` `MAX_HTTP_DOWNLOAD_SIZE = 50 * 1000 * 1000 * 1000`，`http_get` L370–L375）。但 `xet-bridge` 服务端本身对 > 50 GB 单文件作何响应**未核对**——考虑到智元 tar 分卷存在 53.5 GB 的单文件（brief 0005），M2 必须实测此类大文件仓库。
- **Xet 同样无法跨进程续传**：`hf_xet` 已取消本地分块缓存（`HF_XET_CHUNK_CACHE_SIZE_BYTES` 失效，见 [xet-core#715](https://github.com/huggingface/xet-core/issues/715)），叠加 `huggingface_hub` 的随机临时文件机制，半截大文件取消后只能重头下。PR #4306 声称的 "Xet-backed downloads recover most of the resume value through chunk dedup" 因本地缓存关闭大概率已不成立（推论，未核对）。

---

## 4. LeRobot v3.0 数据集在 Hub 上的文件布局

### 4.1 典型目录结构（格式细节见 [`LeRobot版本.md`](LeRobot版本.md) §1）

```text
<repo>/
├── .gitattributes, README.md                      # git 小文件
├── meta/info.json, meta/stats.json                # git 小文件（几 KB 到几十 KB）
├── meta/tasks.parquet                             # Xet
├── meta/episodes/chunk-000/file-000.parquet       # Xet，每条 episode 一行，含分片索引与起止时间
├── data/chunk-000/file-000.parquet ...            # Xet，默认每片 ≤ 100 MB
└── videos/<video_key>/chunk-000/file-000.mp4 ...  # Xet，每片 ≤ 200 MB（0.4.0–0.4.1 为 500 MB）
```

### 4.2 三个 Hub 样例实测（已核对：`tree` 与 `treesize` 接口）

| 数据集 | 文件总数 | 总大小 | 体积构成 |
|---|---|---|---|
| `lerobot/pusht` | 8 | 7.7 MB | 1 个 data 分片（0.67 MB）、1 个视频分片（6.9 MB）、meta 约 0.1 MB |
| `lerobot/aloha_mobile_cabinet` | 13 | 1.74 GB | data 9 MB；3 路相机各 2 个分片共 1.73 GB（**视频占 99%**）；meta 0.18 MB |
| `lerobot/droid_1.0.1` | — | 412 GB（`treesize`） | `meta/tasks.parquet` 1.5 MB，`info.json` 10.8 KB |

本机导航层中最大的 LeRobot 数据集是 `galaxea_open_world`（2.86 TB，见 brief 0002 F9）。M2 必须按「单作业几百 GB 到几 TB、连续跑数天」来设计（ADR 0005 举的例子就是「下载要跑三天」）。相比 v2.1 动辄数万个小文件，v3.0 **文件数少、单文件大（百 MB 级）**，续传粒度直接落在单文件上就已足够。

### 4.3 按需下载部分内容

- **筛选规则对齐**：`huggingface_hub` 的 `allow_patterns` / `ignore_patterns` 底层使用 `fnmatch.fnmatchcase`，区分大小写、`*` 可匹配 `/`、以 `/` 结尾的模式自动补 `*`（已核对：本机 `utils/_paths.py` L17、L135–L155）。自写编排直接沿用同一套 `fnmatch` 规则，即可与 `hf download --include` 行为完全一致。
- **`lerobot` 官方做法**（已核对：[`lerobot` `v0.6.1` `lerobot_dataset.py`](https://github.com/huggingface/lerobot/blob/v0.6.1/src/lerobot/datasets/lerobot_dataset.py) `_download`）：跳过视频时设 `ignore_patterns="videos/"`；只取部分 episode 时，先读 `meta/episodes` 反查所需分片路径填入 `allow_patterns`。
- **对平台的落地含义**：
  1. **先下 `meta/` 做轻量预览**：几 MB 即可立刻展示 episode 数、帧数、FPS、`robot_type` 与相机列表，用于用户确认和磁盘容量预检。
  2. **按需筛选剩余分片**：支持全量下载、排除某路相机（`ignore videos/<key>/`），或根据 `meta/episodes/*.parquet` 中的 `data/file_index` / `videos/<key>/file_index` 反查前 N 条 episode 对应的分片。
  3. **最小粒度仍是整片文件**：只下部分 episode 得到的是「完整元数据 + 残缺分片」，**不是一份完整的 v3.0 数据集**，入库时必须拒绝或单独标注为「部分下载」（见 §6 第 4 条）。

---

## 5. 推荐方案与作业编排设计

### 5.1 总体架构

> **下载作业 = 标准库薄编排 + `aria2c`（RPC 模式，worker 子进程）+ `curl` 单文件兜底。**

核心理由：完全满足 `brief/0001` 原话要求且工具均已就绪；彻底解决 `huggingface_hub` 换进程不续传、不符合 ADR 0005「续跑」语义的硬伤；进度、动态限速、优雅取消均由 `aria2` 原生接口兜住；遵循 `AGENTS.md` 规则 7「先用标准库与现有工具」，零新增 Python 依赖（模块注释中需写明不选 `huggingface_hub` 的依据，对应 §2、§3）。

### 5.2 六步执行流程

1. **解析并锁定 commit**：调用 `GET {endpoint}/api/datasets/<id>/revision/<rev>` 获取 `sha`，后续全部步骤绑定该 commit，防止下载中途上游更新造成新旧文件混杂；同时读取 `gated`、`private`、`disabled`——若为 gated 但未配 token，直接以「需要用户处理」失败，不启动下载（`sha` 与 `gated` 已实测于 `/api/datasets/lerobot/pusht`；`/revision/<rev>` 路径对应 `huggingface_hub` 的 `dataset_info(revision=…)`，未逐字实测）。
2. **分页列出文件清单**：请求 `GET {endpoint}/api/datasets/<id>/tree/<sha>?recursive=true&expand=false`，跟随 `Link: rel="next"` 翻页（与 `hfd.sh` 同理），逐条记录 `path`、`size`、`oid`（git blob sha1）和 `lfs.oid`（sha256），持久化到作业记录或暂存区清单文件，供续跑与校验复用。
3. **筛选与容量预检**：按 `fnmatch` 应用包含/排除规则，扣除暂存区里已校验完整的文件后计算剩余总量，对照目标存储根剩余空间（预留安全余量）并确认存储根在线（ADR 0005）。此步结果直接作为网页「预览」。
4. **调度 `aria2c` 下载与 `curl` 兜底**：
   - worker 启动受进程组管控的 `aria2c` 子进程（沿用 M0 第 8 张的外部进程规则）：`aria2c --enable-rpc --rpc-listen-all=false --rpc-secret=<随机> --continue=true --file-allocation=none --auto-file-renaming=false --max-tries=… --retry-wait=…`。
   - 通过 `aria2.addUri` 逐文件投递 `{endpoint}/datasets/<id>/resolve/<sha>/<path>`，附带 `dir`、`out` 与 `checksum=sha-256=<lfs.oid>`（仅 LFS/Xet 文件携带）。
   - 若单文件在 `aria2` 中连续失败，仅对该文件回退至 `curl -L -C - --retry N --retry-all-errors -o <file>` 兜底。
5. **完整性校验**：`aria2` 下载的大文件由其自动校验 sha256；`curl` 兜底文件及非 LFS 小文件由 worker 用 `hashlib` 核验 sha256 或 git blob sha1 并核对大小。校验不通过则删文件重下一次，仍失败记入失败条目。
6. **检查并入库**：全量校验通过后执行 ADR 0008 入库检查（对 LeRobot v3.0 做四层检查），在同一文件系统内原子改名迁入平台区，随后在导航层写锁下创建入口并写入 `来源.json`（数据来源 = 开源下载，记录 `repo_id`、commit `sha`、`endpoint` 与筛选规则）。具体细节由 G-07 定稿。

### 5.3 运行控制机制

- **进度汇报**：
  - worker 每秒轮询 `aria2.tellActive` / `tellStatus` 与 `getGlobalStat`，按 M0 节流规则入库；进度 = `(已完成文件字节 + 进行中文件 completedLength) / 清单总字节`，速度取 `downloadSpeed`。
  - 作业阶段依次为：解析 → 列清单 → 预检 → 下载 → 校验 → 入库检查 → 入库；计数涵盖文件总数、已完成、失败、跳过（已存在且校验通过），最终结果按 ADR 0004 由计数自动判定（存在失败条目即「部分成功」）。
- **优雅取消**：先调 `aria2.forceRemove` 清任务并 `aria2.shutdown`，再按 M0 规则向进程组发 `SIGTERM`，10 秒后未退再发 `SIGKILL`。按 ADR 0005 要求，暂存区内的半截文件与 `.aria2` 控制文件一律**保留**，供下次重提接着下。
- **限速与动态调整**：作业参数含全局限速（默认不限），启动时传 `--max-overall-download-limit`；运行中支持 `aria2.changeGlobalOption` 热更新而无需重启（网页是否开放入口由 G-07 定）；`curl` 兜底复用同一速率传 `--limit-rate`。
- **三层失败重试**：第一层由 `aria2` 的 `--max-tries` / `--retry-wait` 吸收 TLS 偶发断连、429 与 5xx（遇 429 须退避，避免被镜像按 IP 限流，见 §1.4）；第二层单文件降级 `curl` 兜底；第三层整作业断电/升级中断后走「续跑」，重跑流程自动跳过已校验完整文件、用 `-c` 接续半截文件。
- **暂存区设计**：建在目标存储根（NAS 平台区）内确保入库为同文件系统原子改名；目录直接按仓库路径平铺，不套用 `huggingface_hub` 的 blobs + 软链接缓存结构；**目录名须按「数据集 + commit」命名而非作业编号**，否则取消重提无法续跑（见 §6 第 3 条）。
- **显式代理与端点探测**：`endpoint` 与代理设置全部写入作业参数和日志，显式传给 `aria2`（`--all-proxy` / `--no-proxy`），绝不盲从 systemd 继承的环境变量。作业开始前执行一次探测（`HEAD {endpoint}/` + 一次 API 请求）：一旦镜像返回 308 指向 `huggingface.co`，立即在日志和网页醒目提示「当前网络下镜像不生效，实际直连官方站」——该探测同时可复用作需求 (2) 的网络检查。

### 5.4 依赖清单与备选方案

- **Python 依赖（零新增）**：HTTP 与 `aria2` JSON-RPC 均使用标准库 `urllib.request`，搭配 `json`、`hashlib`、`fnmatch`、`subprocess`。虽然本机 `no_proxy` 已含 `127.0.0.1`，但保险起见 RPC 客户端应显式使用无代理 opener。
- **系统工具**：`aria2c` `1.37`（当前位于 conda `bin` 而非系统包）与 `curl` `8.18`。M2 运维手册须写明两者路径配置方式与最低版本要求。
- **备选方案（不推荐，仅作「先用现成的」评估对照）**：仅用 `huggingface_hub` 负责「列清单 + 鉴权」。优点是省掉分页和 token 处理；代价是把 `httpx2` 和 `hf-xet` 两个重依赖拉进平台，换来的却只是几十行代码。若负责人更看重少写代码，需另走依赖审批。

### 5.5 风险与应对矩阵

| 风险项 | 潜在后果 | 应对策略 |
|---|---|---|
| 当前网络下镜像不生效（308 回官方站） | 速度与稳定性全靠代理；与需求 (2)「关 VPN 再下」矛盾 | 作业前主动探测并阻断/提示；由负责人定夺网络方式（见 §6 第 1 条及文末决定） |
| 镜像限流（429）、抖动或停服 | 长耗时下载中途中断 | 端点可配置，支持切回官方站重提；`aria2` 重试带退避等待 |
| gated 仓库 token 发给第三方镜像 | token 存在泄露风险 | gated 仓库默认强制走官方站，或仅使用专用只读 token（§6 第 2 条） |
| 经代理访问 Hub 偶发 TLS 握手失败（实测 10 次中 2 次） | 列清单阶段也可能报错退出 | 列清单 API 请求同样加退避重试，不只给下载加重试 |
| 单文件超过 50 GB | `huggingface_hub` 普通 HTTP 路径直接拒绝；`xet-bridge` 行为不明 | M2 选取超大文件仓库实测（如智元 53.5 GB tar 分卷） |
| CDN 签名 URL 过期 | 长时间断点续传触发 403 | 续传始终从 `resolve` URL 起步，让 `aria2` 重新跟随 302 |
| 只下载部分分片 | 产出非完整 v3.0 数据集 | 单独定义部分下载入库规则（§6 第 4 条） |
| `aria2` 被 `SIGKILL` 时控制文件未及时落盘 | 最多重下一个自动保存周期的进度 | 取消一律先走 RPC 优雅关闭，再发信号 |
| 下载期间上游仓库推送新提交 | 新旧版本文件混拼导致数据损坏 | 第 1 步即解析并锁定 commit `sha`（§5.2） |
| `aria2 --header` 携带 token 跳转 CDN 时是否剥离（未核对） | token 可能泄露至第三方 CDN | M2 实测验证；必要时由 worker 先解析 302 再交 CDN URL 给 `aria2`（需处理签名过期） |

---

## 6. 留给 M2 开图时负责人拍板的五个问题

1. **`hf-mirror` 走国内直连，还是直接走官方站？**
   - 现状：Clash 将镜像流量送往日本出口导致 308 回官方站（§1.3）。
   - 建议：在 Clash 中为 `hf-mirror.com` 配置 DIRECT 规则并实测国内直连下 Xet `resolve` 是否正常；若不正常，默认端点改为 `huggingface.co` 走代理，镜像作可选；网络检查同步调整为「展示当前端点实际路由」。
2. **gated 数据集的 token 如何托管、交给谁？**
   - 建议：平台仅在状态目录保存单个只读 fine-grained token（不入库、不打日志），且 gated 仓库默认强制走官方站，不经第三方镜像。
3. **暂存目录如何命名、保留多久？**
   - 矛盾：ADR 0008 规定 `暂存/<作业编号>/` 且失败/中断仅留 7 天，与 ADR 0005「取消后重提接着下」（尤其是已下数百 GB 的场景）冲突。
   - 建议：下载暂存目录改为 `暂存/下载/<repo_id>@<commit 前 12 位>/` 以便重提复用；保留策略按「距上次活跃时间」统计且仅支持人工清理，不自动删除。
4. **是否允许部分下载？部分下载的产物能否入库？**
   - 建议：允许「不要视频」或「排除某路相机」，按完整数据集变体入库并在 `来源.json` 记录筛选规则；「仅下部分 episode」v1 暂不做；`meta/` 预览一律先做。
5. **默认并发与限速怎么定？运行中能否动态调速？**
   - 建议：同类型作业并发上限沿用 ADR 0005 默认值 1；单作业内 `aria2` 设为 4 文件并发 × 4 连接/文件（略保守于 `hfd.sh` 默认值，降低触发限流概率）；全局限速默认不限、可配参数；把「运行中调整限速」纳入 M2（`aria2` 原生支持、成本低，对跑好几天的任务很实用）。

---

## 附录：本次实测请求清单

| 目标主机 | 请求次数 | 具体内容 |
|---|---|---|
| `hf-mirror.com` | 4 | `GET /api/datasets/lerobot/pusht`（走代理、加 `--noproxy` 各 1 次）、`HEAD …/resolve/main/meta/info.json`、`HEAD /` |
| `huggingface.co` | 10 | `api/datasets/lerobot/pusht` 及其 `tree`、`resolve meta/info.json`（TLS 失败）、`HEAD resolve data/…parquet`、`aloha_mobile_cabinet` 的 `tree`、`droid_1.0.1` 的 `treesize`（TLS 失败 1 次后重试成功）与 `tree/main/meta`、`resolve meta/tasks.parquet` 带 `Range: 0-99`（跟随至 `xet-bridge` 返回 `206`） |
| `pypi.org` | 4 | 查询 `huggingface_hub`、`hf-xet` 最新版本，以及 `huggingface_hub` `2.3.0` 和 `lerobot` `0.6.1` 的依赖声明 |
| `cloudflare.com` | 2 | `cdn-cgi/trace` 查看出口位置（走代理、加 `--noproxy` 各 1 次） |

本机只读检查项：`/home/shawn/miniconda3/lib/python3.14/site-packages/huggingface_hub/`（`1.30.0`）、`aria2c -v`、`hf download --help`、`hf cache verify --help`、`env` 代理变量、`ip -br addr`、`ip route`。

---

## 负责人决定（2026-10-28）

- **针对 §6 第 1 条**：负责人明确拍板——**「不走代理，只走镜像站」**。M2 下载只使用 `hf-mirror.com`，不经代理访问 `huggingface.co`。
  - **M2 落地要求**：作业开始前必须先做探测（见 §5.3）。一旦镜像返回 308 指向 `huggingface.co`（说明流量仍走境外出口），作业立即以「网络不满足：镜像不生效」失败并给出操作提示（关闭 VPN，或让 `hf-mirror.com` 走直连），**严禁跟随 308 改从官方站下载**。
  - **代理隔离**：下载子进程不设代理环境变量（显式清除 `HTTPS_PROXY` 等）；鉴于 Clash TUN 开启时清变量仍会被接管，必须依靠上述探测兜底。
  - **边界**：Clash 规则由负责人自行管理，平台与执行线均不修改。
- **负责人补充（2026-10-28）**：「到时我会把梯子关掉，确保走镜像的。」下载时由负责人手动关掉梯子，平台继续保留作业前探测作为兜底保障。
