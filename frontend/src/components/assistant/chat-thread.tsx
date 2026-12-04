import { type ReactNode, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { Icon } from "@/components/ui/icons";
import { cn } from "@/lib/utils";

const PAD_TOP = 8;
const PAD_BOTTOM = 20;
const STICK = 8;
const AWAY = 96;
const AUTO_SCROLL_MS = 1000;
const FOLD_OVER = 320;
const FOLD_TO = 216;

const lessMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

export interface ChatTurn {
  key: string;
  /** The turn opens with a message the reader sent. */
  sent: boolean;
  children: ReactNode;
}

/** A person's message, folded past a few lines with a Show more toggle. */
export function UserBubble({ children, author }: { children: ReactNode; author?: string }) {
  const body = useRef<HTMLDivElement>(null);
  const [folds, setFolds] = useState(false);
  const [open, setOpen] = useState(false);
  useLayoutEffect(() => {
    if (body.current) setFolds(body.current.scrollHeight > FOLD_OVER);
  });
  const folded = folds && !open;
  return (
    <div className="flex min-w-0 flex-col items-end gap-1.5">
      {author && (
        <p className="max-w-full truncate text-xs text-muted-foreground" title={author}>
          {author}
        </p>
      )}
      <div
        className="chat-user-bubble min-w-0 bg-accent text-card-foreground"
        data-slot="chat-user"
      >
        <div
          className={cn("min-w-0", folded && "chat-user-folded overflow-hidden")}
          ref={body}
          style={folded ? { maxHeight: FOLD_TO } : undefined}
        >
          {children}
        </div>
        {folds && (
          <button
            aria-expanded={open}
            className="mt-1 cursor-pointer rounded-sm bg-control px-2 py-1 text-xs font-medium text-card-foreground transition-colors hover:bg-control-hover focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none"
            onClick={() => setOpen(!open)}
            type="button"
          >
            {open ? "Show less" : "Show more"}
          </button>
        )}
      </div>
    </div>
  );
}

/** The conversation's scroller. It follows new content while the reader is at the end, and
 *  a message the reader just sent moves to the top with the reply written into the space
 *  below it. Scrolled away, a button returns to the end. */
export function ChatThread({
  turns,
  sent,
  label = "Conversation",
  footer,
}: {
  turns: ChatTurn[];
  /** How many messages the reader sent from this page. */
  sent: number;
  label?: string;
  /** Shown after the newest turn. */
  footer?: ReactNode;
}) {
  const scroller = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const auto = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [away, setAway] = useState(false);
  const [anchor, setAnchor] = useState<string | null>(null);

  const measure = useCallback(() => {
    const node = scroller.current;
    if (!node) return 0;
    const gap = node.scrollHeight - node.scrollTop - node.clientHeight;
    // Not while the thread scrolls itself: the button would flash on the way.
    setAway(gap > AWAY && auto.current === null);
    return gap;
  }, []);
  const endAuto = useCallback(() => {
    if (auto.current !== null) clearTimeout(auto.current);
    auto.current = null;
  }, []);
  const startAuto = useCallback(() => {
    endAuto();
    auto.current = setTimeout(() => {
      auto.current = null;
      measure();
    }, AUTO_SCROLL_MS);
  }, [endAuto, measure]);

  useLayoutEffect(() => {
    const node = scroller.current;
    const inner = content.current;
    if (!node || !inner) return;
    const resized = () => {
      node.style.setProperty("--chat-thread-view", `${node.clientHeight}px`);
      if (follow.current) node.scrollTop = node.scrollHeight;
      measure();
    };
    resized();
    const observer = new ResizeObserver(resized);
    observer.observe(node);
    observer.observe(inner);
    return () => {
      observer.disconnect();
      endAuto();
    };
  }, [endAuto, measure]);

  // A send waits for its message to arrive in the thread, then holds that turn at the top.
  const newest = turns.at(-1);
  const counted = useRef(sent);
  const before = useRef<string | null>(null);
  useEffect(() => {
    if (sent !== counted.current) {
      counted.current = sent;
      before.current = newest?.key ?? "";
    }
    if (before.current !== null && newest?.sent && newest.key !== before.current) {
      before.current = null;
      setAnchor(newest.key);
    }
  }, [sent, newest]);
  useLayoutEffect(() => {
    const node = scroller.current;
    if (!node || anchor === null) return;
    const turn = [...node.querySelectorAll<HTMLElement>("[data-turn]")].find(
      (item) => item.dataset.turn === anchor
    );
    if (!turn) return;
    follow.current = false;
    startAuto();
    node.scrollTo({ behavior: lessMotion() ? "auto" : "smooth", top: turn.offsetTop - PAD_TOP });
  }, [anchor, startAuto]);

  const toEnd = () => {
    const node = scroller.current;
    if (!node) return;
    follow.current = true;
    if (lessMotion()) {
      node.scrollTop = node.scrollHeight;
      return;
    }
    startAuto();
    node.scrollTo({ behavior: "smooth", top: node.scrollHeight });
  };

  return (
    <div className="relative flex min-h-0 min-w-0 flex-1 flex-col" data-slot="chat-thread">
      <div
        aria-label={label}
        className="chat-thread-scroller relative flex min-h-0 flex-1 flex-col overflow-x-hidden overflow-y-auto overscroll-contain scroll-fade-y outline-none"
        onKeyDown={endAuto}
        onPointerDown={endAuto}
        onScroll={() => {
          const gap = measure();
          // Reaching the end by hand follows along again; leaving it stops that.
          if (auto.current === null) follow.current = gap <= STICK;
        }}
        onTouchStart={endAuto}
        onWheel={endAuto}
        ref={scroller}
        role="region"
        // biome-ignore lint/a11y/noNoninteractiveTabindex: keyboard users scroll the conversation
        tabIndex={0}
      >
        <div
          className="mx-auto flex w-full max-w-[46rem] flex-col gap-6 px-3 pt-2 pb-5"
          ref={content}
          role="log"
        >
          {turns.map((turn) => (
            <div
              className="flex min-w-0 flex-col gap-4"
              data-turn={turn.key}
              key={turn.key}
              style={
                turn.key === anchor && turn === newest
                  ? { minHeight: `calc(var(--chat-thread-view) - ${PAD_TOP + PAD_BOTTOM}px)` }
                  : undefined
              }
            >
              {turn.children}
              {turn === newest && footer}
            </div>
          ))}
          {!turns.length && footer}
        </div>
      </div>
      <button
        aria-label="Scroll to latest message"
        className={cn(
          "absolute bottom-3 left-1/2 z-10 inline-flex size-8 -translate-x-1/2 cursor-pointer items-center justify-center rounded-sm bg-card text-card-foreground transition-[opacity,scale,translate] ease-out focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none active:scale-[0.96] motion-reduce:transition-none",
          away
            ? "translate-y-0 scale-100 opacity-100 duration-200"
            : "pointer-events-none translate-y-1 scale-95 opacity-0 duration-100"
        )}
        inert={!away}
        onClick={toEnd}
        title="Scroll to latest message"
        type="button"
      >
        <Icon.arrowDown aria-hidden className="size-4" />
      </button>
    </div>
  );
}
