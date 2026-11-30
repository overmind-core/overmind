import { useEffect, useId, useRef, useState } from "react";

import type { HighlightResult } from "@streamdown/code";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import api from "@/client";
import { CodeCopyButton } from "@/components/ai-components/file-code";
import { FileDiff } from "@/components/ai-components/file-diff";
import { Badge } from "@/components/ui/badge";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import styles from "./eval-components.module.css";

type Validation = { source: string; kind: "valid" | "error" | "unavailable"; message: string };
export function PythonEditor({
  source,
  onChange,
}: {
  source: string;
  onChange?: (source: string) => void;
}) {
  const [original] = useState(source);
  const editable = !!onChange;
  const [validation, setValidation] = useState<Validation | null>(null);
  const [highlighted, setHighlighted] = useState<{
    source: string;
    result: HighlightResult;
  } | null>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const statusId = useId();
  const reduce = useReducedMotion();
  useEffect(() => {
    let active = true;
    void import("@/lib/code-highlighting")
      .then(({ workshopCode }) => {
        const apply = (result: HighlightResult) => {
          if (active) setHighlighted({ result, source });
        };
        const result = workshopCode.highlight(
          { code: source, language: "python", themes: ["github-dark", "github-dark"] },
          apply
        );
        if (result) apply(result);
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, [source]);
  useEffect(() => {
    if (!editable) return;
    let active = true;
    const timer = setTimeout(() => {
      api.evalSets
        .evalSetsValidatePythonCreate({ pythonValidationRequest: { source } })
        .then((result) => {
          if (active)
            setValidation({
              kind: result.valid ? "valid" : "error",
              message: result.valid ? "Python validated" : result.error,
              source,
            });
        })
        .catch(() => {
          if (active)
            setValidation({ kind: "unavailable", message: "Validation unavailable", source });
        });
    }, 400);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [source, editable]);
  const current = validation?.source === source ? validation : null;
  const tokens = highlighted?.source === source ? highlighted.result.tokens : null;
  return (
    <section aria-label="evaluate.py" className="-mx-3 min-w-0 border-t border-border/70">
      <div className="flex min-h-10 items-center gap-2 px-3 py-2 text-xs text-muted-foreground">
        <Icon.code className="size-3" />
        <span className="shrink-0 text-foreground">evaluate.py</span>
        {onChange && (
          <div
            aria-live="polite"
            className="flex min-w-0 flex-1 justify-center"
            id={statusId}
            role="status"
          >
            <AnimatePresence initial={false} mode="wait">
              <motion.div
                animate={{ opacity: 1, y: 0 }}
                className="min-w-0"
                exit={{ opacity: 0, y: -2 }}
                initial={{ opacity: 0, y: 2 }}
                key={current?.kind ?? "checking"}
                transition={{ duration: reduce ? 0 : 0.2, ease: [0.25, 1, 0.5, 1] }}
              >
                <div className="flex min-w-0 items-center justify-center">
                  <Badge
                    className="min-w-0 max-w-full gap-1.5"
                    size="chip"
                    variant={
                      current?.kind === "error"
                        ? "error"
                        : current?.kind === "valid"
                          ? "success"
                          : "neutral"
                    }
                  >
                    {!current ? (
                      <Spinner size="sm" />
                    ) : current.kind === "valid" ? (
                      <Icon.success className="size-3 shrink-0" />
                    ) : (
                      <Icon.warning className="size-3 shrink-0" />
                    )}
                    <span
                      className="min-w-0 truncate"
                      title={current?.message ?? "Validating Python…"}
                    >
                      {current?.message ?? "Validating Python…"}
                    </span>
                  </Badge>
                </div>
              </motion.div>
            </AnimatePresence>
          </div>
        )}

        <span className="ml-auto shrink-0">Python</span>
        <CodeCopyButton label="evaluate.py" source={source} />
      </div>
      <div className={cn(styles.codeViewport, "scroll-fade-y")}>
        <div className={styles.codeGrid}>
          <pre aria-hidden="true" className={styles.codeGutter}>
            {source
              .split("\n")
              .map((_, i) => i + 1)
              .join("\n")}
          </pre>
          <div className={styles.codeContent}>
            <pre aria-hidden={!!onChange} className={styles.codeText}>
              <code>
                {source.split("\n").map((line, index) => (
                  <span key={index}>
                    {tokens?.[index]?.map((token, i) => (
                      <span key={i} style={{ color: token.color ?? token.htmlStyle?.color }}>
                        {token.content}
                      </span>
                    )) ?? line}
                    {"\n"}
                  </span>
                ))}
              </code>
            </pre>
            {onChange && (
              <textarea
                aria-describedby={statusId}
                aria-invalid={current?.kind === "error"}
                aria-label="Python code"
                autoCapitalize="off"
                autoCorrect="off"
                className={cn(styles.codeText, styles.codeInput)}
                onChange={(event) => onChange(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key !== "Tab" || event.shiftKey) return;
                  event.preventDefault();
                  const { selectionStart: start, selectionEnd: end } = event.currentTarget;
                  onChange(`${source.slice(0, start)}    ${source.slice(end)}`);
                  requestAnimationFrame(() =>
                    input.current?.setSelectionRange(start + 4, start + 4)
                  );
                }}
                ref={input}
                spellCheck={false}
                value={source}
                wrap="off"
              />
            )}
          </div>
        </div>
      </div>
      {onChange && original !== source && <FileDiff after={source} before={original} embedded />}
    </section>
  );
}
