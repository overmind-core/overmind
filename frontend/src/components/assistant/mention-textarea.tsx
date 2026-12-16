// Adapted from https://www.aisdkagents.com/ai-components/mention-menu
import {
  type ComponentProps,
  type Ref,
  useId,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";

import { ChatCitationDraft } from "@/components/ai-components/chat-inline-citation";
import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { useMentionEntities } from "@/hooks/use-mention-entities";
import { editMentionRanges, type MentionEntity, type MentionRange } from "@/lib/entity-mentions";
import { cn } from "@/lib/utils";

const entityIcons = {
  Agents: Icon.agent,
  Benchmarks: Icon.trophy,
  Capabilities: Icon.capability,
  Datasets: Icon.dataset,
  Evaluations: Icon.eval,
};

const agentStatusLabel: Record<string, string> = {
  blocked: "Blocked",
  failed: "Failed",
  paused: "Paused",
  queued: "Queued",
  ready: "Ready",
  running: "Running",
  waiting: "Waiting",
};

export function MentionTextarea({
  projectId,
  references,
  onReferencesChange,
  onMention,
  ref,
  value,
  onValueChange,
  onKeyDown,
  className,
  ...props
}: Omit<ComponentProps<"textarea">, "ref" | "value" | "onChange"> & {
  ref?: Ref<HTMLTextAreaElement>;
  projectId: string;
  value: string;
  onValueChange: (text: string) => void;
  references: MentionRange[];
  onReferencesChange: (ranges: MentionRange[]) => void;
  onMention?: (entity: MentionEntity) => void;
}) {
  const field = useRef<HTMLTextAreaElement>(null),
    mirror = useRef<HTMLDivElement>(null);
  useImperativeHandle(ref, () => field.current!, []);
  const [caret, setCaret] = useState<number | null>(null);
  const [dismissed, setDismissed] = useState<number | null>(null);
  const [active, setActive] = useState(0);
  const [position, setPosition] = useState({ bottom: 0, left: 0, width: 0 });
  const pending = useRef<number | null>(null);
  const id = useId();
  const match = caret === null ? null : /(?:^|\s)@([^@\n]*)$/.exec(value.slice(0, caret));
  const start = match && caret !== null ? caret - match[1].length - 1 : -1;
  const open =
    !props.disabled &&
    !!match &&
    start !== dismissed &&
    !references.some((r) => start >= r.start && start < r.end);
  const catalogue = useMentionEntities(projectId, open ? match![1] : null);
  const rows = catalogue.sections.flatMap((section) => section.items);
  const selected = Math.max(0, Math.min(active, rows.length - 1));
  useLayoutEffect(() => {
    if (pending.current !== null) {
      field.current?.setSelectionRange(pending.current, pending.current);
      pending.current = null;
    }
  });
  useLayoutEffect(() => {
    if (!open || !field.current) return;
    const place = () => {
      const box = field.current!.getBoundingClientRect();
      setPosition({
        bottom: window.innerHeight - box.top + 8,
        left: Math.min(box.left, window.innerWidth - Math.min(box.width, 320) - 8),
        width: Math.min(box.width, 320),
      });
    };
    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [open]);
  useLayoutEffect(() => {
    if (open) document.getElementById(`${id}-${selected}`)?.scrollIntoView({ block: "nearest" });
  }, [open, selected, id]);
  const change = (next: string, ranges: MentionRange[]) => {
    onReferencesChange(ranges);
    onValueChange(next);
  };
  const replace = (from: number, to: number, insert: string, entity?: MentionEntity) => {
    const next = value.slice(0, from) + insert + value.slice(to);
    const ranges = editMentionRanges(value, next, references);
    if (entity) ranges.push({ end: from + entity.label.length + 1, entity, start: from });
    pending.current = from + insert.length;
    change(
      next,
      ranges.sort((a, b) => a.start - b.start)
    );
    setCaret(pending.current);
    field.current?.focus();
  };
  const pick = (entity: MentionEntity) => {
    replace(start, caret!, `@${entity.label} `, entity);
    setDismissed(start);
    onMention?.(entity);
  };
  const inputClass = cn(className, references.length > 0 && "leading-6");
  return (
    <div className="relative min-w-0">
      <ChatCitationDraft className={inputClass} ranges={references} ref={mirror} text={value} />
      <textarea
        {...props}
        aria-activedescendant={open && rows.length ? `${id}-${selected}` : undefined}
        aria-autocomplete="list"
        aria-controls={open ? id : undefined}
        aria-expanded={open}
        className={cn(
          inputClass,
          "relative text-transparent caret-foreground selection:bg-info/20"
        )}
        onBlur={(event) => {
          setCaret(null);
          props.onBlur?.(event);
        }}
        onChange={(event) => {
          onReferencesChange(editMentionRanges(value, event.target.value, references));
          onValueChange(event.target.value);
          setCaret(event.target.selectionStart);
          setActive(0);
          setDismissed(null);
        }}
        onFocus={(event) => {
          setCaret(event.currentTarget.selectionStart);
          props.onFocus?.(event);
        }}
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing) return;
          if (open && event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            setDismissed(start);
            return;
          }
          if (open && ["ArrowDown", "ArrowUp"].includes(event.key) && rows.length) {
            event.preventDefault();
            setActive(
              (selected + (event.key === "ArrowDown" ? 1 : -1) + rows.length) % rows.length
            );
            return;
          }
          if (open && ["Enter", "Tab"].includes(event.key)) {
            event.preventDefault();
            if (rows.length) pick(rows[selected]);
            return;
          }
          const node = event.currentTarget;
          if (
            node.selectionStart === node.selectionEnd &&
            ["Backspace", "Delete"].includes(event.key)
          ) {
            const range = references.find((r) =>
              event.key === "Backspace"
                ? r.end === node.selectionStart
                : r.start === node.selectionStart
            );
            if (range) {
              event.preventDefault();
              replace(range.start, range.end, "");
              return;
            }
          }
          onKeyDown?.(event);
        }}
        onScroll={(event) => {
          if (mirror.current) mirror.current.scrollTop = event.currentTarget.scrollTop;
          props.onScroll?.(event);
        }}
        onSelect={(event) => {
          const node = event.currentTarget;
          setCaret(node.selectionStart === node.selectionEnd ? node.selectionStart : null);
          props.onSelect?.(event);
        }}
        ref={field}
        role="combobox"
        value={value}
      />
      {open &&
        createPortal(
          <div
            aria-label="Mention an entity"
            className="fixed z-[100] max-h-[min(320px,45vh)] overflow-y-auto rounded-md border border-border bg-popover p-1.5 text-popover-foreground"
            id={id}
            onMouseDown={(event) => event.preventDefault()}
            role="listbox"
            style={position}
          >
            {catalogue.sections.map((section) => (
              <div aria-label={section.group} key={section.group} role="group">
                {(section.items.length > 0 || section.error) && (
                  <p className="px-2 pt-2 pb-1 text-xs text-muted-foreground">{section.group}</p>
                )}
                {section.items.map((entity) => {
                  const index = rows.indexOf(entity);
                  const EntityIcon =
                    entityIcons[entity.group as keyof typeof entityIcons] ?? Icon.link;
                  return (
                    <button
                      aria-label={`${entity.label}, ${entity.group}, ${entity.status ?? entity.id.slice(0, 8)}`}
                      aria-selected={selected === index}
                      className={cn(
                        "flex w-full items-center h-7 gap-2 rounded-sm px-2 text-left text-xs",
                        selected === index && "bg-accent"
                      )}
                      id={`${id}-${index}`}
                      key={`${entity.group}:${entity.id}`}
                      onClick={() => pick(entity)}
                      onMouseMove={() => setActive(index)}
                      role="option"
                      tabIndex={-1}
                      type="button"
                    >
                      {entity.group === "Agents" && entity.icon ? (
                        <AgentIdentityIcon
                          className="size-4 shrink-0 text-foreground"
                          name={entity.icon}
                        />
                      ) : (
                        <EntityIcon className="size-4 shrink-0 text-info" />
                      )}
                      <span className="min-w-0 flex-1 truncate">{entity.label}</span>
                      {entity.group === "Agents" ? (
                        <span
                          className={cn(
                            "inline-flex shrink-0 items-center gap-1 text-xs",
                            (entity.status === "running" || entity.status === "queued") &&
                              "text-info",
                            (entity.status === "blocked" || entity.status === "failed") &&
                              "text-warning",
                            (!entity.status ||
                              entity.status === "ready" ||
                              entity.status === "paused") &&
                              "text-muted-foreground"
                          )}
                        >
                          {(entity.status === "running" || entity.status === "queued") && (
                            <Spinner size="sm" />
                          )}
                          {agentStatusLabel[entity.status ?? "ready"] ?? entity.status}
                        </span>
                      ) : (
                        <span className="text-xs text-muted-foreground">
                          {entity.id.slice(0, 8)}
                        </span>
                      )}
                    </button>
                  );
                })}
                {section.error && (
                  <p className="px-2 text-xs text-destructive">
                    Couldn’t load {section.group.toLowerCase()}.
                  </p>
                )}
              </div>
            ))}
            {catalogue.loading && <p className="p-2 text-xs text-muted-foreground">Searching…</p>}
            {!rows.length && !catalogue.loading && (
              <p className="p-2 text-xs text-muted-foreground">No matching entities</p>
            )}
          </div>,
          document.body
        )}
    </div>
  );
}
