// 工具 README Markdown 按需渲染组件：仅在用户打开说明抽屉后加载 react-markdown 与 remark-gfm，
// 避免将约 166 kB 的 Markdown AST 库打包进工具列表首屏。
import type { ReactElement } from "react";
import { Flex, Typography } from "antd";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

/** 工具 README 渲染参数。 */
export interface ToolReadmeMarkdownProps {
  /** 服务端返回的原始 UTF-8 Markdown 文本。 */
  readonly content: string;
}

/**
 * 按 GFM 规则安全渲染工具 README，忽略原始 HTML。
 * @param props - 包含 README 原文的属性。
 * @returns Ant Design 排版包裹的 Markdown 视图。
 * @throws 无。
 * @sideEffects 无。
 * @timeSemantics 同步渲染，无等待。
 */
export default function ToolReadmeMarkdown({ content }: ToolReadmeMarkdownProps): ReactElement {
  return (
    <Typography className="tools-readme">
      <ReactMarkdown
        skipHtml
        remarkPlugins={[remarkGfm]}
        components={{
          h1: ({ children }) => <Typography.Title level={1}>{children}</Typography.Title>,
          h2: ({ children }) => <Typography.Title level={2}>{children}</Typography.Title>,
          h3: ({ children }) => <Typography.Title level={3}>{children}</Typography.Title>,
          h4: ({ children }) => <Typography.Title level={4}>{children}</Typography.Title>,
          h5: ({ children }) => <Typography.Title level={5}>{children}</Typography.Title>,
          a: ({ href, children }) => (
            <Typography.Link href={href} target="_blank" rel="noreferrer">
              {children}
            </Typography.Link>
          ),
          table: ({ children }) => (
            <Flex className="tools-readme-table-scroll">
              <table className="tools-readme-table">{children}</table>
            </Flex>
          ),
          pre: ({ children }) => <pre className="tools-readme-code">{children}</pre>,
        }}
      >
        {content}
      </ReactMarkdown>
    </Typography>
  );
}
