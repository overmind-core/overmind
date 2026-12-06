import { isValidElement, type ReactNode } from "react";
import ReactMarkdown from "react-markdown";

import remarkGfm from "remark-gfm";

import { useCopy } from "@/components/ui/block-actions";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { PROSE } from "@/lib/typography";
import { cn } from "@/lib/utils";

export interface MarkdownContentProps {
  children: string;
  compact?: boolean;
  chat?: boolean;
  dividers?: boolean;
  className?: string;
  renderCodeBlock?: (source: string, language?: string) => ReactNode;
}

function textOf(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textOf).join("");
  if (isValidElement<{ children?: ReactNode }>(node)) return textOf(node.props.children);
  return "";
}

function CopyableBlock({ children }: { children: ReactNode }) {
  const { copied, copy } = useCopy(textOf(children).replace(/\n$/u, ""));
  return (
    <div className="relative min-w-0 rounded-sm bg-muted">
      <pre className="overflow-x-auto py-2.5 pr-11 pl-3 whitespace-pre">{children}</pre>
      <Button
        aria-label={copied ? "Copied" : "Copy code"}
        className="absolute top-1.5 right-1.5 text-muted-foreground"
        onClick={copy}
        size="icon-xs"
        type="button"
        variant="ghost"
      >
        {copied ? <Icon.success className="size-3.5" /> : <Icon.copy className="size-3.5" />}
      </Button>
    </div>
  );
}

/** Import the wrapper in `markdown.tsx`, not this module, so react-markdown and
 *  remark-gfm stay out of the initial bundle. The default export is React.lazy's. */
export default function MarkdownContentImpl({
  children,
  compact = false,
  chat = false,
  dividers = true,
  className,
  renderCodeBlock,
}: MarkdownContentProps) {
  return (
    <div
      className={cn(
        PROSE,
        chat ? "chat-prose" : compact ? "text-xs" : "text-sm leading-relaxed",
        className
      )}
    >
      <ReactMarkdown
        components={{
          a: ({ href, children }) => {
            const isExternal = !!href && (href.startsWith("http") || href.startsWith("//"));
            return (
              <a
                className="text-primary underline underline-offset-2 hover:text-primary/80"
                href={href}
                {...(isExternal ? { rel: "noopener noreferrer", target: "_blank" } : {})}
              >
                {children}
              </a>
            );
          },
          blockquote: ({ children }) => (
            <blockquote className="mb-2 border-l-2 border-muted-foreground/40 pl-3 text-muted-foreground last:mb-0">
              {children}
            </blockquote>
          ),
          code: ({ children, className }) => {
            const isBlock = className?.includes("language-");
            return isBlock ? (
              <code className="block overflow-x-auto rounded-sm bg-muted px-3 py-2 font-mono text-xs">
                {children}
              </code>
            ) : (
              <code className="rounded-sm bg-muted px-1 py-0.5 font-mono text-xs">{children}</code>
            );
          },
          em: ({ children }) => <em className="italic">{children}</em>,
          h1: ({ children }) => (
            <h1
              className={cn(
                "mb-2 mt-4 font-semibold tracking-tight first:mt-0",
                dividers && "border-b border-border/70 pb-1",
                compact ? "text-xs" : "text-base"
              )}
            >
              {children}
            </h1>
          ),
          h2: ({ children }) => (
            <h2
              className={cn(
                "mb-1.5 mt-3 font-semibold first:mt-0",
                compact ? "text-xs" : "text-sm"
              )}
            >
              {children}
            </h2>
          ),
          h3: ({ children }) => (
            <h3
              className={cn(
                "mb-1 mt-2 font-semibold text-foreground first:mt-0",
                compact ? "text-xs" : "text-sm"
              )}
            >
              {children}
            </h3>
          ),
          hr: () => (dividers ? <hr className="my-3 border-border/60" /> : null),
          // Never loaded: a remote image tells its host who reads this, and a model can
          // put what it read into the address.
          img: ({ alt, src }) => <span className="text-muted-foreground">{alt || src}</span>,
          li: ({ children }) => <li className="mb-1">{children}</li>,
          ol: ({ children }) => (
            <ol className="mb-3 list-decimal pl-5 last:mb-0 space-y-0.5">{children}</ol>
          ),
          p: ({ children }) => <p className="mb-2 last:mb-0">{children}</p>,
          pre: ({ children, node }) => {
            if (chat && !renderCodeBlock) return <CopyableBlock>{children}</CopyableBlock>;
            const code = node?.children[0];
            if (renderCodeBlock && code?.type === "element" && code.tagName === "code") {
              const source = code.children
                .map((child) => (child.type === "text" ? child.value : ""))
                .join("")
                .replace(/\n$/, "");
              const classes = code.properties.className;
              const language = Array.isArray(classes)
                ? classes
                    .map(String)
                    .find((value) => value.startsWith("language-"))
                    ?.slice(9)
                : undefined;
              return <div className="mb-2 last:mb-0">{renderCodeBlock(source, language)}</div>;
            }
            return (
              <pre className="mb-2 overflow-x-auto rounded-md bg-wash-raised px-3 py-2 last:mb-0">
                {children}
              </pre>
            );
          },
          strong: ({ children }) => (
            <strong className="font-semibold text-foreground">{children}</strong>
          ),
          table: ({ children }) => (
            <div className="mb-2 overflow-x-auto last:mb-0">
              <table className="w-full border-collapse text-xs">{children}</table>
            </div>
          ),
          td: ({ children }) => <td className="border border-border px-2 py-1">{children}</td>,
          th: ({ children }) => (
            <th className="border border-border bg-muted px-2 py-1 text-left font-semibold">
              {children}
            </th>
          ),
          ul: ({ children }) => (
            <ul className="mb-3 list-disc pl-5 last:mb-0 space-y-0.5">{children}</ul>
          ),
        }}
        remarkPlugins={[remarkGfm]}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}
