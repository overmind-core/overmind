import { useEffect, useId, useRef, useState } from "react";

import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import type { EvalCriterion, EvalRun } from "@/openapi";
import { AnswerType, AutoHeight, RemoveCriterion } from "./criteria-motion";
import styles from "./eval-components.module.css";
import { PythonEditor } from "./python-editor";
import { asRunSummary, ScoreChip } from "./run-comparison";

export const yesNo = [
  { label: "Yes", score: 1 },
  { label: "No", score: 0 },
];

export function saveBlocker(name: string, criteria: EvalCriterion[]) {
  if (!name.trim()) return "Enter a benchmark name.";
  if (!criteria.length) return "Add at least one criterion.";
  const names = new Set<string>();
  for (const [index, criterion] of criteria.entries()) {
    const title = criterion.name.trim();
    if (!title) return `Enter a name for criterion ${index + 1}.`;
    if (names.has(title)) return `Use a unique name for criterion ${index + 1}.`;
    names.add(title);
    if (!criterion.source.trim()) {
      return criterion.type === "deterministic"
        ? `Enter Python code for “${title}”.`
        : `Enter a judge question for “${title}”.`;
    }
    if (criterion.type === "deterministic") continue;
    if (!criterion.output) return `Choose an answer type for “${title}”.`;
    const options = criterion.options ?? [];
    if (options.length < 2 || options.length > 20) {
      return `Add 2 to 20 answers for “${title}”.`;
    }
    const labels = options.map(({ label }) => label.trim());
    if (labels.some((label) => !label)) return `Name every answer for “${title}”.`;
    if (new Set(labels).size !== labels.length) {
      return `Use distinct answer names for “${title}”.`;
    }
    if (
      criterion.output === "yes_no" &&
      (labels.length !== 2 || labels[0] !== "Yes" || labels[1] !== "No")
    ) {
      return `Use Yes and No as the answers for “${title}”.`;
    }
    if (options.some(({ score }) => !Number.isFinite(score) || score < 0 || score > 1)) {
      return `Enter a score from 0 to 1 for each answer to “${title}”.`;
    }
  }
  return null;
}

function ResultScore({ value }: { value: number | null | undefined }) {
  return (
    <TableCell>
      {value == null ? (
        <span className="text-xs text-muted-foreground">Not scored</span>
      ) : (
        <ScoreChip value={value} />
      )}
    </TableCell>
  );
}

export function CriteriaCard({
  name,
  criteria,
  onChange,
  actions,
  online = false,
  runs,
  description,
  onNameChange,
  footer,
  className,
}: {
  name: string;
  onNameChange?: (name: string) => void;
  footer?: React.ReactNode;
  className?: string;
  criteria: EvalCriterion[];
  onChange?: (criteria: EvalCriterion[]) => void;
  actions?: React.ReactNode;
  online?: boolean;
  runs?: Pick<EvalRun, "id" | "label" | "summary">[];
  description?: string;
}) {
  const id = useId();
  const reduce = useReducedMotion();
  const root = useRef<HTMLDivElement>(null);
  const focusNext = useRef<string | null>(null);
  useEffect(() => {
    if (!focusNext.current) return;
    root.current?.querySelector<HTMLElement>(focusNext.current)?.focus({ preventScroll: true });
    focusNext.current = null;
  });
  const stashes = useRef(new Map<string, EvalCriterion["options"]>());
  const [removed, setRemoved] = useState<{
    criterion: EvalCriterion;
    index: number;
    key: string;
  } | null>(null);
  const [open, setOpen] = useState<number | null>(null);
  const [preview, setPreview] = useState(false);
  const [keys, setKeys] = useState<string[]>(() => criteria.map(() => crypto.randomUUID()));
  function patch(index: number, change: Partial<EvalCriterion>) {
    onChange?.(
      criteria.map((criterion, i) => (i === index ? { ...criterion, ...change } : criterion))
    );
  }
  function move(index: number, offset: number) {
    const next = [...criteria];
    [next[index], next[index + offset]] = [next[index + offset], next[index]];
    const nextKeys = [...keys];
    [nextKeys[index], nextKeys[index + offset]] = [nextKeys[index + offset], nextKeys[index]];
    setKeys(nextKeys);
    onChange?.(next);
    setOpen(index + offset);
  }
  function add(type: string) {
    setKeys([...keys, crypto.randomUUID()]);
    focusNext.current = `[data-title="${criteria.length}"]`;
    setOpen(criteria.length);
    setPreview(false);
    onChange?.([
      ...criteria,
      {
        name: "",
        source: type === "deterministic" ? "def evaluate(span):\n    return 1.0" : "",
        type: type as EvalCriterion["type"],
        ...(type === "llm" ? { options: yesNo, output: "yes_no" as const } : {}),
      },
    ]);
  }
  return (
    <Card
      className={cn("flex min-h-0 flex-col gap-0 overflow-hidden p-0", styles.surface, className)}
      ref={root}
    >
      <div className="flex min-h-8 shrink-0 items-center justify-between gap-3 p-3">
        <div className="flex min-w-0 items-center gap-2">
          <span className="rounded-sm bg-muted p-1">
            <Icon.checkbox className="size-4 text-muted-foreground" />
          </span>
          {onNameChange ? (
            <Input
              aria-label="Benchmark name"
              className={cn(styles.field, "font-medium")}
              onChange={(event) => onNameChange(event.target.value)}
              placeholder="Benchmark name"
              size="xs"
              value={name}
            />
          ) : (
            <span className="truncate text-sm font-medium">{name}</span>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-2">{actions}</div>
      </div>
      {description && <p className="px-2 pb-2 text-xs text-muted-foreground">{description}</p>}
      {online && <p className="px-2 pb-2 text-xs text-muted-foreground">Online · Read only</p>}
      <CardContent className="min-h-0 flex-1 overflow-y-auto overscroll-contain scroll-fade-y p-0">
        {runs && (
          <Table aria-label="Model scores">
            <TableHeader>
              <TableRow>
                <TableHead>Model</TableHead>
                <TableHead>Overall</TableHead>
                {criteria.map((criterion) => (
                  <TableHead key={criterion.name}>{criterion.name}</TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {runs.map((run) => {
                const summary = asRunSummary(run.summary);
                return (
                  <TableRow key={run.id}>
                    <TableCell>{run.label}</TableCell>
                    <ResultScore value={summary.score} />
                    {criteria.map((criterion) => (
                      <ResultScore
                        key={criterion.name}
                        value={summary.metrics?.[criterion.name]?.mean}
                      />
                    ))}
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        )}
        {!criteria.length && (
          <div className="px-2 py-6 text-center text-sm text-muted-foreground">No criteria</div>
        )}
        <ul className="flex flex-col gap-px">
          <AnimatePresence initial={false}>
            {criteria.map((criterion, index) => {
              const expanded = open === index;
              const kind =
                criterion.type === "deterministic"
                  ? "Python"
                  : criterion.output === "yes_no"
                    ? "Yes or no"
                    : criterion.options
                      ? `${criterion.options.length} choices`
                      : "Judge";
              return (
                <motion.li
                  animate={{ height: "auto", opacity: 1 }}
                  className="min-w-0"
                  exit={{ height: 0, opacity: 0 }}
                  initial={{ height: 0, opacity: 0 }}
                  key={keys[index] ?? index}
                  layout="position"
                  transition={{ duration: reduce ? 0 : 0.2, ease: [0.25, 1, 0.5, 1] }}
                >
                  <AutoHeight>
                    {!expanded ? (
                      <button
                        aria-controls={`${id}-${index}`}
                        aria-expanded={false}
                        className="flex w-full items-center gap-3 rounded-sm px-3 py-1.5 text-left transition-colors duration-150 motion-reduce:transition-none hover:bg-wash-subtle focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        data-row={index}
                        onClick={() => {
                          setOpen(index);
                          setPreview(false);
                        }}
                        type="button"
                      >
                        <span className="min-w-0 flex-1">
                          <span className="block text-sm font-medium">
                            {criterion.name || "Untitled criterion"}
                          </span>
                          <span className="mt-0.5 block truncate text-xs text-muted-foreground">
                            {criterion.type === "deterministic"
                              ? "evaluate(span)"
                              : criterion.source || "No question"}
                          </span>
                        </span>
                        <span className="shrink-0 text-xs text-muted-foreground">{kind}</span>
                      </button>
                    ) : (
                      <div className="space-y-3 px-3 py-2" id={`${id}-${index}`}>
                        <div className="flex items-center gap-3">
                          {onChange ? (
                            <Input
                              aria-label={`Criterion ${index + 1} name`}
                              className={cn(styles.field, "flex-1 font-medium")}
                              data-title={index}
                              onChange={(e) => patch(index, { name: e.target.value })}
                              placeholder="Criterion name"
                              size="xs"
                              value={criterion.name}
                            />
                          ) : (
                            <span className="flex-1 text-sm font-medium">{criterion.name}</span>
                          )}
                          <Button
                            aria-label={`Done with ${criterion.name || "criterion"}`}
                            className={styles.pill}
                            data-done={index}
                            onClick={() => {
                              focusNext.current = `[data-row="${index}"]`;
                              setOpen(null);
                            }}
                            size="xs"
                            variant="secondary"
                          >
                            Done
                          </Button>
                        </div>
                        {criterion.type === "deterministic" ? (
                          <PythonEditor
                            onChange={onChange ? (source) => patch(index, { source }) : undefined}
                            source={criterion.source}
                          />
                        ) : (
                          <>
                            {onChange ? (
                              <Textarea
                                aria-label={`Criterion ${index + 1} question`}
                                className={cn(styles.field, "min-h-16 resize-none text-sm")}
                                onChange={(e) => patch(index, { source: e.target.value })}
                                placeholder="What should the judge ask?"
                                value={criterion.source}
                              />
                            ) : (
                              <p className="whitespace-pre-wrap text-sm leading-relaxed">
                                {criterion.source}
                              </p>
                            )}
                            {onChange ? (
                              <AnswerType
                                id={`${id}-${keys[index]}`}
                                onChange={(value) => {
                                  if (value === criterion.output) return;
                                  stashes.current.set(
                                    `${keys[index]}-${criterion.output}`,
                                    criterion.options
                                  );
                                  patch(index, {
                                    options:
                                      stashes.current.get(`${keys[index]}-${value}`) ??
                                      (value === "yes_no"
                                        ? yesNo
                                        : [
                                            { label: "", score: 1 },
                                            { label: "", score: 0 },
                                          ]),
                                    output: value,
                                  });
                                }}
                                value={criterion.output ?? "yes_no"}
                              />
                            ) : (
                              <span className="text-xs text-muted-foreground">{kind}</span>
                            )}
                            {!!criterion.options?.length && (
                              <div className="space-y-1">
                                <div className="flex justify-between text-xs text-muted-foreground">
                                  <span>Answer</span>
                                  <span>Score</span>
                                </div>
                                {criterion.options.map((option, optionIndex) => (
                                  <div
                                    className={cn(styles.option, "flex items-center gap-0.5")}
                                    key={optionIndex}
                                  >
                                    {onChange && criterion.output === "multiple_choice" ? (
                                      <Input
                                        aria-label={`Answer ${optionIndex + 1}`}
                                        className={styles.field}
                                        onChange={(e) =>
                                          patch(index, {
                                            options: criterion.options?.map((o, i) =>
                                              i === optionIndex
                                                ? { ...o, label: e.target.value }
                                                : o
                                            ),
                                          })
                                        }
                                        placeholder="Answer"
                                        size="xs"
                                        value={option.label}
                                      />
                                    ) : (
                                      <span className="flex-1 py-1 text-sm">{option.label}</span>
                                    )}
                                    {onChange ? (
                                      <Input
                                        aria-label={`Answer ${optionIndex + 1} score`}
                                        className={cn(styles.field, "w-16 text-right")}
                                        max={1}
                                        min={0}
                                        onChange={(e) =>
                                          patch(index, {
                                            options: criterion.options?.map((o, i) =>
                                              i === optionIndex
                                                ? { ...o, score: e.target.valueAsNumber }
                                                : o
                                            ),
                                          })
                                        }
                                        size="xs"
                                        step={0.1}
                                        type="number"
                                        value={option.score}
                                      />
                                    ) : (
                                      <span className="text-sm tabular-nums text-muted-foreground">
                                        {option.score}
                                      </span>
                                    )}
                                    {onChange && criterion.output === "multiple_choice" && (
                                      <Button
                                        aria-label={`Remove answer ${optionIndex + 1}`}
                                        className={cn(styles.remove, styles.pill)}
                                        disabled={(criterion.options?.length ?? 0) <= 2}
                                        onClick={() =>
                                          patch(index, {
                                            options: criterion.options?.filter(
                                              (_, i) => i !== optionIndex
                                            ),
                                          })
                                        }
                                        size="icon-xs"
                                        variant="ghost"
                                      >
                                        <Icon.close className="size-3" />
                                      </Button>
                                    )}
                                  </div>
                                ))}
                              </div>
                            )}
                            {onChange && criterion.output === "multiple_choice" && (
                              <Button
                                className={cn(styles.pill, styles.quiet)}
                                onClick={() =>
                                  patch(index, {
                                    options: [
                                      ...(criterion.options ?? []),
                                      { label: "", score: 0 },
                                    ],
                                  })
                                }
                                size="xs"
                                variant="link"
                              >
                                <Icon.add className="size-3" />
                                Answer
                              </Button>
                            )}
                          </>
                        )}
                        {onChange && (
                          <div className="-mx-3 flex flex-wrap items-center justify-end gap-1 border-t border-border/70 px-3 pt-2">
                            <Button
                              aria-expanded={preview}
                              className={cn(styles.pill, styles.quiet)}
                              onClick={() => setPreview(!preview)}
                              size="xs"
                              variant="link"
                            >
                              Preview
                            </Button>
                            <Button
                              className={cn(styles.pill, styles.quiet)}
                              onClick={() => {
                                let name = `${criterion.name || "Criterion"} copy`;
                                while (criteria.some((item) => item.name === name)) name += " copy";
                                onChange([
                                  ...criteria.slice(0, index + 1),
                                  {
                                    ...criterion,
                                    name,
                                    options: criterion.options?.map((option) => ({ ...option })),
                                  },
                                  ...criteria.slice(index + 1),
                                ]);
                                setKeys([
                                  ...keys.slice(0, index + 1),
                                  crypto.randomUUID(),
                                  ...keys.slice(index + 1),
                                ]);
                                focusNext.current = `[data-title="${index + 1}"]`;
                                setOpen(index + 1);
                                setPreview(false);
                              }}
                              size="xs"
                              variant="link"
                            >
                              Duplicate
                            </Button>
                            <RemoveCriterion
                              onRemove={() => {
                                setRemoved({ criterion, index, key: keys[index] });
                                onChange(criteria.filter((_, i) => i !== index));
                                setKeys(keys.filter((_, i) => i !== index));
                                setOpen(null);
                              }}
                            />
                            <Button
                              aria-label={`Move ${criterion.name || "criterion"} up`}
                              className={styles.pill}
                              disabled={index === 0}
                              onClick={() => move(index, -1)}
                              size="icon-xs"
                              variant="ghost"
                            >
                              <Icon.arrowUp className="size-3" />
                            </Button>
                            <Button
                              aria-label={`Move ${criterion.name || "criterion"} down`}
                              className={styles.pill}
                              disabled={index === criteria.length - 1}
                              onClick={() => move(index, 1)}
                              size="icon-xs"
                              variant="ghost"
                            >
                              <Icon.arrowDown className="size-3" />
                            </Button>
                          </div>
                        )}
                        {onChange && preview && (
                          <pre className="whitespace-pre-wrap rounded-sm bg-muted p-3 text-xs leading-relaxed">
                            {[
                              criterion.source,
                              ...(criterion.options?.map(
                                (option) => `${option.label}: ${option.score}`
                              ) ?? []),
                            ].join("\n")}
                          </pre>
                        )}
                      </div>
                    )}
                  </AutoHeight>
                </motion.li>
              );
            })}
          </AnimatePresence>
        </ul>
        {removed && onChange && (
          <div
            className="flex items-center justify-end gap-2 pt-2 text-xs text-muted-foreground"
            role="status"
          >
            Removed {removed.criterion.name || "criterion"}.
            <Button
              className={cn(styles.pill, styles.quiet)}
              onClick={() => {
                const next = [...criteria];
                next.splice(removed.index, 0, removed.criterion);
                const nextKeys = [...keys];
                nextKeys.splice(removed.index, 0, removed.key);
                setKeys(nextKeys);
                onChange(next);
                setOpen(removed.index);
                setRemoved(null);
              }}
              size="xs"
              variant="link"
            >
              Undo
            </Button>
          </div>
        )}
        {onChange && (
          <div className={cn("px-3 py-2", criteria.length > 0 && "border-t border-border/70")}>
            <Select onValueChange={add} value="">
              <SelectTrigger
                aria-label="Add criterion"
                className="w-auto border-transparent bg-transparent text-muted-foreground"
                size="xs"
              >
                <Icon.add className="size-3" />
                <SelectValue placeholder="Add a criterion" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="llm">Judge</SelectItem>
                <SelectItem value="deterministic">Deterministic</SelectItem>
              </SelectContent>
            </Select>
          </div>
        )}
      </CardContent>
      {footer && (
        <div className="flex shrink-0 flex-wrap items-center justify-end gap-2 border-t border-border/70 p-3">
          {footer}
        </div>
      )}
    </Card>
  );
}
