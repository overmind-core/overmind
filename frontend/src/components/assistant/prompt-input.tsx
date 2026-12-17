// Adapted from AI SDK Agents Prompt Input: https://www.aisdkagents.com/ai-components/prompt-input

import { type ComponentProps, useImperativeHandle, useLayoutEffect, useRef } from "react";

import { motion, useReducedMotion } from "motion/react";

import { useGhostCompletion } from "@/components/ai-components/ghost-completion";
import { Kbd } from "@/components/ui/kbd";
import { cn } from "@/lib/utils";
import { MentionTextarea } from "./mention-textarea";

export const sourceHint = "Type @ for sources, / for skills";

export function PromptInput({
  ref,
  className,
  containerClassName,
  value,
  onKeyDown,
  onValueChange,
  onExpandedChange,
  projectId,
  references,
  onReferencesChange,
  onMention,
  ...props
}: ComponentProps<typeof MentionTextarea> & {
  containerClassName?: string;
  onExpandedChange: (expanded: boolean) => void;
}) {
  const field = useRef<HTMLTextAreaElement>(null);
  useImperativeHandle(ref, () => field.current!, []);
  const ghost = useGhostCompletion(value, onValueChange);
  const measure = useRef<HTMLSpanElement>(null);
  const reduce = useReducedMotion();
  useLayoutEffect(() => {
    const node = field.current;
    const row = node?.closest<HTMLElement>("[data-prompt-row]");
    if (!node || !row) return;
    const resize = () => {
      const rowStyle = getComputedStyle(row),
        inputStyle = getComputedStyle(node);
      const actions = Array.from(row.querySelectorAll<HTMLElement>("[data-composer-action]"));
      const available =
        row.clientWidth -
        parseFloat(rowStyle.paddingLeft) -
        parseFloat(rowStyle.paddingRight) -
        actions.reduce((width, action) => width + action.offsetWidth, 0) -
        2 * parseFloat(rowStyle.columnGap) -
        parseFloat(inputStyle.paddingLeft) -
        parseFloat(inputStyle.paddingRight);
      onExpandedChange(
        String(value ?? "").includes("\n") || (measure.current?.scrollWidth ?? 0) > available
      );
      node.style.height = "auto";
      node.style.height = `${Math.min(node.scrollHeight, 208)}px`;
    };
    resize();
    const observer = new ResizeObserver(resize);
    observer.observe(row);
    return () => observer.disconnect();
  }, [value, onExpandedChange]);
  return (
    <motion.div
      className={cn(
        "relative min-w-0 home-ghost [&_.ghost-completion-text]:text-sm [&_.ghost-completion-text]:leading-5",
        containerClassName
      )}
      data-slot="prompt-input"
      data-variant="Rounded"
      layout={reduce ? false : "size"}
      transition={{ duration: reduce ? 0 : 0.22, ease: [0.22, 1, 0.36, 1] }}
    >
      <span
        aria-hidden="true"
        className="pointer-events-none invisible absolute w-max whitespace-pre px-0 text-sm leading-5"
        ref={measure}
      >
        {value}
      </span>
      {!value && props.placeholder === sourceHint && (
        <span
          aria-hidden="true"
          className="pointer-events-none absolute inset-0 flex items-center gap-1 px-1 text-xs text-muted-foreground sm:gap-1.5 sm:text-sm"
        >
          Type <Kbd className="rounded-compact! border border-border bg-wash-raised px-1">@</Kbd>{" "}
          for sources,{" "}
          <Kbd className="rounded-compact! border border-border bg-wash-raised px-1">/</Kbd> for
          skills
        </span>
      )}
      {ghost.layer}
      {ghost.hint}
      <MentionTextarea
        {...ghost.inputProps}
        onMention={onMention}
        onReferencesChange={onReferencesChange}
        onValueChange={onValueChange}
        projectId={projectId}
        references={references}
        {...props}
        className={cn(
          "block max-h-52 min-h-7 w-full resize-none border-0 bg-transparent px-1 py-1.5 text-sm leading-5 text-foreground outline-none placeholder:text-muted-foreground",
          className
        )}
        enterKeyHint="send"
        onKeyDown={onKeyDown}
        placeholder={props.placeholder === sourceHint ? "" : props.placeholder}
        ref={field}
        rows={1}
        value={value}
      />
    </motion.div>
  );
}
