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

import HuggingFace from "@lobehub/icons/es/HuggingFace/components/Color";

import { ChatCitationDraft } from "@/components/ai-components/chat-inline-citation";
import { getModelProviderInfo, getProviderIcon } from "@/components/model-provider-chip";
import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { integrationLogo } from "@/components/traces/trace-source-chip";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { useMentionEntities } from "@/hooks/use-mention-entities";
import {
  editMentionRanges,
  type MentionEntity,
  type MentionRange,
  type SourceGroup,
  sourceGroups,
} from "@/lib/entity-mentions";
import { entityTones } from "@/lib/entity-tones";
import { cn } from "@/lib/utils";

const entityIcons = {
  Agents: Icon.agent,
  Benchmarks: Icon.trophy,
  Capabilities: Icon.gitBranch,
  Datasets: Icon.dataset,
  "Deployed models": Icon.inference,
  Evaluations: Icon.eval,
  Integrations: Icon.integrations,
  Observability: Icon.observability,
  "Training runs": Icon.training,
};

const tones = {
  Agents: entityTones.agent,
  Benchmarks: entityTones.benchmark,
  Capabilities: entityTones.capability,
  Datasets: entityTones.dataset,
  "Deployed models": entityTones.model,
  Evaluations: entityTones.evalRun,
  Integrations: entityTones.integration,
  Observability: entityTones.trace,
  "Training runs": entityTones.job,
};

export function SourceIcon({
  group,
  entity,
}: {
  group: keyof typeof entityIcons;
  entity: MentionEntity | null;
}) {
  const Glyph = entityIcons[group];
  const Provider = entity?.model && getProviderIcon(getModelProviderInfo(entity.model).id);
  const source = entity?.source;
  const brand =
    source === "huggingface" ? (
      <HuggingFace size={16} />
    ) : source === "slack" ? (
      <img
        alt=""
        className="size-4"
        src="https://a.slack-edge.com/80588/marketing/img/icons/icon_slack_hash_colored.png"
      />
    ) : source ? (
      integrationLogo(source, "size-4")
    ) : null;
  return (
    <span
      aria-hidden="true"
      className={cn(
        "grid size-6 shrink-0 place-items-center rounded-sm",
        brand || Provider ? "bg-foreground/5 text-foreground" : tones[group]
      )}
    >
      {brand ??
        (Provider ? (
          <Provider size={16} />
        ) : entity?.icon ? (
          <AgentIdentityIcon className="size-4" name={entity.icon} />
        ) : (
          <Glyph className="size-4" />
        ))}
    </span>
  );
}

const skills = [
  {
    group: "Observability",
    label: "Investigate traces",
    prompt: "Investigate recurring failures in recent traces and identify the affected requests. ",
  },
  {
    group: "Datasets",
    label: "Prepare data",
    prompt: "Prepare and validate a dataset from the following sources: ",
  },
  {
    group: "Benchmarks",
    label: "Build a benchmark",
    prompt: "Build a benchmark with representative cases and scoring criteria for ",
  },
  {
    group: "Evaluations",
    label: "Compare models",
    prompt: "Compare candidate models against the current model on the same held-out data for ",
  },
  { group: "Training runs", label: "Train a model", prompt: "Train a candidate model using " },
] as const;

type Option =
  | { kind: "group"; group: SourceGroup }
  | { kind: "source"; group: SourceGroup; entity: MentionEntity }
  | { kind: "skill"; skill: (typeof skills)[number] };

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
  const [position, setPosition] = useState({ bottom: 0, left: 0, maxHeight: 360, width: 0 });
  const pending = useRef<number | null>(null);
  const id = useId();
  const [group, setGroup] = useState<SourceGroup | null>(null);
  const prefix = value.slice(0, caret ?? 0);
  const trigger = Array.from(prefix.matchAll(/(?:^|\s)([@/])/g)).at(-1);
  const start = trigger ? (trigger.index ?? 0) + trigger[0].length - 1 : -1;
  const isSkill = trigger?.[1] === "/";
  const raw = prefix.slice(start + 1);
  const query = raw.trim();
  const open =
    !props.disabled &&
    !!trigger &&
    !raw.includes("\n") &&
    start !== dismissed &&
    !references.some((r) => start >= r.start && start < r.end);
  const browse = !isSkill && !group && !query;
  const catalogue = useMentionEntities(
    projectId,
    open && !isSkill && !browse ? query : null,
    group
  );
  const rows: Option[] = isSkill
    ? skills
        .filter((s) => s.label.toLowerCase().includes(query.toLowerCase()))
        .map((skill) => ({ kind: "skill", skill }))
    : browse
      ? sourceGroups.map((group) => ({ group, kind: "group" }))
      : catalogue.sections.flatMap((section) =>
          section.items.map((entity) => ({ entity, group: section.group, kind: "source" as const }))
        );
  const selected = Math.max(0, Math.min(active, rows.length - 1));
  useLayoutEffect(() => {
    if (!open) {
      setGroup(null);
      setActive(0);
    }
  }, [open]);
  useLayoutEffect(() => {
    if (pending.current !== null) {
      field.current?.setSelectionRange(pending.current, pending.current);
      pending.current = null;
    }
  });
  useLayoutEffect(() => {
    if (!open || !field.current) return;
    const frame = field.current.closest("[data-slot=prompt-input-frame]") ?? field.current;
    const place = () => {
      const box = frame.getBoundingClientRect();
      const width = Math.min(box.width, 352, window.innerWidth - 16);
      setPosition({
        bottom: window.innerHeight - box.top + 8,
        left: Math.max(8, Math.min(box.left, window.innerWidth - width - 8)),
        maxHeight: Math.min(360, Math.max(0, box.top - 16)),
        width,
      });
    };
    place();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(place);
    observer?.observe(frame);
    if (frame.parentElement?.parentElement) observer?.observe(frame.parentElement.parentElement);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      observer?.disconnect();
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
  const pick = (row: Option) => {
    if (row.kind === "group") {
      setGroup(row.group);
      setActive(0);
      return;
    }
    if (row.kind === "skill") {
      replace(start, caret!, row.skill.prompt);
      return;
    }
    const { entity } = row;
    const end = caret!;
    replace(start, value[end] === " " ? end + 1 : end, `@${entity.label} `, entity);
    setDismissed(start);
    onMention?.(entity);
  };
  const hasMentions = references.length > 0;
  const inputClass = cn(className, hasMentions && "leading-6");
  return (
    <div className="relative min-w-0">
      <ChatCitationDraft className={inputClass} ranges={references} ref={mirror} text={value} />
      <textarea
        {...props}
        aria-activedescendant={open && rows.length ? `${id}-${selected}` : undefined}
        aria-autocomplete="list"
        aria-controls={open ? id : undefined}
        aria-expanded={open}
        autoCorrect={hasMentions ? "off" : props.autoCorrect}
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
          if (open && group && !query && (event.key === "Backspace" || event.key === "ArrowLeft")) {
            event.preventDefault();
            setGroup(null);
            setActive(sourceGroups.indexOf(group));
            return;
          }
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
          if (
            open &&
            (event.key === "Enter" || (event.key === "Tab" && !event.shiftKey && rows.length > 0))
          ) {
            event.preventDefault();
            event.stopPropagation();
            if (!event.repeat && rows.length) pick(rows[selected]);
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
        spellCheck={hasMentions ? false : props.spellCheck}
        value={value}
      />
      {open &&
        createPortal(
          <div
            aria-label={isSkill ? "Skills" : "Sources"}
            className="fixed z-[100] overflow-y-auto overscroll-contain rounded-md border border-border bg-popover p-1.5 text-popover-foreground"
            id={id}
            onMouseDown={(event) => event.preventDefault()}
            role="listbox"
            style={position}
          >
            <div className="sticky top-0 z-10 flex h-7 items-center gap-1 bg-popover px-2 text-xs font-medium text-muted-foreground">
              {group && !isSkill ? (
                <button
                  aria-label="All sources"
                  className="flex items-center gap-1 hover:text-foreground"
                  onClick={() => {
                    setGroup(null);
                    setActive(0);
                  }}
                  type="button"
                >
                  <Icon.chevronLeft className="size-3.5" />
                  {group}
                </button>
              ) : isSkill ? (
                "Skills"
              ) : (
                "Sources"
              )}
              {catalogue.loading && <Spinner className="ml-auto" size="sm" />}
            </div>
            {rows.map((row, index) => {
              const entity = row.kind === "source" ? row.entity : null;
              const category = row.kind === "skill" ? row.skill.group : row.group;
              const label =
                row.kind === "skill"
                  ? row.skill.label
                  : row.kind === "group"
                    ? row.group
                    : row.entity.label;
              const previous = rows[index - 1];
              const heading =
                row.kind === "source" &&
                !group &&
                (previous?.kind !== "source" || previous.group !== row.group);
              const detail =
                entity?.status ??
                (entity?.id === entity?.source ? undefined : entity?.id.slice(0, 8));
              return (
                <div key={entity?.href ?? label}>
                  {heading && (
                    <p className="px-2 pt-2 pb-1 text-xs text-muted-foreground">{row.group}</p>
                  )}
                  <button
                    aria-label={
                      entity ? [label, entity.group, detail].filter(Boolean).join(", ") : label
                    }
                    aria-selected={index === selected}
                    className={cn(
                      "flex h-8.5 w-full items-center gap-2.5 rounded-sm px-2 text-left text-sm",
                      selected === index && "bg-foreground/10"
                    )}
                    id={`${id}-${index}`}
                    onClick={() => pick(row)}
                    onMouseMove={() => setActive(index)}
                    role="option"
                    tabIndex={-1}
                    title={label}
                    type="button"
                  >
                    <SourceIcon entity={entity} group={category} />
                    <span className="min-w-0 flex-1 truncate">{label}</span>
                    {row.kind === "group" && row.group === "Integrations" && (
                      <span aria-hidden="true" className="flex items-center gap-2">
                        {integrationLogo("langfuse", "size-4")}
                        {integrationLogo("langsmith", "size-3.5 text-cat-2")}
                        <HuggingFace size={16} />
                      </span>
                    )}
                    {row.kind === "group" ? (
                      <Icon.chevronRight className="size-3.5 text-muted-foreground" />
                    ) : (
                      detail && (
                        <span
                          className={cn(
                            "text-xs text-muted-foreground",
                            entity?.status && "capitalize"
                          )}
                        >
                          {detail}
                        </span>
                      )
                    )}
                  </button>
                </div>
              );
            })}
            {!isSkill &&
              !browse &&
              catalogue.sections
                .filter((section) => section.error)
                .map((section) => (
                  <p className="p-2 text-xs text-destructive" key={section.group}>
                    Couldn’t load {section.group.toLowerCase()}.
                  </p>
                ))}
            {!rows.length &&
              !catalogue.loading &&
              !catalogue.sections.some((section) => section.error) && (
                <p className="p-2 text-xs text-muted-foreground">
                  {group === "Integrations" && !query
                    ? "No active integrations"
                    : isSkill
                      ? "No matching skills"
                      : "No matching sources"}
                </p>
              )}
          </div>,
          document.body
        )}
    </div>
  );
}
