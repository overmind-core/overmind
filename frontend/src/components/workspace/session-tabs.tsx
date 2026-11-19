// Adapted from AI SDK Agents Session Tabs: https://www.aisdkagents.com/ai-components/session-tabs

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { AnimatePresence, Reorder, useReducedMotion } from "motion/react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import styles from "./workspace.module.css";

export interface SessionTab {
  id: string;
  title: string;
  pinned?: boolean;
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
  onNew,
  onRename,
  onReorder,
}: {
  sessions: readonly SessionTab[];
  activeId: string;
  onSelect: (id: string) => void;
  onClose: (id: string) => void;
  onNew: () => void;
  onRename: (id: string, title: string) => void;
  onReorder: (ids: string[]) => void;
}) {
  const scroller = useRef<HTMLDivElement>(null);
  const [renaming, setRenaming] = useState<string | null>(null);
  const [edges, setEdges] = useState({ left: false, right: false });
  const reduce = useReducedMotion();
  const ids = sessions.map((s) => s.id);
  const order = ids.join("|");
  const updateBackdrop = useCallback(() => {
    const shell = scroller.current?.closest<HTMLElement>("[data-workspace-shell]");
    const tab = scroller.current?.querySelector<HTMLElement>('[data-active="true"]');
    const panel = shell?.querySelector<HTMLElement>("#workspace-panel");
    if (!shell || !tab || !panel) return;
    const bounds = tab.getBoundingClientRect();
    shell.style.setProperty(
      "--workspace-tab-center",
      `${bounds.left - panel.getBoundingClientRect().left + bounds.width / 2}px`
    );
    shell.style.setProperty("--workspace-tab-radius", `${bounds.width / 2 + 16}px`);
  }, []);
  // biome-ignore lint/correctness/useExhaustiveDependencies: selection and order change the active tab's geometry
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el) return;
    const measure = () => {
      setEdges({
        left: el.scrollLeft > 2,
        right: el.scrollLeft + el.clientWidth < el.scrollWidth - 2,
      });
      updateBackdrop();
    };
    const wheel = (e: WheelEvent) => {
      if (el.scrollWidth > el.clientWidth && Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
        e.preventDefault();
        el.scrollLeft += e.deltaY;
      }
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    el.addEventListener("scroll", measure);
    el.addEventListener("wheel", wheel, { passive: false });
    return () => {
      observer.disconnect();
      el.removeEventListener("scroll", measure);
      el.removeEventListener("wheel", wheel);
    };
  }, [activeId, order, updateBackdrop]);
  // biome-ignore lint/correctness/useExhaustiveDependencies: selection and insertion require scrolling the committed DOM
  useLayoutEffect(() => {
    const el = scroller.current,
      tab = el?.querySelector<HTMLElement>('[data-active="true"]');
    if (!el || !tab) return;
    const start = tab.offsetLeft,
      end = start + tab.offsetWidth;
    if (start < el.scrollLeft)
      el.scrollTo({ behavior: reduce ? "instant" : "smooth", left: start });
    else if (end > el.scrollLeft + el.clientWidth)
      el.scrollTo({ behavior: reduce ? "instant" : "smooth", left: end - el.clientWidth });
  }, [activeId, reduce, sessions.length]);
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
        data-left={edges.left}
        data-right={edges.right}
        layoutScroll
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
              dragListener={!session.pinned && !renaming}
              exit={{ opacity: 0, scale: reduce ? 1 : 0.92 }}
              initial={{ opacity: 0, scale: reduce ? 1 : 0.92 }}
              key={session.id}
              onUpdate={session.id === activeId ? updateBackdrop : undefined}
              transition={{ duration: reduce ? 0 : 0.2, ease: [0.4, 0, 0.2, 1] }}
              value={session.id}
            >
              {renaming === session.id ? (
                <RenameField
                  onFinish={(title) => {
                    if (title) onRename(session.id, title);
                    setRenaming(null);
                    focus(session.id);
                  }}
                  title={session.title}
                />
              ) : (
                <>
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <button
                        aria-controls="workspace-panel"
                        aria-selected={session.id === activeId}
                        className={styles.select}
                        data-tab-id={session.id}
                        onAuxClick={(e) => {
                          if (e.button === 1 && !session.pinned) {
                            e.preventDefault();
                            onClose(session.id);
                          }
                        }}
                        onClick={() => onSelect(session.id)}
                        onDoubleClick={() => {
                          if (!session.pinned) setRenaming(session.id);
                        }}
                        onKeyDown={(e) => {
                          const at = ids.indexOf(session.id);
                          if (e.altKey && (e.key === "ArrowLeft" || e.key === "ArrowRight")) {
                            e.preventDefault();
                            const to = at + (e.key === "ArrowLeft" ? -1 : 1);
                            if (session.pinned || to < 1 || to >= ids.length) return;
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
                          } else if (!session.pinned && e.key === "F2") {
                            e.preventDefault();
                            setRenaming(session.id);
                          }
                        }}
                        role="tab"
                        tabIndex={session.id === activeId ? 0 : -1}
                        type="button"
                      >
                        {session.pinned && <Icon.home className="size-4 shrink-0" />}
                        <span className="truncate">{session.title}</span>
                      </button>
                    </TooltipTrigger>
                    <TooltipContent>{session.title}</TooltipContent>
                  </Tooltip>
                  {!session.pinned && (
                    <Button
                      aria-label={`Close ${session.title}`}
                      className={cn(styles.close, "shrink-0")}
                      onClick={() => onClose(session.id)}
                      onPointerDown={(e) => e.stopPropagation()}
                      size="icon-xs"
                      variant="ghost"
                    >
                      <Icon.close />
                    </Button>
                  )}
                </>
              )}
            </Reorder.Item>
          ))}
        </AnimatePresence>
      </Reorder.Group>
      <Button
        aria-label="New workspace tab"
        className="mb-1 shrink-0"
        onClick={onNew}
        size="icon-sm"
        variant="ghost"
      >
        <Icon.add />
      </Button>
    </div>
  );
}
function RenameField({ title, onFinish }: { title: string; onFinish: (title?: string) => void }) {
  const field = useRef<HTMLInputElement>(null),
    done = useRef(false);
  useEffect(() => {
    field.current?.focus();
    field.current?.select();
  }, []);
  const finish = (save: boolean) => {
    if (done.current) return;
    done.current = true;
    onFinish(save ? field.current?.value.trim() : undefined);
  };
  return (
    <input
      aria-label="Tab title"
      className="m-1 min-w-0 flex-1 rounded-sm border border-border bg-card px-2 text-sm"
      defaultValue={title}
      maxLength={100}
      onBlur={() => finish(true)}
      onKeyDown={(e) => {
        e.stopPropagation();
        if (e.key === "Enter" || e.key === "Escape") {
          e.preventDefault();
          finish(e.key === "Enter");
        }
      }}
      ref={field}
    />
  );
}
