import {
  type FormEvent,
  type ReactNode,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";

import { Icon } from "@/components/ui/icons";

/** The passage as a Markdown quote, then the follow-up. */
export function quoteReply(text: string, reply = "") {
  const quote = text
    .trim()
    .split("\n")
    .map((line) => `> ${line}`.trimEnd())
    .join("\n");
  return `${quote}\n\n${reply}`;
}

const GAP = 8;
const EDGE = 8;
const HIGHLIGHT = "chat-selection";
const ACTION =
  "h-6 flex-none cursor-pointer rounded-md px-2 text-xs leading-none font-medium whitespace-nowrap text-popover-foreground transition-[background-color,scale] duration-150 ease-out hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none active:scale-[0.96] motion-reduce:transition-none";

interface Picked {
  text: string;
  range: Range;
}

function picked(root: HTMLElement | null): Picked | null {
  const selection = document.getSelection();
  if (!root || !selection || selection.isCollapsed || !selection.rangeCount) return null;
  const range = selection.getRangeAt(0);
  if (!root.contains(range.commonAncestorContainer)) return null;
  const text = selection.toString().trim();
  return text.length < 2 ? null : { range: range.cloneRange(), text };
}

/** Above the passage, or below it where there is no room or touch puts its own menu. */
function place(toolbar: HTMLElement, range: Range, root: HTMLElement | null) {
  const rect = range.getBoundingClientRect();
  const bounds = root?.getBoundingClientRect();
  const hidden =
    rect.bottom < Math.max(0, bounds?.top ?? 0) ||
    rect.top > Math.min(window.innerHeight, bounds?.bottom ?? window.innerHeight);
  const coarse = window.matchMedia("(pointer: coarse)").matches;
  const above = !coarse && rect.top - toolbar.offsetHeight - GAP >= EDGE;
  const top = above ? rect.top - toolbar.offsetHeight - GAP : rect.bottom + GAP;
  const left = Math.min(
    Math.max(EDGE, rect.left + rect.width / 2 - toolbar.offsetWidth / 2),
    Math.max(EDGE, window.innerWidth - toolbar.offsetWidth - EDGE)
  );
  toolbar.style.left = `${Math.round(left)}px`;
  toolbar.style.top = `${Math.round(top)}px`;
  toolbar.dataset.side = above ? "top" : "bottom";
  toolbar.style.visibility = hidden ? "hidden" : "visible";
}

function AskField({ onSubmit }: { onSubmit: (question: string) => void }) {
  const [value, setValue] = useState("");
  const question = value.trim();
  return (
    <form
      className="flex w-64 max-w-[calc(100vw-2rem)] animate-in items-center gap-1 duration-150 fade-in-0 motion-reduce:animate-none"
      onSubmit={(event: FormEvent) => {
        event.preventDefault();
        if (question) onSubmit(question);
      }}
    >
      <input
        aria-label="Ask about the selection"
        // biome-ignore lint/a11y/noAutofocus: the field opens on the reader's own click
        autoFocus
        className="h-6 min-w-0 flex-1 bg-transparent px-2 text-xs leading-4 text-popover-foreground outline-none placeholder:text-muted-foreground"
        onChange={(event) => setValue(event.target.value)}
        placeholder="Ask about this"
        value={value}
      />
      <button
        aria-label="Add question to draft"
        className="flex size-6 flex-none cursor-pointer items-center justify-center rounded-sm bg-primary text-primary-foreground transition-opacity focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none disabled:cursor-default disabled:opacity-40"
        disabled={!question}
        type="submit"
      >
        <Icon.send aria-hidden className="size-3.5" />
      </button>
    </form>
  );
}

/** Selected text in the conversation gets a toolbar: Ask, Quote and Explain each put the
 *  passage, quoted, into the draft. */
export function SelectionActions({
  children,
  onDraft,
}: {
  children: ReactNode;
  /** Absent while nothing can be drafted. */
  onDraft?: (text: string) => void;
}) {
  const root = useRef<HTMLDivElement>(null);
  const toolbar = useRef<HTMLDivElement>(null);
  const dragging = useRef(false);
  const [selected, setSelected] = useState<Picked | null>(null);
  const [asking, setAsking] = useState(false);
  const askingNow = useRef(false);
  askingNow.current = asking;

  useEffect(() => {
    if (!onDraft) {
      setSelected(null);
      setAsking(false);
      return;
    }
    // The Ask field takes the selection away with it; the picked passage stays.
    const sync = () =>
      !askingNow.current && setSelected(dragging.current ? null : picked(root.current));
    const down = (event: PointerEvent) => {
      if (event.target instanceof Node && toolbar.current?.contains(event.target)) return;
      dragging.current = true;
      setAsking(false);
      setSelected(null);
    };
    const up = () => {
      dragging.current = false;
      // The selection settles after the pointer lifts.
      setTimeout(sync, 0);
    };
    const key = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      setSelected(null);
      setAsking(false);
    };
    document.addEventListener("selectionchange", sync);
    document.addEventListener("pointerdown", down);
    document.addEventListener("pointerup", up);
    document.addEventListener("keydown", key);
    return () => {
      document.removeEventListener("selectionchange", sync);
      document.removeEventListener("pointerdown", down);
      document.removeEventListener("pointerup", up);
      document.removeEventListener("keydown", key);
    };
  }, [onDraft]);

  // The passage moves with scrolling, resizing and content streaming in above it.
  useLayoutEffect(() => {
    const element = toolbar.current;
    if (!selected || !element) return;
    let frame = 0;
    const follow = () => {
      place(element, selected.range, root.current);
      frame = requestAnimationFrame(follow);
    };
    follow();
    return () => cancelAnimationFrame(frame);
  }, [selected]);

  // While asking, the passage stays marked though the field holds the focus.
  useEffect(() => {
    if (!asking || !selected || typeof Highlight === "undefined" || !("highlights" in CSS)) return;
    CSS.highlights.set(HIGHLIGHT, new Highlight(selected.range));
    return () => {
      CSS.highlights.delete(HIGHLIGHT);
    };
  }, [asking, selected]);

  const finish = (message: string) => {
    onDraft?.(message);
    document.getSelection()?.removeAllRanges();
    setSelected(null);
    setAsking(false);
  };
  return (
    <div className="flex min-h-0 flex-1 flex-col" ref={root}>
      {children}
      {selected &&
        onDraft &&
        createPortal(
          <div
            aria-label="Selection actions"
            className="selection-toolbar fixed top-0 left-0 z-50 flex animate-in items-center gap-0.5 rounded-md border border-border bg-popover p-1 text-popover-foreground duration-150 fade-in-0 zoom-in-[0.97] data-[side=bottom]:slide-in-from-top-1 data-[side=top]:slide-in-from-bottom-1 motion-reduce:animate-none"
            // A press must not clear the selection it acts on.
            onPointerDown={(event) => {
              if (!(event.target instanceof HTMLInputElement)) event.preventDefault();
            }}
            ref={toolbar}
            role="toolbar"
            style={{ visibility: "hidden" }}
          >
            {asking ? (
              <AskField onSubmit={(question) => finish(quoteReply(selected.text, question))} />
            ) : (
              <>
                <button className={ACTION} onClick={() => setAsking(true)} type="button">
                  Ask
                </button>
                <button
                  className={ACTION}
                  onClick={() => finish(quoteReply(selected.text))}
                  type="button"
                >
                  Quote
                </button>
                <button
                  className={ACTION}
                  onClick={() =>
                    finish(
                      quoteReply(selected.text, "Explain this finding and the evidence behind it.")
                    )
                  }
                  type="button"
                >
                  Explain
                </button>
              </>
            )}
          </div>,
          document.body
        )}
    </div>
  );
}
