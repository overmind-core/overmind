import { type ReactNode, useEffect, useRef, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import apiClient from "@/client";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useDebouncedValue } from "@/hooks/use-debounced-value";
import { cn } from "@/lib/utils";
import type { EvalCriterion, JudgeOption } from "@/openapi";
import { type RunSummary, ScoreChip } from "./run-comparison";

export type Criterion = Omit<EvalCriterion, "options"> & { options?: JudgeOption[] };

const YES_NO: JudgeOption[] = [
  { label: "Yes", score: 1 },
  { label: "No", score: 0 },
];
export const NEW_CRITERION: Record<"llm" | "deterministic", Criterion> = {
  deterministic: { name: "", source: "def evaluate(span):\n    return 1.0", type: "deterministic" },
  llm: { name: "", options: YES_NO, output: "yes_no", source: "", type: "llm" },
};

export function criterionKind(criterion: Criterion) {
  if (criterion.type === "deterministic") return "Python";
  if (criterion.output === "yes_no") return "Yes or no";
  if (criterion.output === "multiple_choice") return `${criterion.options?.length ?? 0} choices`;
  return "Judge";
}

/** The first thing that stops a benchmark saving, or null. Mirrors the API's checks. */
export function saveBlocker(name: string, criteria: Criterion[]): string | null {
  if (!name.trim()) return "Enter a benchmark name.";
  if (!criteria.length) return "Add at least one criterion.";
  const names = new Set<string>();
  for (const [index, criterion] of criteria.entries()) {
    const label = criterion.name.trim();
    if (!label) return `Enter a name for criterion ${index + 1}.`;
    if (names.has(label)) return `Use a unique name for criterion ${index + 1}.`;
    names.add(label);
    if (!criterion.source.trim())
      return criterion.type === "deterministic"
        ? `Enter Python code for “${label}”.`
        : `Enter a judge question for “${label}”.`;
    if (criterion.type === "deterministic") continue;
    const answers = (criterion.options ?? []).map((option) => option.label.trim());
    if (answers.length < 2 || answers.length > 20) return `Add 2 to 20 answers for “${label}”.`;
    if (answers.some((answer) => !answer)) return `Name every answer for “${label}”.`;
    if (new Set(answers).size !== answers.length)
      return `Use distinct answer names for “${label}”.`;
    if ((criterion.options ?? []).some((o) => !(o.score >= 0 && o.score <= 1)))
      return `Enter a score from 0 to 1 for each answer to “${label}”.`;
  }
  return null;
}

function PythonCheck({ source }: { source: string }) {
  const settled = useDebouncedValue(source, 400);
  const check = useQuery({
    enabled: !!settled.trim(),
    queryFn: () =>
      apiClient.evalSets.evalSetsValidatePythonCreate({ pythonSourceRequest: { source: settled } }),
    queryKey: ["python-check", settled],
    staleTime: Number.POSITIVE_INFINITY,
  });
  const text =
    settled !== source || check.isFetching
      ? "Checking Python…"
      : check.error
        ? "Check unavailable"
        : check.data?.valid
          ? "Python checked"
          : check.data?.error;
  return (
    <p
      className={cn(
        "text-xs text-muted-foreground",
        check.data?.valid === false && "text-destructive"
      )}
      role="status"
    >
      {text}
    </p>
  );
}

function Answers({
  criterion,
  onChange,
}: {
  criterion: Criterion;
  onChange?: (next: Criterion) => void;
}) {
  const options = criterion.options ?? [];
  const choice = criterion.output === "multiple_choice";
  const set = (index: number, patch: Partial<JudgeOption>) =>
    onChange?.({
      ...criterion,
      options: options.map((o, i) => (i === index ? { ...o, ...patch } : o)),
    });
  return (
    <div className="space-y-1">
      <div className="grid grid-cols-[1fr_5rem_1.5rem] gap-2 text-xs text-muted-foreground">
        <span>Answer</span>
        <span>Score</span>
      </div>
      {options.map((option, index) => (
        <div className="grid grid-cols-[1fr_5rem_1.5rem] items-center gap-2" key={index}>
          {onChange && choice ? (
            <Input
              aria-label={`Answer ${index + 1}`}
              onChange={(e) => set(index, { label: e.target.value })}
              size="xs"
              value={option.label}
            />
          ) : (
            <span className="truncate text-xs">{option.label}</span>
          )}
          {onChange ? (
            <Input
              aria-label={`Score for ${option.label || `answer ${index + 1}`}`}
              max={1}
              min={0}
              onChange={(e) => set(index, { score: e.target.valueAsNumber })}
              size="xs"
              step={0.1}
              type="number"
              value={Number.isFinite(option.score) ? option.score : ""}
            />
          ) : (
            <span className="text-xs tabular-nums">{option.score}</span>
          )}
          {onChange && choice && (
            <Button
              aria-label={`Remove ${option.label || `answer ${index + 1}`}`}
              disabled={options.length <= 2}
              onClick={() =>
                onChange({ ...criterion, options: options.filter((_, i) => i !== index) })
              }
              size="icon-xs"
              variant="ghost"
            >
              <Icon.close />
            </Button>
          )}
        </div>
      ))}
      {onChange && choice && options.length < 20 && (
        <Button
          onClick={() => onChange({ ...criterion, options: [...options, { label: "", score: 0 }] })}
          size="xs"
          variant="secondary"
        >
          <Icon.add />
          Answer
        </Button>
      )}
    </div>
  );
}

function CriterionBody({
  criterion,
  onChange,
}: {
  criterion: Criterion;
  onChange?: (next: Criterion) => void;
}) {
  if (criterion.type === "deterministic")
    return onChange ? (
      <div className="space-y-1">
        <Textarea
          aria-label="Python"
          className="min-h-32 font-mono text-xs"
          onChange={(e) => onChange({ ...criterion, source: e.target.value })}
          spellCheck={false}
          value={criterion.source}
        />
        <PythonCheck source={criterion.source} />
      </div>
    ) : (
      <pre className="max-h-64 overflow-auto rounded-sm bg-muted p-2 font-mono text-xs">
        {criterion.source}
      </pre>
    );
  return (
    <div className="space-y-3">
      {onChange ? (
        <Textarea
          aria-label="Judge question"
          onChange={(e) => onChange({ ...criterion, source: e.target.value })}
          placeholder="What should the judge ask?"
          value={criterion.source}
        />
      ) : (
        <p className="whitespace-pre-wrap text-sm">{criterion.source || "No question"}</p>
      )}
      {onChange && (
        <div
          aria-label="Answer type"
          className="inline-flex rounded-sm bg-muted p-0.5"
          role="radiogroup"
        >
          {(["yes_no", "multiple_choice"] as const).map((output) => (
            <button
              aria-checked={criterion.output === output}
              className="h-5 rounded-xs px-2.5 text-xs font-medium text-muted-foreground aria-checked:bg-control aria-checked:text-foreground"
              key={output}
              onClick={() =>
                onChange({
                  ...criterion,
                  options:
                    output === "yes_no"
                      ? YES_NO
                      : [
                          { label: "", score: 1 },
                          { label: "", score: 0 },
                        ],
                  output,
                })
              }
              role="radio"
              type="button"
            >
              {output === "yes_no" ? "Yes or no" : "Choice"}
            </button>
          ))}
        </div>
      )}
      {!!criterion.options?.length && <Answers criterion={criterion} onChange={onChange} />}
    </div>
  );
}

// Criteria carry no ids: a row keeps its key across moves, removals and an undo.
let lastKey = 0;
const newKey = () => `criterion-${++lastKey}`;

function Preview({ criterion }: { criterion: Criterion }) {
  return (
    <pre className="whitespace-pre-wrap rounded-sm bg-muted p-2 text-xs leading-relaxed">
      {[
        criterion.source,
        ...(criterion.options ?? []).map((option) => `${option.label}: ${option.score}`),
      ].join("\n")}
    </pre>
  );
}

/** A benchmark's criteria as an accordion; editable when `onChange` is given. */
export function CriteriaCard({
  actions,
  className,
  criteria,
  description,
  footer,
  name,
  onChange,
  onNameChange,
  summary,
}: {
  actions?: ReactNode;
  className?: string;
  criteria: Criterion[];
  description?: ReactNode;
  footer?: ReactNode;
  name: string;
  onChange?: (next: Criterion[]) => void;
  onNameChange?: (name: string) => void;
  summary?: RunSummary;
}) {
  const reduce = useReducedMotion();
  const root = useRef<HTMLDivElement>(null);
  // A change that moves focus names its target; the render after it focuses it.
  const focusNext = useRef<string | null>(null);
  useEffect(() => {
    if (!focusNext.current) return;
    root.current?.querySelector<HTMLElement>(focusNext.current)?.focus({ preventScroll: true });
    focusNext.current = null;
  });
  const [open, setOpen] = useState<number | null>(null);
  const [preview, setPreview] = useState(false);
  const [removed, setRemoved] = useState<{
    criterion: Criterion;
    index: number;
    key: string;
  } | null>(null);
  const [keys, setKeys] = useState(() => criteria.map(newKey));
  // A parent that replaces the criteria (a dialog that loads a set) starts the keys again.
  if (keys.length !== criteria.length) setKeys(criteria.map(newKey));

  const expand = (index: number) => {
    setOpen(index);
    setPreview(false);
    if (onChange) focusNext.current = `[data-title="${index}"]`;
  };
  const update = (index: number, next: Criterion) =>
    onChange?.(criteria.map((c, i) => (i === index ? next : c)));
  const move = (index: number, by: number) => {
    const swap = <T,>(items: T[]) => {
      const next = [...items];
      [next[index], next[index + by]] = [next[index + by], next[index]];
      return next;
    };
    setKeys(swap(keys));
    onChange?.(swap(criteria));
    setOpen(index + by);
  };
  const remove = (index: number) => {
    setRemoved({ criterion: criteria[index], index, key: keys[index] });
    setKeys(keys.filter((_, i) => i !== index));
    onChange?.(criteria.filter((_, i) => i !== index));
    setOpen(null);
    focusNext.current = "[data-undo]";
  };
  const undo = () => {
    if (!removed) return;
    const at = Math.min(removed.index, criteria.length);
    setKeys([...keys.slice(0, at), removed.key, ...keys.slice(at)]);
    onChange?.([...criteria.slice(0, at), removed.criterion, ...criteria.slice(at)]);
    setRemoved(null);
    expand(at);
  };
  const add = (type: "llm" | "deterministic") => {
    setKeys([...keys, newKey()]);
    onChange?.([...criteria, NEW_CRITERION[type]]);
    setRemoved(null);
    expand(criteria.length);
  };

  return (
    <Card
      className={cn(
        "flex min-h-0 flex-col gap-0 overflow-hidden p-0 transition-colors hover:border-muted-foreground",
        className
      )}
      ref={root}
    >
      <div className="flex min-h-8 shrink-0 items-center gap-2 p-3">
        <span className="rounded-sm bg-muted p-1">
          <Icon.checkbox className="size-4 text-muted-foreground" />
        </span>
        {onNameChange ? (
          <Input
            aria-label="Benchmark name"
            onChange={(e) => onNameChange(e.target.value)}
            placeholder="Benchmark name"
            size="xs"
            value={name}
          />
        ) : (
          <h3 className="min-w-0 flex-1 truncate text-sm font-medium">{name}</h3>
        )}
        {summary && <ScoreChip value={summary.score} />}
        {actions && <div className="flex shrink-0 items-center gap-1">{actions}</div>}
      </div>
      {description && <div className="px-3 pb-2 text-xs text-muted-foreground">{description}</div>}
      <ul className="min-h-0 flex-1 overflow-y-auto overscroll-contain scroll-fade-y pb-2">
        {!criteria.length && (
          <li className="px-3 py-1.5 text-xs text-muted-foreground">No criteria</li>
        )}
        {criteria.map((criterion, index) => {
          const expanded = open === index;
          return (
            <li
              className={cn(expanded && "mx-2 rounded-sm bg-wash-subtle")}
              key={keys[index] ?? index}
            >
              {expanded ? (
                <div className="flex items-center gap-2 p-2">
                  {onChange ? (
                    <Input
                      aria-label="Criterion name"
                      data-title={index}
                      onChange={(e) => update(index, { ...criterion, name: e.target.value })}
                      placeholder="Criterion name"
                      size="xs"
                      value={criterion.name}
                    />
                  ) : (
                    <span className="min-w-0 flex-1 truncate text-sm font-medium">
                      {criterion.name}
                    </span>
                  )}
                  <span className="shrink-0 text-xs text-muted-foreground">
                    {criterionKind(criterion)}
                  </span>
                  <Button
                    aria-expanded
                    onClick={() => {
                      setOpen(null);
                      focusNext.current = `[data-row="${index}"]`;
                    }}
                    size="xs"
                    variant="secondary"
                  >
                    Done
                  </Button>
                </div>
              ) : (
                <button
                  aria-expanded={false}
                  className="flex w-full items-center gap-3 px-3 py-1.5 text-left hover:bg-wash-subtle focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                  data-row={index}
                  onClick={() => expand(index)}
                  type="button"
                >
                  <span className="min-w-0 flex-1">
                    {/* A one-criterion card already shows this name as its title. */}
                    {criterion.name !== name && (
                      <span className="mb-0.5 block truncate text-sm font-medium">
                        {criterion.name || "Untitled criterion"}
                      </span>
                    )}
                    <span className="block truncate text-xs text-muted-foreground">
                      {criterion.type === "deterministic"
                        ? "evaluate(span)"
                        : criterion.source || "No question"}
                    </span>
                  </span>
                  {summary && <ScoreChip value={summary.metrics?.[criterion.name]?.mean} />}
                  <span className="shrink-0 text-xs text-muted-foreground">
                    {criterionKind(criterion)}
                  </span>
                </button>
              )}
              <AnimatePresence initial={false}>
                {expanded && (
                  <motion.div
                    animate={{ height: "auto", opacity: 1 }}
                    className="overflow-hidden"
                    exit={{ height: 0, opacity: 0 }}
                    initial={{ height: 0, opacity: 0 }}
                    transition={{ duration: reduce ? 0 : 0.2, ease: [0.25, 1, 0.5, 1] }}
                  >
                    <div className="space-y-3 px-2 pb-2">
                      <CriterionBody
                        criterion={criterion}
                        onChange={onChange && ((next) => update(index, next))}
                      />
                      {preview && <Preview criterion={criterion} />}
                      {onChange && (
                        <div className="flex gap-1">
                          <Button
                            aria-label="Move up"
                            disabled={index === 0}
                            onClick={() => move(index, -1)}
                            size="icon-xs"
                            variant="ghost"
                          >
                            <Icon.arrowUp />
                          </Button>
                          <Button
                            aria-label="Move down"
                            disabled={index === criteria.length - 1}
                            onClick={() => move(index, 1)}
                            size="icon-xs"
                            variant="ghost"
                          >
                            <Icon.arrowDown />
                          </Button>
                          {criterion.type === "llm" && (
                            <Button
                              aria-expanded={preview}
                              className="ml-auto"
                              onClick={() => setPreview(!preview)}
                              size="xs"
                              variant="secondary"
                            >
                              Preview
                            </Button>
                          )}
                          <Button
                            className={cn(
                              "text-destructive",
                              criterion.type !== "llm" && "ml-auto"
                            )}
                            onClick={() => remove(index)}
                            size="xs"
                            variant="secondary"
                          >
                            <Icon.delete />
                            Remove
                          </Button>
                        </div>
                      )}
                    </div>
                  </motion.div>
                )}
              </AnimatePresence>
            </li>
          );
        })}
      </ul>
      {removed && onChange && (
        <div
          className="flex items-center justify-end gap-2 px-3 pb-2 text-xs text-muted-foreground"
          role="status"
        >
          Removed {removed.criterion.name || "criterion"}
          <Button data-undo onClick={undo} size="xs" variant="secondary">
            Undo
          </Button>
        </div>
      )}
      {onChange && (
        <div className="flex gap-2 border-t border-border/70 p-2">
          {(["llm", "deterministic"] as const).map((type) => (
            <Button key={type} onClick={() => add(type)} size="xs" variant="secondary">
              <Icon.add />
              {type === "llm" ? "Judge criterion" : "Python criterion"}
            </Button>
          ))}
        </div>
      )}
      {footer && (
        <div className="flex shrink-0 flex-wrap items-center justify-end gap-2 border-t border-border/70 p-3">
          {footer}
        </div>
      )}
    </Card>
  );
}
