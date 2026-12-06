# robot-data-platform 协作总则

本仓库是机器人数据管理平台（VGX-DataCenter），本文件是 **Codex 与 Claude 共用的唯一规则来源**。

---

## 开工前先读

- **任何任务**：先读 [`docs/README.md`](docs/README.md)，弄清文档存放在哪里、谁能改什么。
- **规划、设计或拿不准需求时**：读 [`docs/brief/`](docs/brief/)。
  - `0001` 是原始需求与约束；
  - `0002` 是初始环境事实（后续的 `000N-环境事实更新-*` 用于更正和补充，冲突时以较新的为准）；
  - `0003` 是早期已批准的开图方案。
- **实现某张工单时**：先读工单本身，再读它引用的 `spec`、ADR、手册以及 [`GLOSSARY.md`](GLOSSARY.md) 中的术语定义。
- **写代码或评审代码时**：读 [`docs/standards/CODING_STANDARDS.md`](docs/standards/CODING_STANDARDS.md)。

---

## 硬性规则

1. **真实数据只读，绝不乱写。**
   - Agent 对 `/mnt/dataset1`、`/mnt/dataset2` 以及 NAS 上的数据一律只读。
   - 平台运行时，只有 `worker` 能写存储根，而且只能写入登记为「可写」的动态存储根（例如 NAS 平台区与可写权重根，并受 ADR 0014 用户级 ACL 约束）；只新建产物，已经入库的数据不再修改（见 ADR 0006、ADR 0014）。
   - `/mnt/datasets` 导航层只能通过平台提供的受控接口修改。
   - 测试一律使用临时目录或 `tests/` 里的假导航层，严禁触碰真实路径。

2. **不参考旧项目。**
   - 不读取、不复用 `~/桌面/data_check` 和 `~/桌面/Data_Collection_System-main`。

3. **严格遵守文件归属。**
   - **Codex** 只修改 `src/` 和 `tests/`。
   - 以下属于**受保护文件**，只有在工单明确放行时才能改动：
     - 根目录与脚本：`pyproject.toml`、`uv.lock`、`Makefile`、`scripts/`、`.githooks/`；
     - 前端工程配置：`src/web/` 下的 `package.json`、`pnpm-lock.yaml`、`tsconfig*.json`、`eslint.config.*`、`vite.config.*` 以及 Prettier 配置。
   - `.scratch/`、`docs/`、`GLOSSARY.md`、`AGENTS.md`、`CLAUDE.md` 只由 **Claude** 修改。

4. **接口契约清晰、文档精简务实（2026-12-03 负责人授权松绑）。**
   - 保留 `basedpyright strict`、TypeScript `strictTypeChecked` 与 `import-linter` 核心架构边界。
   - 取消机械的「两步 `NotImplementedError` 骨架」和全量六段式 docstring / TSDoc 强制门禁。
   - 公开接口和复杂的有副作用函数，用简洁的中文写明职责、关键约束、单位/时区及副作用即可，不要为了填满模板而写「无」。
   - 函数级文档直接写在代码的 docstring 或注释里，不另建 Markdown。

5. **写有价值的中文注释。**
   - 注释和 docstring 统一用中文书写，代码标识符、规则码和第三方库名保留英文。
   - 注释重点解释「为什么」，而不是复述代码字面意思。以下六处必须写清：
     - 模块的职责和边界；
     - 不直观的业务或边界判断；
     - 常量与阈值的含义、单位和出处；
     - 不能调换的顺序约束；
     - 权宜做法，以及它在什么条件下可以移除；
     - 每个测试验证的是哪一条契约行为。

6. **按规范走检查链。**
   - `make check` 是唯一的全量检查入口。
   - 开发过程中只跑增量检查（静态检查全跑，后端用 `pytest-testmon`、前端用 Vitest related 只跑受影响的测试）：
     ```bash
     make check-changed WEB_CHANGED="<相对 src/web 的改动文件>"
     ```
   - **交付前只跑一次** `make check` 到全绿，不要每改一小步就反复跑全量。
   - 提交必须经过 `.githooks/pre-commit`，禁止加 `--no-verify`。
   - 规则豁免注释只能针对单条规则，并且必须写明理由。

7. **先用现成的；新增依赖须经负责人批准。**
   - 实现新功能前，按优先级寻找现成方案：**标准库 → 已批准依赖 → 成熟的第三方库（走依赖申请）→ 最后才自己造轮子**。如果决定自己写，必须在模块注释里说明为什么不用现成的；Claude 评审时会把这一条列为必查项。
   - 需要引入新依赖时，先停下来写一份依赖申请，写明**包名、版本、用途**，以及**为什么标准库和现有依赖不够用**。由 Claude 核实，负责人批准后由 Claude 安装。

8. **移除工具与离线包的硬编码指纹准入锁，只记录、不阻断（ADR 0012）。**
   - 禁止在仓库中硬编码外部工具程序/源码树、Python/LeRobot 环境或离线安装包的 SHA-256 或字节数作为执行/安装准入锁；不得因「指纹不符」拒绝运行独立工具或安装本地离线包。
   - 需要溯源时，在运行或安装阶段自动采集实际版本、Git 提交号或实际 SHA-256 写入日志与血缘——**只记录、不阻断**。
   - 导航层写锁、路径与新增分配检查、实际前像日志及失败回滚照常保留；不恢复逐文件预览指纹门禁或历史摘要索引检测。
   - 大小同步继续用 `scan_id` 防止旧结果覆盖；网络下载与 SSH 传输的防损坏校验、账号会话令牌哈希照常保留。

---

## 协作约定索引

| 主题 | 说明 | 参考文档 |
|---|---|---|
| **工单系统（Issue tracker）** | 工单以 Markdown 文件保存在 `.scratch/` 下（本地 tracker） | [`docs/agents/issue-tracker.md`](docs/agents/issue-tracker.md) |
| **状态标签（Triage labels）** | 使用默认五个 triage 角色，标签名与角色名一致，写在工单的 `Status:` 行 | [`docs/agents/triage-labels.md`](docs/agents/triage-labels.md) |
| **领域文档（Domain docs）** | 单上下文模式：根目录 [`GLOSSARY.md`](GLOSSARY.md) + [`docs/adr/`](docs/adr/) | [`docs/agents/domain.md`](docs/agents/domain.md) |
