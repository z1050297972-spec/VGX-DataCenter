# 样式方案：antd 加 CSS 变量，不引入 Tailwind

Status: accepted（2026-11-01，负责人："可以使用工程框架，比如tailwind，但是我不太懂这个东西，需要你来把控"，委托 Claude 决定）

前端的组件继续用 antd（ADR 0002），外观统一由 `src/web/src/shell.css` 里的 `--rdp-*` 设计变量控制，再由这些变量覆盖 antd 自己的 `--ant-*` CSS 变量。每个模块的样式放在自己目录下的 CSS 文件里。写法规则见 `CODING_STANDARDS.md` 10.1 节，机检以后接 stylelint（依赖待批）。不引入 Tailwind。

## 考虑过的方案

- **Tailwind CSS**：放弃，原因有四条。
  1. Tailwind 的写法是在每个 JSX 元素的 `className` 上堆工具类，用上它就要改遍所有 tsx。负责人要求这次只改样式、不碰功能代码，而且其他线正在改同一批 tsx。
  2. 平台的界面大部分是 antd 组件（表格、表单、弹窗），这些组件内部的 DOM 不归我们写，工具类贴不上去，最后还是要写 CSS 覆盖 antd，等于维护两套样式体系。
  3. Tailwind 的全局重置（preflight）会和 antd 的基础样式互相打架，需要额外配置来隔离。
  4. 需要新的构建依赖和 `vite.config.ts` 插件，两者都是受保护文件。
- **CSS Modules / CSS-in-JS**：同样要改 tsx 的 import 和 className，收益是类名不冲突。现在的类名有模块前缀（10.10），冲突的风险很小，不值得为此改代码。
- **ConfigProvider 主题 token**：这是 antd 官方的换肤方式，派生色由 antd 自动算。缺点是要改 `mountWeb.tsx`。这次先用 CSS 变量覆盖；如果派生色覆盖得不齐，再开票改用 ConfigProvider，`--rdp-*` 变量保留不变。

## 后果

- 换肤、深色模式、降级开关都集中在 `shell.css` 一个文件里，开发者在浏览器开发者工具里改变量就能实时看效果，不需要重新构建。
- antd 升级可能改 `--ant-*` 变量名。升级 antd 时，要检查 `shell.css` 里覆盖的变量是否还存在。
- 内联 style 还有存量 24 处，等其他线合并后由 ui-style 第 02 张清理（`.scratch/ui-style/followups.md`）。
- 2026-11-02 补充：负责人确认"使用开源的组件库，不要自己写组件了"，并选定布局 V3，质感参考 shadcn/ui。结论仍然是只用 antd，不引入新组件库，页面结构用 antd 布局组件搭（CODING_STANDARDS 10.14、10.15）。也比较过 shadcn/ui、Radix Themes、HeroUI、Mantine、Carbon、Semi、Arco：观感上 shadcn 和 Radix 最好，但换库要重写全部 tsx、大面积改测试，和"功能代码不动"冲突。等哪天前端大改版再评估。
- 2026-12-05 同步：ui-style 01–09 已全部落地并接入 stylelint 机检；当前浅色采用「暖色有机」视觉层（顶部毛玻璃 `VGX / DATA` + 底部珊瑚红悬浮胶囊主菜单），深浅色继续统一通过 `shell.css` 重定义 `--rdp-*` 实时跟随系统外观；简单一次性尺寸/对齐允许轻量内联 `style`（见 `CODING_STANDARDS.md` 10.9）。
