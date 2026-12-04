import { type KeyboardEvent, type SyntheticEvent, useEffect, useId, useState } from "react";

import { Kbd } from "@/components/ui/kbd";
import { cn } from "@/lib/utils";

/** The rest of the first suggestion the draft starts, or the first suggestion for an empty
 *  draft. A mention or a second line ends suggesting. */
export function completionFor(value: string, suggestions: readonly string[]) {
  if (value === "") return suggestions[0] ?? "";
  if (value.trim().length < 3 || value.includes("@") || value.includes("\n")) return "";
  const lower = value.toLowerCase();
  const match = suggestions.find(
    (item) => item.length > value.length && item.toLowerCase().startsWith(lower)
  );
  return match ? match.slice(value.length) : "";
}

const plain = (event: KeyboardEvent) =>
  !event.shiftKey && !event.altKey && !event.ctrlKey && !event.metaKey;

/** A suggested ending drawn after the caret: Tab takes it, Alt or Ctrl with Right takes one
 *  word, Escape hides it until the draft changes. It shows only while the caret is at the
 *  end of a focused field and the draft has rested. */
export function useGhostCompletion(
  value: string,
  onChange: (value: string) => void,
  suggestions: readonly string[]
) {
  const [rested, setRested] = useState(value);
  const [dismissed, setDismissed] = useState<string | null>(null);
  const [atEnd, setAtEnd] = useState(false);
  const [composing, setComposing] = useState(false);
  const [scroll, setScroll] = useState({ left: 0, top: 0 });
  const hintId = useId();
  useEffect(() => {
    const timer = setTimeout(() => setRested(value), 350);
    return () => clearTimeout(timer);
  }, [value]);
  const suffix =
    atEnd && !composing && rested === value && dismissed !== value
      ? completionFor(value, suggestions)
      : "";
  const track = (event: SyntheticEvent<HTMLTextAreaElement>) => {
    const field = event.currentTarget;
    const end = field.value.length;
    setAtEnd(
      document.activeElement === field && field.selectionStart === end && field.selectionEnd === end
    );
  };
  const accept = (field: HTMLTextAreaElement, next: string) => {
    setRested(next);
    onChange(next);
    requestAnimationFrame(() => field.setSelectionRange(next.length, next.length));
  };
  return {
    hint: suffix ? (
      <span className="sr-only" id={hintId}>
        Suggestion: {suffix}. Tab accepts it, Alt Right accepts one word, Escape hides it.
      </span>
    ) : null,
    inputProps: {
      "aria-describedby": suffix ? hintId : undefined,
      onBlur: () => setAtEnd(false),
      onCompositionEnd: (event: SyntheticEvent<HTMLTextAreaElement>) => {
        setComposing(false);
        track(event);
      },
      onCompositionStart: () => setComposing(true),
      onFocus: track,
      onKeyDownCapture: (event: KeyboardEvent<HTMLTextAreaElement>) => {
        if (!suffix || event.nativeEvent.isComposing) return;
        const field = event.currentTarget;
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          setDismissed(value);
        } else if (event.key === "Tab" && plain(event)) {
          event.preventDefault();
          event.stopPropagation();
          accept(field, value + suffix);
        } else if (
          event.key === "ArrowRight" &&
          (event.altKey || event.ctrlKey) &&
          !event.shiftKey &&
          !event.metaKey
        ) {
          event.preventDefault();
          event.stopPropagation();
          accept(field, value + (/^\s*\S+/.exec(suffix)?.[0] ?? suffix));
        }
      },
      onScroll: (event: SyntheticEvent<HTMLTextAreaElement>) =>
        setScroll({ left: event.currentTarget.scrollLeft, top: event.currentTarget.scrollTop }),
      onSelect: track,
    },
    /** Drawn over the field with the field's own padding and type. */
    layer: (className: string) =>
      suffix ? (
        <div aria-hidden="true" className="pointer-events-none absolute inset-0 overflow-hidden">
          <div
            className={cn(className, "whitespace-pre-wrap break-words")}
            style={{ transform: `translate(${-scroll.left}px, ${-scroll.top}px)` }}
          >
            <span className="invisible">{value}</span>
            <span className="text-muted-foreground">{suffix}</span>
            <Kbd className="ml-1 align-middle">Tab</Kbd>
          </div>
        </div>
      ) : null,
    suffix,
  };
}
