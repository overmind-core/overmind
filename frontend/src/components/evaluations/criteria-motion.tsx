import { type ReactNode, useLayoutEffect, useRef, useState } from "react";

import { motion, useReducedMotion } from "motion/react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import styles from "./eval-components.module.css";

export function AutoHeight({ children }: { children: ReactNode }) {
  const outer = useRef<HTMLDivElement>(null);
  const inner = useRef<HTMLDivElement>(null);
  const reduce = useReducedMotion();
  useLayoutEffect(() => {
    const box = outer.current;
    const content = inner.current;
    if (!box || !content || reduce || typeof ResizeObserver === "undefined") return;
    let last: number | null = null;
    let timer: ReturnType<typeof setTimeout>;
    const settle = () => {
      box.style.height = "";
      box.style.overflow = "";
      box.style.transition = "";
    };
    const observer = new ResizeObserver(() => {
      const next = content.offsetHeight;
      const before = last;
      last = next;
      if (before === null || before === next) return;
      const from = box.style.height ? box.getBoundingClientRect().height : before;
      box.style.transition = "none";
      box.style.overflow = "hidden";
      box.style.height = `${from}px`;
      box.getBoundingClientRect();
      box.style.transition = "height 200ms cubic-bezier(.25,1,.5,1)";
      box.style.height = `${next}px`;
      clearTimeout(timer);
      timer = setTimeout(settle, 240);
    });
    observer.observe(content);
    return () => {
      observer.disconnect();
      clearTimeout(timer);
      settle();
    };
  }, [reduce]);
  return (
    <div ref={outer}>
      <div className="flow-root min-w-0" ref={inner}>
        {children}
      </div>
    </div>
  );
}

export function AnswerType({
  value,
  id,
  onChange,
}: {
  value: string;
  id: string;
  onChange: (value: "yes_no" | "multiple_choice") => void;
}) {
  const reduce = useReducedMotion();
  return (
    <div aria-label="Answer type" className={styles.typeTrack} role="radiogroup">
      {(
        [
          ["yes_no", "Yes or no"],
          ["multiple_choice", "Choice"],
        ] as const
      ).map(([type, label]) => (
        <button
          aria-checked={value === type}
          className={styles.typeButton}
          key={type}
          onClick={() => onChange(type)}
          onKeyDown={(event) => {
            if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
            event.preventDefault();
            const next = type === "yes_no" ? "multiple_choice" : "yes_no";
            onChange(next);
            const group = event.currentTarget.parentElement;
            requestAnimationFrame(() =>
              group?.querySelector<HTMLButtonElement>('[aria-checked="true"]')?.focus()
            );
          }}
          role="radio"
          tabIndex={value === type ? 0 : -1}
          type="button"
        >
          {value === type && (
            <motion.span
              className={styles.thumb}
              layoutId={`${id}-type`}
              transition={{ duration: reduce ? 0 : 0.25, ease: [0.25, 1, 0.5, 1] }}
            />
          )}
          {label}
        </button>
      ))}
    </div>
  );
}

export function RemoveCriterion({ onRemove }: { onRemove: () => void }) {
  const [armed, setArmed] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  useLayoutEffect(() => () => clearTimeout(timer.current), []);
  return (
    <Button
      className={cn(styles.pill, styles.quiet, armed && "text-destructive")}
      onBlur={() => setArmed(false)}
      onClick={() => {
        if (armed) {
          onRemove();
          return;
        }
        setArmed(true);
        timer.current = setTimeout(() => setArmed(false), 3000);
      }}
      size="xs"
      variant="link"
    >
      {armed ? "Remove criterion?" : "Remove"}
    </Button>
  );
}
