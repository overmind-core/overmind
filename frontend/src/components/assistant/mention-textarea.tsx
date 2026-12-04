import {
  type ComponentProps,
  type ReactNode,
  type Ref,
  useId,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";

import { Icon } from "@/components/ui/icons";
import { useMentionEntities } from "@/hooks/use-mention-entities";
import { editMentionRanges, type MentionEntity, type MentionRange } from "@/lib/entity-mentions";
import { cn } from "@/lib/utils";

const ICONS: Record<string, (typeof Icon)[keyof typeof Icon]> = {
  Benchmarks: Icon.trophy,
  Capabilities: Icon.capability,
  Datasets: Icon.dataset,
  Evaluations: Icon.eval,
};

/** The text with its mentions highlighted, drawn under a transparent textarea. */
function Mirror({
  ref,
  text,
  ranges,
  className,
}: {
  ref: Ref<HTMLDivElement>;
  text: string;
  ranges: MentionRange[];
  className?: string;
}) {
  const parts: { text: string; mention: boolean }[] = [];
  let at = 0;
  for (const range of [...ranges].sort((a, b) => a.start - b.start)) {
    parts.push({ mention: false, text: text.slice(at, range.start) });
    parts.push({ mention: true, text: text.slice(range.start, range.end) });
    at = range.end;
  }
  parts.push({ mention: false, text: `${text.slice(at)}​` });
  return (
    <div
      aria-hidden="true"
      className={cn(
        className,
        "pointer-events-none absolute inset-0 overflow-hidden whitespace-pre-wrap break-words"
      )}
      ref={ref}
    >
      {parts.map((part, index) => (
        <span className={part.mention ? "rounded-xs bg-info/15 text-info" : undefined} key={index}>
          {part.text}
        </span>
      ))}
    </div>
  );
}

export type LocalMention = MentionEntity & { icon: ReactNode };

/** A textarea where `@` searches the project's evaluations, benchmarks, datasets and
 *  capabilities, or the given records instead; a picked record is kept as a mention of that
 *  exact record. */
export function MentionTextarea({
  projectId,
  local,
  overlay,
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
  /** Records to mention in place of the project's, filtered here by label. */
  local?: LocalMention[];
  /** Drawn over the field, inside its box. */
  overlay?: ReactNode;
  value: string;
  onValueChange: (text: string) => void;
  references: MentionRange[];
  onReferencesChange: (ranges: MentionRange[]) => void;
  onMention?: (entity: MentionEntity) => void;
}) {
  const field = useRef<HTMLTextAreaElement>(null);
  const mirror = useRef<HTMLDivElement>(null);
  // The textarea scrolls to its caret; the highlighted text under it scrolls with it.
  const syncScroll = () => {
    if (mirror.current && field.current) mirror.current.scrollTop = field.current.scrollTop;
  };
  useLayoutEffect(syncScroll);
  useImperativeHandle(ref, () => field.current as HTMLTextAreaElement, []);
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
  const query = open && match ? match[1] : null;
  const searched = useMentionEntities(projectId, local ? null : query);
  const catalogue = local
    ? {
        loading: false,
        sections: [
          {
            error: false,
            group: local[0]?.group ?? "",
            items: local
              .filter((item) => item.label.toLowerCase().includes((query ?? "").toLowerCase()))
              .slice(0, 8),
          },
        ],
      }
    : searched;
  const icons = new Map(local?.map((item) => [item.id, item.icon]));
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
      const box = field.current?.getBoundingClientRect();
      if (!box) return;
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
  const replace = (from: number, to: number, insert: string, entity?: MentionEntity) => {
    const next = value.slice(0, from) + insert + value.slice(to);
    const ranges = editMentionRanges(value, next, references, from + insert.length);
    if (entity) ranges.push({ end: from + entity.label.length + 1, entity, start: from });
    pending.current = from + insert.length;
    onReferencesChange(ranges.sort((a, b) => a.start - b.start));
    onValueChange(next);
    setCaret(pending.current);
    field.current?.focus();
  };
  const pick = (entity: MentionEntity) => {
    if (caret === null) return;
    replace(start, caret, `@${entity.label} `, entity);
    setDismissed(start);
    onMention?.(entity);
  };
  return (
    <div className="relative min-w-0">
      <Mirror className={className} ranges={references} ref={mirror} text={value} />
      <textarea
        {...props}
        aria-activedescendant={open && rows.length ? `${id}-${selected}` : undefined}
        aria-autocomplete="list"
        aria-controls={open ? id : undefined}
        aria-expanded={open}
        className={cn(className, "relative text-transparent caret-foreground selection:bg-info/20")}
        onBlur={(event) => {
          setCaret(null);
          props.onBlur?.(event);
        }}
        onChange={(event) => {
          onReferencesChange(
            editMentionRanges(value, event.target.value, references, event.target.selectionEnd)
          );
          onValueChange(event.target.value);
          setCaret(event.target.selectionStart);
          setActive(0);
          setDismissed(null);
        }}
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing) return;
          if (open && event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            setDismissed(start);
            return;
          }
          if (open && (event.key === "ArrowDown" || event.key === "ArrowUp") && rows.length) {
            event.preventDefault();
            setActive(
              (selected + (event.key === "ArrowDown" ? 1 : -1) + rows.length) % rows.length
            );
            return;
          }
          if (open && (event.key === "Enter" || event.key === "Tab")) {
            event.preventDefault();
            if (rows.length) pick(rows[selected]);
            return;
          }
          const node = event.currentTarget;
          if (
            node.selectionStart === node.selectionEnd &&
            (event.key === "Backspace" || event.key === "Delete")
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
          syncScroll();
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
      {overlay}
      {open &&
        createPortal(
          <div
            aria-label="Mention a record"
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
                  const Glyph = ICONS[entity.group] ?? Icon.link;
                  const icon = icons.get(entity.id);
                  return (
                    <button
                      aria-selected={selected === index}
                      className={cn(
                        "flex h-7 w-full items-center gap-1.5 rounded-sm px-2 text-left text-xs",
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
                      {icon ?? <Glyph className="size-4 shrink-0 text-info" />}
                      <span className="min-w-0 flex-1 truncate">{entity.label}</span>
                      {!local && (
                        <span className="text-muted-foreground">{entity.id.slice(0, 8)}</span>
                      )}
                    </button>
                  );
                })}
                {section.items.length === 20 && (
                  <p className="px-2 text-xs text-muted-foreground">
                    First 20 shown · type to narrow
                  </p>
                )}
                {section.error && (
                  <p className="px-2 text-xs text-destructive">
                    Couldn’t load {section.group.toLowerCase()}.
                  </p>
                )}
              </div>
            ))}
            {catalogue.loading && <p className="p-2 text-xs text-muted-foreground">Searching…</p>}
            {!rows.length && !catalogue.loading && (
              <p className="p-2 text-xs text-muted-foreground">No matching records</p>
            )}
          </div>,
          document.body
        )}
    </div>
  );
}
