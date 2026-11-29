import { Fragment, ReactNode } from "react";

interface MarkdownContentProps {
  content: string;
  streaming?: boolean;
}

function isSafeHttpUrl(raw: string): boolean {
  return /^https?:\/\/[^\s]+$/i.test(raw.trim());
}

function renderInline(text: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  const pattern = /(\*\*[^*\n]+?\*\*|\*[^*\n]+?\*|`[^`\n]+?`|\[[^\]\n]+?\]\((?:[^()\s]+|\([^()\s]*\))+?\))/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let key = 0;

  while ((match = pattern.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    const token = match[0];
    if (token.startsWith("**") && token.endsWith("**")) {
      nodes.push(<strong key={`b-${key++}`}>{renderInline(token.slice(2, -2))}</strong>);
    } else if (token.startsWith("*") && token.endsWith("*")) {
      nodes.push(<em key={`i-${key++}`}>{renderInline(token.slice(1, -1))}</em>);
    } else if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push(<code key={`c-${key++}`}>{token.slice(1, -1)}</code>);
    } else if (token.startsWith("[")) {
      const sep = token.indexOf("](");
      const label = token.slice(1, sep);
      const url = token.slice(sep + 2, -1);
      if (isSafeHttpUrl(url)) {
        nodes.push(
          <a key={`a-${key++}`} href={url} target="_blank" rel="noreferrer">
            {label}
          </a>,
        );
      } else {
        nodes.push(label);
      }
    }
    lastIndex = match.index + token.length;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

function renderLinesWithBreaks(lines: string[], tailCursor = false): ReactNode {
  return (
    <>
      {lines.map((line, index) => (
        <Fragment key={index}>
          {index > 0 ? <br /> : null}
          {renderInline(line)}
        </Fragment>
      ))}
      {tailCursor ? <span className="stream-cursor" aria-hidden="true" /> : null}
    </>
  );
}

type Block =
  | { type: "heading"; level: number; text: string }
  | { type: "paragraph"; lines: string[] }
  | { type: "ul"; items: string[] }
  | { type: "ol"; items: string[] }
  | { type: "quote"; lines: string[] }
  | { type: "code"; lang: string; code: string }
  | { type: "hr" };

function parseMarkdownBlocks(content: string): Block[] {
  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const blocks: Block[] = [];
  let index = 0;

  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      index += 1;
      continue;
    }

    const fence = line.match(/^```([\w-]*)\s*$/);
    if (fence) {
      const codeLines: string[] = [];
      index += 1;
      while (index < lines.length && !/^```\s*$/.test(lines[index])) {
        codeLines.push(lines[index]);
        index += 1;
      }
      if (index < lines.length) index += 1;
      blocks.push({ type: "code", lang: fence[1], code: codeLines.join("\n") });
      continue;
    }

    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      blocks.push({ type: "heading", level: heading[1].length, text: heading[2].trim() });
      index += 1;
      continue;
    }

    if (/^(?:-{3,}|\*{3,})\s*$/.test(line)) {
      blocks.push({ type: "hr" });
      index += 1;
      continue;
    }

    if (/^\s*>\s?/.test(line)) {
      const quoteLines: string[] = [];
      while (index < lines.length && /^\s*>\s?/.test(lines[index])) {
        quoteLines.push(lines[index].replace(/^\s*>\s?/, ""));
        index += 1;
      }
      blocks.push({ type: "quote", lines: quoteLines });
      continue;
    }

    if (/^\s*[-*]\s+/.test(line)) {
      const items: string[] = [];
      while (index < lines.length && /^\s*[-*]\s+/.test(lines[index])) {
        items.push(lines[index].replace(/^\s*[-*]\s+/, ""));
        index += 1;
      }
      blocks.push({ type: "ul", items });
      continue;
    }

    if (/^\s*\d+\.\s+/.test(line)) {
      const items: string[] = [];
      while (index < lines.length && /^\s*\d+\.\s+/.test(lines[index])) {
        items.push(lines[index].replace(/^\s*\d+\.\s+/, ""));
        index += 1;
      }
      blocks.push({ type: "ol", items });
      continue;
    }

    const paragraphLines: string[] = [];
    while (
      index < lines.length &&
      lines[index].trim() &&
      !/^```/.test(lines[index]) &&
      !/^#{1,4}\s+/.test(lines[index]) &&
      !/^(?:-{3,}|\*{3,})\s*$/.test(lines[index]) &&
      !/^\s*>\s?/.test(lines[index]) &&
      !/^\s*[-*]\s+/.test(lines[index]) &&
      !/^\s*\d+\.\s+/.test(lines[index])
    ) {
      paragraphLines.push(lines[index]);
      index += 1;
    }
    if (paragraphLines.length) {
      blocks.push({ type: "paragraph", lines: paragraphLines });
    }
  }

  return blocks;
}

export function MarkdownContent({ content, streaming = false }: MarkdownContentProps) {
  const blocks = parseMarkdownBlocks(content);
  const lastIndex = blocks.length - 1;

  return (
    <div className="markdown-body">
      {blocks.map((block, index) => {
        const isLast = streaming && index === lastIndex;
        if (block.type === "heading") {
          const Tag = block.level <= 2 ? "h3" : block.level === 3 ? "h4" : "h5";
          return (
            <Tag key={index}>
              {renderInline(block.text)}
              {isLast ? <span className="stream-cursor" aria-hidden="true" /> : null}
            </Tag>
          );
        }
        if (block.type === "hr") {
          return <hr key={index} />;
        }
        if (block.type === "code") {
          return (
            <pre key={index} data-lang={block.lang || undefined}>
              <code>{block.code}</code>
            </pre>
          );
        }
        if (block.type === "quote") {
          return <blockquote key={index}>{renderLinesWithBreaks(block.lines, isLast)}</blockquote>;
        }
        if (block.type === "ul") {
          return (
            <ul key={index}>
              {block.items.map((item, itemIndex) => (
                <li key={itemIndex}>
                  {renderInline(item)}
                  {isLast && itemIndex === block.items.length - 1 ? (
                    <span className="stream-cursor" aria-hidden="true" />
                  ) : null}
                </li>
              ))}
            </ul>
          );
        }
        if (block.type === "ol") {
          return (
            <ol key={index}>
              {block.items.map((item, itemIndex) => (
                <li key={itemIndex}>
                  {renderInline(item)}
                  {isLast && itemIndex === block.items.length - 1 ? (
                    <span className="stream-cursor" aria-hidden="true" />
                  ) : null}
                </li>
              ))}
            </ol>
          );
        }
        return <p key={index}>{renderLinesWithBreaks(block.lines, isLast)}</p>;
      })}
    </div>
  );
}
