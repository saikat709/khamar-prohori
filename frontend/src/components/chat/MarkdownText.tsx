"use client";

import React from "react";

interface MarkdownTextProps {
  content: string;
  isUser?: boolean;
}

const INLINE_TOKEN_RE =
  /(\*\*[^*]+\*\*|__[^_]+__|\*[^*\n]+\*|_[^_\n]+_|`[^`\n]+`|\[[^\]]+\]\([^)]+\))/g;

function isSafeUrl(url: string): boolean {
  const trimmed = url.trim();
  return (
    trimmed.startsWith("https://") ||
    trimmed.startsWith("http://") ||
    trimmed.startsWith("/")
  );
}

function renderInline(text: string, isUser: boolean): React.ReactNode[] {
  const parts = text.split(INLINE_TOKEN_RE);
  return parts.map((part, idx) => {
    if (!part) return null;

    if (
      (part.startsWith("**") && part.endsWith("**")) ||
      (part.startsWith("__") && part.endsWith("__"))
    ) {
      return (
        <strong key={idx} className="font-semibold">
          {renderInline(part.slice(2, -2), isUser)}
        </strong>
      );
    }

    if (
      (part.startsWith("*") && part.endsWith("*") && part.length > 2) ||
      (part.startsWith("_") && part.endsWith("_") && part.length > 2)
    ) {
      return (
        <em key={idx} className="italic">
          {renderInline(part.slice(1, -1), isUser)}
        </em>
      );
    }

    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) {
      return (
        <code
          key={idx}
          className={
            isUser
              ? "rounded bg-white/20 px-1 py-0.5 font-mono text-[12px]"
              : "rounded bg-surface-2 px-1 py-0.5 font-mono text-[12px] text-brand-strong dark:text-brand-soft"
          }
        >
          {part.slice(1, -1)}
        </code>
      );
    }

    if (part.startsWith("[")) {
      const match = part.match(/^\[([^\]]+)\]\(([^)]+)\)$/);
      if (match && isSafeUrl(match[2])) {
        return (
          <a
            key={idx}
            href={match[2].trim()}
            target="_blank"
            rel="noopener noreferrer"
            className={
              isUser
                ? "underline decoration-white/70 hover:decoration-white"
                : "text-brand underline hover:text-brand-strong"
            }
          >
            {match[1]}
          </a>
        );
      }
    }

    return <React.Fragment key={idx}>{part}</React.Fragment>;
  });
}

export function MarkdownText({ content, isUser = false }: MarkdownTextProps) {
  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const blocks: React.ReactNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    // Fenced code block
    if (trimmed.startsWith("```")) {
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      i += 1; // skip closing ```
      blocks.push(
        <pre
          key={blocks.length}
          className={
            isUser
              ? "overflow-x-auto rounded-lg bg-black/20 p-2 font-mono text-[12px]"
              : "overflow-x-auto rounded-lg border border-line bg-surface-2 p-2 font-mono text-[12px] text-ink"
          }
        >
          <code>{codeLines.join("\n")}</code>
        </pre>
      );
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      blocks.push(<hr key={blocks.length} className="my-1 border-line/60" />);
      i += 1;
      continue;
    }

    // Headings (# to ####)
    const headingMatch = line.match(/^\s{0,3}(#{1,4})\s+(.+)$/);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const headingText = headingMatch[2];
      const sizeClass =
        level === 1
          ? "text-base font-bold"
          : level === 2
          ? "text-[15px] font-bold"
          : "text-sm font-bold";
      blocks.push(
        <h4
          key={blocks.length}
          className={`${sizeClass} mt-2 ${
            isUser ? "text-white" : "text-brand-strong dark:text-brand-soft"
          }`}
        >
          {renderInline(headingText, isUser)}
        </h4>
      );
      i += 1;
      continue;
    }

    // Blockquote
    if (trimmed.startsWith("> ")) {
      const quoteLines: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith("> ")) {
        quoteLines.push(lines[i].trim().slice(2));
        i += 1;
      }
      blocks.push(
        <blockquote
          key={blocks.length}
          className={
            isUser
              ? "border-l-2 border-white/60 pl-2.5 italic opacity-90"
              : "border-l-2 border-brand pl-2.5 text-ink-2 italic"
          }
        >
          {renderInline(quoteLines.join(" "), isUser)}
        </blockquote>
      );
      continue;
    }

    // Unordered list
    if (/^\s*[-*•]\s+/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*[-*•]\s+/, ""));
        i += 1;
      }
      blocks.push(
        <ul key={blocks.length} className="space-y-1 pl-1">
          {items.map((item, idx) => (
            <li key={idx} className="flex gap-2">
              <span className={isUser ? "font-bold" : "font-bold text-brand"}>•</span>
              <span>{renderInline(item, isUser)}</span>
            </li>
          ))}
        </ul>
      );
      continue;
    }

    // Ordered list
    if (/^\s*\d+\.\s+/.test(line)) {
      const items: { num: string; text: string }[] = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        const m = lines[i].match(/^\s*(\d+)\.\s+(.*)$/);
        if (m) items.push({ num: m[1], text: m[2] });
        i += 1;
      }
      blocks.push(
        <ol key={blocks.length} className="space-y-1 pl-1">
          {items.map((item, idx) => (
            <li key={idx} className="flex gap-2">
              <span className={isUser ? "font-semibold" : "font-semibold text-brand"}>
                {item.num}.
              </span>
              <span>{renderInline(item.text, isUser)}</span>
            </li>
          ))}
        </ol>
      );
      continue;
    }

    // Paragraph (collect consecutive non-empty plain lines)
    const paraLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !lines[i].trim().startsWith("```") &&
      !/^\s{0,3}(#{1,4})\s+/.test(lines[i]) &&
      !lines[i].trim().startsWith("> ") &&
      !/^\s*[-*•]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i]) &&
      !/^(-{3,}|\*{3,}|_{3,})$/.test(lines[i].trim())
    ) {
      paraLines.push(lines[i]);
      i += 1;
    }
    blocks.push(
      <p key={blocks.length} className="whitespace-pre-wrap">
        {renderInline(paraLines.join("\n"), isUser)}
      </p>
    );
  }

  return <div className="space-y-1.5 text-[13px]">{blocks}</div>;
}
