// Adapted from AI SDK Agents Session Tabs: https://www.aisdkagents.com/ai-components/session-tabs

import { type ReactNode, useId, useLayoutEffect, useRef, useState } from "react";

import { AnimatePresence, motion, Reorder, useReducedMotion } from "motion/react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import styles from "./workspace.module.css";

export interface SessionTab {
  id: string;
  title: string;
  pinned?: boolean;
  icon?: ReactNode;
  /** A job tab opened in the background and not yet selected. */
  unseen?: boolean;
  running?: boolean;
  /** With it set, a double-click or F2 edits the title in place. */
  onRename?: (title: string) => void;
}
export function nextSessionTab(sessions: readonly SessionTab[], id: string) {
  const at = sessions.findIndex((session) => session.id === id);
  return at < 0 ? undefined : (sessions[at + 1] ?? sessions[at - 1])?.id;
}
export function orderSessionTabs<T extends SessionTab>(sessions: readonly T[], ids: string[]): T[] {
  const place = new Map(ids.map((id, index) => [id, index]));
  return [...sessions].sort(
    (a, b) =>
      Number(!!b.pinned) - Number(!!a.pinned) ||
      (place.get(a.id) ?? sessions.length) - (place.get(b.id) ?? sessions.length)
  );
}
export function SessionTabs({
  sessions,
  activeId,
  onSelect,
  onClose,
  onReorder,
  onNew,
}: {
  sessions: readonly SessionTab[];
  activeId: string;
  onSelect: (id: string) => void;
  onClose: (id: string) => void;
  onNew?: () => void;
  onReorder: (ids: string[]) => void;
}) {
  const scroller = useRef<HTMLDivElement>(null);
  const [edges, setEdges] = useState({ left: false, right: false });
  const [renamingId, setRenamingId] = useState<string>();
  const [dragging, setDragging] = useState<string>();
  const reduce = useReducedMotion();
  const selectionId = useId();
  const ids = sessions.map((s) => s.id);
  const order = ids.join("|");
  // biome-ignore lint/correctness/useExhaustiveDependencies: selection and order change the active tab's geometry
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el) return;
    const measure = () => {
      setEdges({
        left: el.scrollLeft > 2,
        right: el.scrollLeft + el.clientWidth < el.scrollWidth - 2,
      });
    };
    const wheel = (e: WheelEvent) => {
      if (el.scrollWidth > el.clientWidth && Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
        e.preventDefault();
        el.scrollLeft += e.deltaY;
      }
    };
    const reveal = () => {
      const tab = el.querySelector<HTMLElement>('[data-active="true"]');
      if (tab) {
        const start = tab.offsetLeft;
        const end = start + tab.offsetWidth;
        const behavior = reduce ? "instant" : "smooth";
        if (start < el.scrollLeft) el.scrollTo({ behavior, left: start });
        else if (end > el.scrollLeft + el.clientWidth)
          el.scrollTo({ behavior, left: end - el.clientWidth });
      }
      measure();
    };
    const observer = new ResizeObserver(reveal);
    observer.observe(el);
    el.addEventListener("scroll", measure);
    el.addEventListener("wheel", wheel, { passive: false });
    return () => {
      observer.disconnect();
      el.removeEventListener("scroll", measure);
      el.removeEventListener("wheel", wheel);
    };
  }, [activeId, order, reduce]);
  const focus = (id: string | undefined) =>
    requestAnimationFrame(() => {
      if (id)
        scroller.current
          ?.querySelector<HTMLButtonElement>(`[data-tab-id="${CSS.escape(id)}"]`)
          ?.focus();
    });
  return (
    <div className={styles.tabs}>
      <Reorder.Group
        aria-label="Workspace tabs"
        as="div"
        axis="x"
        className={styles.strip}
        data-dragging={dragging}
        data-left={edges.left}
        data-right={edges.right}
        layoutScroll
        onDoubleClick={(event) => {
          if (event.target === event.currentTarget) onNew?.();
        }}
        onReorder={onReorder}
        ref={scroller}
        role="tablist"
        values={ids}
      >
        <AnimatePresence initial={false} mode="popLayout">
          {sessions.map((session) => (
            <Reorder.Item
              animate={{ opacity: 1, scale: 1 }}
              as="div"
              className={styles.tab}
              data-active={session.id === activeId}
              data-lifted={dragging === session.id || undefined}
              data-unseen={session.unseen ? "true" : undefined}
              dragListener={!session.pinned && renamingId !== session.id && sessions.length > 1}
              exit={{ opacity: 0, scale: reduce ? 1 : 0.92 }}
              initial={{ opacity: 0, scale: reduce ? 1 : 0.92 }}
              key={session.id}
              onDragEnd={() => setDragging(undefined)}
              onDragStart={() => setDragging(session.id)}
              transition={{ duration: reduce ? 0 : 0.2, ease: [0.4, 0, 0.2, 1] }}
              value={session.id}
            >
              {session.id === activeId ? (
                <motion.span
                  aria-hidden
                  className={styles.selection}
                  layoutId={selectionId}
                  transition={{ duration: reduce ? 0 : 0.25, ease: [0.4, 0, 0.2, 1] }}
                />
              ) : null}
              {session.onRename && renamingId === session.id ? (
                <div className="relative flex min-w-0 flex-1 items-center gap-2 pr-1 pl-3">
                  {session.icon}
                  <Input
                    aria-label={`Rename ${session.title}`}
                    defaultValue={session.title}
                    maxLength={255}
                    // Enter and Escape blur too, so this is the one place a rename commits.
                    onBlur={(e) => {
                      const title = e.currentTarget.value.trim();
                      setRenamingId(undefined);
                      if (title && title !== session.title) session.onRename?.(title);
                    }}
                    onFocus={(e) => e.currentTarget.select()}
                    onKeyDown={(e) => {
                      if (e.key !== "Enter" && e.key !== "Escape") return;
                      e.preventDefault();
                      if (e.key === "Escape") e.currentTarget.value = session.title;
                      e.currentTarget.blur();
                      focus(session.id);
                    }}
                    // Reorder.Item starts a drag from any pointer press inside it.
                    onPointerDown={(e) => e.stopPropagation()}
                    ref={(input) => input?.focus()}
                    size="xs"
                  />
                </div>
              ) : (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <button
                      aria-controls="workspace-panel"
                      aria-description={
                        [session.running && "Running", session.unseen && "Unread"]
                          .filter(Boolean)
                          .join(", ") || undefined
                      }
                      aria-selected={session.id === activeId}
                      className={styles.select}
                      data-tab-id={session.id}
                      onAuxClick={(e) => {
                        if (e.button === 1 && !session.pinned) {
                          e.preventDefault();
                          onClose(session.id);
                        }
                      }}
                      onClick={(event) => {
                        if (event.detail === 0) onSelect(session.id);
                      }}
                      onDoubleClick={() => {
                        if (session.onRename) setRenamingId(session.id);
                      }}
                      onKeyDown={(e) => {
                        if (e.key === "F2" && session.onRename) {
                          e.preventDefault();
                          setRenamingId(session.id);
                          return;
                        }
                        const at = ids.indexOf(session.id);
                        if (e.altKey && (e.key === "ArrowLeft" || e.key === "ArrowRight")) {
                          e.preventDefault();
                          const to = at + (e.key === "ArrowLeft" ? -1 : 1);
                          if (session.pinned || !sessions[to] || sessions[to].pinned) return;
                          const next = [...ids];
                          next.splice(at, 1);
                          next.splice(to, 0, session.id);
                          onReorder(next);
                          focus(session.id);
                          return;
                        }
                        const target = (
                          {
                            ArrowLeft: ids[at - 1],
                            ArrowRight: ids[at + 1],
                            End: ids.at(-1),
                            Home: ids[0],
                          } as Record<string, string | undefined>
                        )[e.key];
                        if (target) {
                          e.preventDefault();
                          onSelect(target);
                          focus(target);
                        } else if (
                          !session.pinned &&
                          (e.key === "Delete" || e.key === "Backspace")
                        ) {
                          e.preventDefault();
                          focus(nextSessionTab(sessions, session.id));
                          onClose(session.id);
                        }
                      }}
                      onPointerDown={(event) => {
                        if (event.button === 0 && session.id !== activeId) onSelect(session.id);
                      }}
                      role="tab"
                      tabIndex={session.id === activeId ? 0 : -1}
                      type="button"
                    >
                      {session.icon}
                      <span className={styles.label}>{session.title}</span>
                    </button>
                  </TooltipTrigger>
                  <TooltipContent>{session.title}</TooltipContent>
                </Tooltip>
              )}
              <span className={styles.trailing}>
                {session.running || session.unseen ? (
                  <span aria-hidden className={styles.status}>
                    {session.running ? (
                      <Spinner className="size-2.5 text-foreground" />
                    ) : (
                      <span className={styles.dot} />
                    )}
                  </span>
                ) : null}
                {!session.pinned && session.id !== renamingId && (
                  <Button
                    aria-label={`Close ${session.title}`}
                    className={cn(styles.close, "shrink-0")}
                    onClick={() => {
                      focus(
                        session.id === activeId ? nextSessionTab(sessions, session.id) : activeId
                      );
                      onClose(session.id);
                    }}
                    onPointerDown={(e) => e.stopPropagation()}
                    size="icon-xs"
                    tabIndex={-1}
                    variant="ghost"
                  >
                    <Icon.add className="size-3 rotate-45" />
                  </Button>
                )}
              </span>
            </Reorder.Item>
          ))}
        </AnimatePresence>
      </Reorder.Group>
    </div>
  );
}
