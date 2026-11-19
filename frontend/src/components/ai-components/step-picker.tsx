// Adapted from AI SDK Agents Step Picker; see NOTICE.md.

import type { CSSProperties, KeyboardEvent, PointerEvent, ReactNode } from "react";
import { useEffect, useId, useRef, useState } from "react";

import { Icon as AppIcon } from "@/components/ui/icons";
import { cn } from "@/lib/utils";
import { ComponentIcon, type IconSvgElement } from "./component-icon";

const AiBrain01Icon = AppIcon.model;
const GitBranchIcon = AppIcon.gitBranch;
const UserSwitchIcon = AppIcon.agent;
const Wrench01Icon = AppIcon.tool;
const Search01Icon = AppIcon.search;
export type StepPickerKind = "model" | "tool" | "condition" | "handoff";

export interface StepPickerItem {
  id: string;
  kind: StepPickerKind;
  title: string;
  description?: string;
  group?: string;
  keywords?: readonly string[];
  icon?: ReactNode;
  disabledReason?: string;
}

const WORD_BREAK = /[\s_\-./]+/;

const rank = (item: StepPickerItem, needle: string): number | null => {
  const title = item.title.toLowerCase();
  if (title.startsWith(needle)) {
    return 0;
  }
  if (title.split(WORD_BREAK).some((word) => word.startsWith(needle))) {
    return 1;
  }
  if (title.includes(needle)) {
    return 2;
  }
  if (item.keywords?.some((keyword) => keyword.toLowerCase().startsWith(needle))) {
    return 3;
  }
  if (item.description?.toLowerCase().includes(needle)) {
    return 4;
  }
  return null;
};

export const filterStepPickerItems = (
  items: readonly StepPickerItem[],
  query: string
): StepPickerItem[] => {
  const needle = query.trim().toLowerCase();
  if (!needle) {
    return [...items];
  }
  const scored: { item: StepPickerItem; score: number; index: number }[] = [];
  for (const [index, item] of items.entries()) {
    const score = rank(item, needle);
    if (score !== null) {
      scored.push({ index, item, score });
    }
  }
  scored.sort((a, b) => a.score - b.score || a.index - b.index);
  return scored.map((entry) => entry.item);
};

export interface StepPickerClassNames {
  root?: string;
  search?: string;
  context?: string;
  list?: string;
  group?: string;
  item?: string;
  icon?: string;
  title?: string;
  description?: string;
  empty?: string;
}

export interface StepPickerProps {
  items: readonly StepPickerItem[];
  onPick: (item: StepPickerItem) => void;
  onClose?: () => void;
  context?: string;
  autoFocus?: boolean;
  placeholder?: string;
  className?: string;
  classNames?: StepPickerClassNames;
  style?: CSSProperties;
}

const THEME_VARS =
  "[--step-picker-model:var(--cat-4)] [--step-picker-tool:var(--cat-1)] [--step-picker-condition:var(--cat-3)] [--step-picker-handoff:var(--cat-2)]";

const TONE_CLASS: Record<StepPickerKind, string> = {
  condition: "[--step-picker-tone:var(--step-picker-condition)]",
  handoff: "[--step-picker-tone:var(--step-picker-handoff)]",
  model: "[--step-picker-tone:var(--step-picker-model)]",
  tool: "[--step-picker-tone:var(--step-picker-tool)]",
};

const KIND_ICON: Record<StepPickerKind, IconSvgElement> = {
  condition: GitBranchIcon,
  handoff: UserSwitchIcon,
  model: AiBrain01Icon,
  tool: Wrench01Icon,
};

interface Section {
  group: string | null;
  items: StepPickerItem[];
}

const toSections = (items: readonly StepPickerItem[]): Section[] => {
  const sections: Section[] = [];
  for (const item of items) {
    const group = item.group ?? null;
    const section = sections.find((entry) => entry.group === group);
    if (section) {
      section.items.push(item);
    } else {
      sections.push({ group, items: [item] });
    }
  }
  return sections;
};

export const StepPicker = ({
  items,
  onPick,
  onClose,
  context,
  autoFocus = false,
  placeholder = "Search steps and tools",
  className,
  classNames,
  style,
}: StepPickerProps) => {
  const baseId = useId();
  const [query, setQuery] = useState("");
  const [picked, setPicked] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  // A list that scrolls under a resting pointer must not move the highlight.
  const pointer = useRef<{ x: number; y: number } | null>(null);

  const searching = query.trim() !== "";
  const visible = filterStepPickerItems(items, query);
  // A search reads as one ranked list. Headings would break the ranking.
  const sections: Section[] = searching ? [{ group: null, items: visible }] : toSections(visible);
  const ordered = sections.flatMap((section) => section.items);
  const active =
    ordered.find((item) => item.id === picked) ??
    ordered.find((item) => !item.disabledReason) ??
    ordered[0];

  useEffect(() => {
    if (!autoFocus) {
      return;
    }
    // Opening from a pointer press: wait for the press to finish.
    const frame = requestAnimationFrame(() => {
      inputRef.current?.focus({ preventScroll: true });
    });
    return () => {
      cancelAnimationFrame(frame);
    };
  }, [autoFocus]);

  const optionId = (item: StepPickerItem) => `${baseId}-${item.id}`;

  const move = (next: StepPickerItem | undefined) => {
    if (!next) {
      return;
    }
    setPicked(next.id);
    // Keyboard moves bring the row into view. Pointer moves never scroll.
    requestAnimationFrame(() => {
      listRef.current
        ?.querySelector(`[data-item="${CSS.escape(next.id)}"]`)
        ?.scrollIntoView({ block: "nearest" });
    });
  };

  const pick = (item: StepPickerItem | undefined) => {
    if (!item || item.disabledReason) {
      return;
    }
    onPick(item);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    // An IME is still composing: Enter confirms the word, not the row.
    if (event.nativeEvent.isComposing) {
      return;
    }
    const index = active ? ordered.indexOf(active) : -1;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      move(ordered[(index + 1) % Math.max(ordered.length, 1)]);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      move(ordered[(index - 1 + ordered.length) % Math.max(ordered.length, 1)]);
    } else if (event.key === "Home" && ordered.length > 0) {
      event.preventDefault();
      move(ordered[0]);
    } else if (event.key === "End" && ordered.length > 0) {
      event.preventDefault();
      move(ordered.at(-1));
    } else if (event.key === "Enter") {
      event.preventDefault();
      pick(active);
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      onClose?.();
    }
  };

  const onPointerMove = (event: PointerEvent<HTMLDivElement>, item: StepPickerItem) => {
    const last = pointer.current;
    pointer.current = { x: event.clientX, y: event.clientY };
    if (last && last.x === event.clientX && last.y === event.clientY) {
      return;
    }
    if (active?.id !== item.id) {
      setPicked(item.id);
    }
  };

  return (
    <div
      className={cn(
        THEME_VARS,
        "flex w-[264px] max-w-full min-w-0 flex-col rounded-md bg-card p-1 text-card-foreground ",
        className,
        classNames?.root
      )}
      data-slot="step-picker"
      style={style}
    >
      <label
        className={cn(
          "flex h-8 min-w-0 flex-none cursor-text items-center gap-2 px-2",
          classNames?.search
        )}
        data-slot="step-picker-search"
      >
        <ComponentIcon
          aria-hidden="true"
          className="size-3.5 flex-none text-muted-foreground"
          icon={Search01Icon}
          strokeWidth={2}
        />
        <input
          aria-activedescendant={active ? optionId(active) : undefined}
          aria-autocomplete="list"
          aria-controls={`${baseId}-list`}
          aria-expanded="true"
          aria-label={placeholder}
          autoCapitalize="off"
          autoComplete="off"
          autoCorrect="off"
          className="h-full min-w-0 flex-1 border-0 bg-transparent p-0 text-xs leading-none text-card-foreground outline-none placeholder:text-muted-foreground"
          onChange={(event) => {
            setQuery(event.target.value);
            setPicked(null);
            if (listRef.current) {
              listRef.current.scrollTop = 0;
            }
          }}
          onKeyDown={onKeyDown}
          placeholder={placeholder}
          ref={inputRef}
          role="combobox"
          spellCheck={false}
          type="text"
          value={query}
        />
      </label>

      <div
        aria-label="Steps"
        className={cn(
          "flex max-h-[296px] min-h-0 flex-col overflow-y-auto overscroll-contain border-t border-border/70 pt-1 [scrollbar-width:thin]",
          classNames?.list
        )}
        data-slot="step-picker-list"
        id={`${baseId}-list`}
        ref={listRef}
        role="listbox"
      >
        {context && !searching ? (
          <div
            className={cn(
              "flex-none truncate px-2 pt-1 pb-1.5 text-xs leading-4 text-muted-foreground",
              classNames?.context
            )}
            data-slot="step-picker-context"
            title={context}
          >
            {context}
          </div>
        ) : null}

        {sections.map((section) => (
          <div
            aria-label={section.group ?? undefined}
            className="flex flex-none flex-col"
            key={section.group ?? ""}
            role={section.group ? "group" : undefined}
          >
            {section.group ? (
              <div
                aria-hidden="true"
                className={cn(
                  "px-2 pt-1.5 pb-1 text-xs leading-none font-medium text-muted-foreground",
                  classNames?.group
                )}
                data-slot="step-picker-group"
              >
                {section.group}
              </div>
            ) : null}
            {section.items.map((item) => {
              const isActive = active?.id === item.id;
              const disabled = Boolean(item.disabledReason);
              return (
                // biome-ignore lint/a11y/useKeyWithClickEvents: The focused combobox owns option keyboard navigation.
                <div
                  aria-disabled={disabled || undefined}
                  aria-selected={isActive}
                  className={cn(
                    TONE_CLASS[item.kind],
                    "flex min-w-0 flex-none cursor-pointer items-center gap-2 rounded-md px-2 py-1.5 select-none",
                    isActive && "bg-accent",
                    disabled && "cursor-default",
                    classNames?.item
                  )}
                  data-active={isActive ? "true" : undefined}
                  data-item={item.id}
                  data-kind={item.kind}
                  data-slot="step-picker-item"
                  id={optionId(item)}
                  key={item.id}
                  onClick={() => {
                    pick(item);
                  }}
                  // A press on a row must not take focus from the field.
                  onMouseDown={(event) => {
                    event.preventDefault();
                  }}
                  onPointerMove={(event) => {
                    onPointerMove(event, item);
                  }}
                  role="option"
                  tabIndex={-1}
                >
                  <span
                    className={cn(
                      "inline-flex size-6 flex-none items-center justify-center rounded-md [&_img]:size-full [&_img]:rounded-md [&_img]:object-cover [&_svg]:size-3.5",
                      item.icon
                        ? "bg-muted "
                        : "bg-[color-mix(in_oklab,var(--step-picker-tone)_14%,var(--card))] text-(--step-picker-tone) ",
                      disabled && "opacity-50",
                      classNames?.icon
                    )}
                    data-slot="step-picker-icon"
                  >
                    {item.icon ?? (
                      <ComponentIcon
                        aria-hidden="true"
                        icon={KIND_ICON[item.kind]}
                        strokeWidth={2}
                      />
                    )}
                  </span>
                  <span className="flex min-w-0 flex-1 flex-col">
                    <span
                      className={cn(
                        "truncate text-xs leading-4 font-medium ",
                        disabled && "text-muted-foreground",
                        classNames?.title
                      )}
                      data-slot="step-picker-title"
                    >
                      {item.title}
                    </span>
                    {(item.disabledReason ?? item.description) ? (
                      <span
                        className={cn(
                          "truncate text-xs leading-4 text-muted-foreground",
                          classNames?.description
                        )}
                        data-slot="step-picker-description"
                        title={item.disabledReason ?? item.description}
                      >
                        {item.disabledReason ?? item.description}
                      </span>
                    ) : null}
                  </span>
                </div>
              );
            })}
          </div>
        ))}

        {ordered.length === 0 ? (
          <div
            className={cn(
              "flex-none px-2 py-3 text-xs leading-4 text-pretty text-muted-foreground",
              classNames?.empty
            )}
            data-slot="step-picker-empty"
          >
            {searching ? (
              <>
                No step matches{" "}
                <span className="text-card-foreground">&ldquo;{query.trim()}&rdquo;</span>.
              </>
            ) : (
              "No steps to add yet."
            )}
          </div>
        ) : null}
      </div>
    </div>
  );
};
