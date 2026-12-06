# Issue tracker：本地 Markdown

> **存储位置**：本仓库的工单与 spec 全部以本地 Markdown 文件存放在 `.scratch/` 下。
>
> **命名真源**：里程碑、开图等目录命名规则一律以 `docs/README.md` 为准。

## 约定

- **功能 / 里程碑目录**：每个功能或里程碑独立一个目录，路径为 `.scratch/<feature-slug>/`。
- **规格文档（spec）**：存放于 `.scratch/<feature-slug>/spec.md`。
- **实现工单**：一张工单对应一个文件，路径为 `.scratch/<feature-slug>/issues/<NN>-<slug>.md`，序号从 `01` 开始。
- **状态字段**：triage 与流转状态写在工单顶部附近的 `Status:` 行（允许取值见 `triage-labels.md`）。
- **过程记录**：评论、派工与评审记录统一追加在文件末尾的 `## Comments` 标题下。

---

## 当 skill 说 `publish to the issue tracker`

在 `.scratch/<feature-slug>/` 下新建对应文件（若目录尚不存在则先创建目录）。

---

## 当 skill 说 `fetch the relevant ticket`

直接读取对应路径的工单文件；用户通常会直接给出文件路径或工单编号。

---

## Wayfinding 操作

供 `/wayfinder` 走图使用：一张 **map** 对应一个文件，每张决策工单对应一个 **child** 文件。

- **Map**：`.scratch/<effort>/map.md`，正文固定分为 `Notes`、`Decisions-so-far`、`Fog` 三部分。
- **Child ticket**：`.scratch/<effort>/issues/NN-<slug>.md`，序号从 `01` 开始，正文写待解决的问题。
  - `Type:` 行记录工单类型，取值为 `research` / `prototype` / `grilling` / `task`。
  - `Status:` 行记录状态，取值为 `open` / `claimed` / `resolved`（新建时默认 `open`）。
- **Blocking**：在工单顶部附近写 `Blocked by: NN, NN`。所列前置工单全部变为 `resolved` 后，当前工单自动解除阻塞。
- **Frontier**：扫描 `.scratch/<effort>/issues/`，筛选出未关闭、未阻塞且未认领的工单，按编号最小者优先。
- **Claim**：开工前先把 `Status:` 改为 `claimed` 并保存。
- **Resolve**：在工单末尾的 `## Answer` 标题下追加结论，将 `Status:` 改为 `resolved`，并在 `map.md` 的 `Decisions-so-far` 中追加一条上下文指针（核心要点 + 链接）。
