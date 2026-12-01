import { type ReactNode, useState } from "react";

import { useQuery } from "@tanstack/react-query";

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

/** A benchmark's criteria as an accordion; editable when `onChange` is given. */
export function CriteriaCard({
  actions,
  className,
  criteria,
  description,
  name,
  onChange,
  onNameChange,
  summary,
}: {
  actions?: ReactNode;
  className?: string;
  criteria: Criterion[];
  description?: ReactNode;
  name: string;
  onChange?: (next: Criterion[]) => void;
  onNameChange?: (name: string) => void;
  summary?: RunSummary;
}) {
  const [open, setOpen] = useState<number | null>(null);
  const update = (index: number, next: Criterion) =>
    onChange?.(criteria.map((c, i) => (i === index ? next : c)));
  const move = (index: number, by: number) => {
    const next = [...criteria];
    [next[index], next[index + by]] = [next[index + by], next[index]];
    onChange?.(next);
    setOpen(index + by);
  };
  return (
    <Card
      className={cn(
        "flex min-h-0 flex-col gap-0 overflow-hidden p-0 transition-colors hover:border-muted-foreground",
        className
      )}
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
        {criteria.map((criterion, index) =>
          open === index ? (
            <li className="mx-2 space-y-3 rounded-sm bg-wash-subtle p-2" key={index}>
              <div className="flex items-center gap-2">
                {onChange ? (
                  <Input
                    aria-label="Criterion name"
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
                <Button onClick={() => setOpen(null)} size="xs" variant="secondary">
                  Done
                </Button>
              </div>
              <CriterionBody
                criterion={criterion}
                onChange={onChange && ((next) => update(index, next))}
              />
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
                  <Button
                    className="ml-auto text-destructive"
                    onClick={() => {
                      onChange(criteria.filter((_, i) => i !== index));
                      setOpen(null);
                    }}
                    size="xs"
                    variant="secondary"
                  >
                    <Icon.delete />
                    Remove
                  </Button>
                </div>
              )}
            </li>
          ) : (
            <li key={index}>
              <button
                aria-expanded={false}
                className="flex w-full items-center gap-3 px-3 py-1.5 text-left hover:bg-wash-subtle focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                onClick={() => setOpen(index)}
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
            </li>
          )
        )}
      </ul>
      {onChange && (
        <div className="flex gap-2 border-t border-border/70 p-2">
          {(["llm", "deterministic"] as const).map((type) => (
            <Button
              key={type}
              onClick={() => {
                onChange([...criteria, NEW_CRITERION[type]]);
                setOpen(criteria.length);
              }}
              size="xs"
              variant="secondary"
            >
              <Icon.add />
              {type === "llm" ? "Judge criterion" : "Python criterion"}
            </Button>
          ))}
        </div>
      )}
    </Card>
  );
}
