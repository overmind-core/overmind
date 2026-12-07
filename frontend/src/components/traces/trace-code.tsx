import { FileCode } from "@/components/ai-components/file-code";
import { isLikelyMarkdown, MarkdownContent } from "@/components/ui/markdown";
import { PROSE } from "@/lib/typography";
import { cn } from "@/lib/utils";

const ALIASES: Record<string, string> = {
  bash: "shellscript",
  js: "javascript",
  jsx: "jsx",
  md: "markdown",
  py: "python",
  python3: "python",
  sh: "shellscript",
  shell: "shellscript",
  ts: "typescript",
  tsx: "tsx",
  yml: "yaml",
};

export function traceCodeLanguage(text: string, hint = ""): string | null {
  const key = hint.toLowerCase().split(/[./]/).pop() ?? "";
  if (ALIASES[key]) return ALIASES[key];
  if (
    ["python", "sql", "javascript", "typescript", "json", "yaml", "html", "css", "diff"].includes(
      key
    )
  )
    return key;
  if (["command", "cmd"].includes(key)) return "shellscript";
  if (
    /^\s*(?:from [\w.]+ import |import [\w.]+|(?:async )?def \w+\(|class \w+[:(]|print\(|Traceback \(most recent call last\):)/.test(
      text
    )
  )
    return "python";
  if (/^\s*(?:export |const |let |function \w+\(|(?:async )?function )/.test(text))
    return "javascript";
  if (/^\s*(?:SELECT\s+.+\s+FROM\b|WITH\s+\w+\s+AS\s*\()/i.test(text)) return "sql";
  if (/^diff --git |^@@ -\d/.test(text)) return "diff";
  if (/^#!.*\b(?:ba|z)?sh\b/.test(text)) return "shellscript";
  if (/^\s*[{[]/.test(text)) {
    try {
      JSON.parse(text);
      return "json";
    } catch {
      /* Preserve non-JSON text. */
    }
  }
  return /(?:^|_)(code|source|script|patch)$/.test(key) ? "text" : null;
}

function codeBlock(source: string, language?: string) {
  return <FileCode language={ALIASES[language ?? ""] ?? language ?? "text"} source={source} />;
}

export function TraceMarkdown({ children }: { children: string }) {
  return (
    <MarkdownContent compact renderCodeBlock={codeBlock}>
      {children}
    </MarkdownContent>
  );
}

export function TraceText({
  text,
  label,
  language,
  markdown = true,
}: {
  text: string;
  label?: string;
  language?: string;
  markdown?: boolean;
}) {
  const detected = traceCodeLanguage(text, language ?? label);
  if (detected) return <FileCode language={detected} source={text} title={label ?? detected} />;
  if (markdown && isLikelyMarkdown(text)) return <TraceMarkdown>{text}</TraceMarkdown>;
  return <div className={cn(PROSE, "whitespace-pre-wrap break-words text-xs")}>{text || '""'}</div>;
}
