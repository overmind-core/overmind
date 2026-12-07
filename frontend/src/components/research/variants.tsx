// Editable row anatomy and motion adapted from AI SDK Agents line-items; see NOTICE.md.
import { useEffect, useRef, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import api from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { errorMessage } from "@/lib/notify";
import { blockPorts } from "./canvas-document";
import type { ExperimentDocument, ExperimentRecord, NodeReceipt } from "./document";

type VariantConfig = {
  bindings?: Record<string, unknown>[];
  keys?: string[];
  labels?: Record<string, string>;
  parameters?: Record<string, unknown>;
  inputs?: Record<string, string>;
  outputs?: Record<string, string>;
  recipe?: ExperimentDocument;
  experiment?: string;
  revision?: number;
  concurrency?: number;
};

const control =
  "h-8 w-full min-w-0 rounded-sm border-0 bg-transparent px-2 text-xs outline-none transition-colors duration-150 hover:bg-muted focus:bg-muted focus-visible:ring-2 focus-visible:ring-ring/50 motion-reduce:transition-none";

function VariantField({
  name,
  value,
  definition,
  locked,
  onChange,
}: {
  name: string;
  value: unknown;
  definition: NonNullable<ExperimentDocument["parameters"]>[string];
  locked: boolean;
  onChange: (value: unknown) => void;
}) {
  const text =
    value == null ? "" : typeof value === "object" ? JSON.stringify(value) : String(value);
  const [draft, setDraft] = useState(text);
  useEffect(() => setDraft(text), [text]);
  if (definition.enum || definition.type === "boolean")
    return (
      <select
        aria-label={name}
        className={control}
        disabled={locked}
        onChange={(event) =>
          onChange(
            definition.type === "string" ? event.target.value : JSON.parse(event.target.value)
          )
        }
        value={text}
      >
        <option disabled value="">
          Choose
        </option>
        {(definition.enum ?? [true, false]).map((choice) => (
          <option
            key={JSON.stringify(choice)}
            value={typeof choice === "string" ? choice : JSON.stringify(choice)}
          >
            {String(choice)}
          </option>
        ))}
      </select>
    );
  return (
    <input
      aria-label={name}
      className={control}
      onChange={(event) => {
        const next = event.target.value;
        setDraft(next);
        if (definition.type === "string") onChange(next);
        else {
          try {
            onChange(JSON.parse(next));
          } catch {
            onChange(next);
          }
        }
      }}
      readOnly={locked}
      value={draft}
    />
  );
}

function VariantRow({ children }: { children: React.ReactNode }) {
  const reduce = useReducedMotion();
  const [clipped, setClipped] = useState(false);
  return (
    <motion.li
      animate={{ height: "auto", opacity: 1 }}
      className={clipped ? "overflow-hidden" : undefined}
      exit={{ height: 0, opacity: 0 }}
      initial={{ height: 0, opacity: 0 }}
      onAnimationComplete={() => setClipped(false)}
      onAnimationStart={() => setClipped(true)}
      transition={{ duration: reduce ? 0 : 0.2, ease: [0.4, 0, 0.2, 1] }}
    >
      {children}
    </motion.li>
  );
}

export function VariantsEditor({
  onOpenNode,
  config,
  locked,
  projectId,
  onChange,
}: {
  config: VariantConfig;
  locked: boolean;
  projectId: string;
  onChange: (config: VariantConfig) => void;
  onOpenNode?: (id: string) => void;
}) {
  const root = useRef<HTMLDivElement>(null);
  const [focus, setFocus] = useState<string>();
  const recipes = useQuery({
    enabled: !config.recipe,
    queryFn: ({ signal }) =>
      api.researchExperiments.researchExperimentsList({ project: projectId }, { signal }),
    queryKey: ["experiments", projectId],
  });
  const selected = useQuery({
    enabled: !!config.experiment && !config.recipe,
    queryFn: ({ signal }) =>
      api.researchExperiments.researchExperimentsRetrieve({ id: config.experiment! }, { signal }),
    queryKey: ["experiment", config.experiment],
  });
  const record = selected.data?.record as unknown as ExperimentRecord | undefined;
  const recipe =
    config.recipe ??
    record?.revisions.find((revision) => revision.number === config.revision)?.document;
  const parameters = recipe?.parameters ?? {};
  const fields = Object.entries(parameters).filter(([name]) => !config.inputs?.[name]);
  const bindings = config.bindings ?? [];
  const keys = bindings.map((_, index) => config.keys?.[index] ?? `variant_${index + 1}`);
  useEffect(() => {
    if (focus)
      root.current
        ?.querySelector<HTMLInputElement>(`[data-variant="${CSS.escape(focus)}"]`)
        ?.focus();
    setFocus(undefined);
  }, [focus]);
  const change = (patch: Partial<VariantConfig>) => onChange({ ...config, keys, ...patch });
  const add = useRef<HTMLButtonElement>(null);
  return (
    <div className="space-y-3 text-xs" ref={root}>
      <div className="flex h-6 items-center gap-2">
        <span className="flex size-6 items-center justify-center rounded-md bg-cat-6/10 text-cat-6">
          <Icon.gitBranch className="size-3.5" />
        </span>
        <h3 className="font-medium">Variants</h3>
        <span className="text-muted-foreground">{bindings.length} candidates</span>
      </div>
      {!config.recipe && (
        <div className="flex items-center gap-2">
          <label className="min-w-0 flex-1">
            Recipe
            <SearchableSelect
              ariaLabel="Variant recipe"
              disabled={locked}
              onChange={(id) => {
                const item = recipes.data?.results.find((item) => item.id === id);
                if (item)
                  onChange({
                    ...config,
                    bindings: [{}, {}],
                    experiment: item.id,
                    inputs: {},
                    keys: [crypto.randomUUID(), crypto.randomUUID()],
                    labels: {},
                    parameters: {},
                    revision: item.version,
                  });
              }}
              options={(recipes.data?.results ?? []).map((item) => ({
                label: item.name,
                value: item.id,
              }))}
              placeholder="Select a saved experiment"
              searchPlaceholder="Search experiments…"
              triggerClassName={control}
              value={config.experiment ?? ""}
            />
          </label>
          {record && (
            <label>
              Revision
              <select
                aria-label="Recipe revision"
                className={control}
                disabled={locked}
                onChange={(event) => change({ revision: Number(event.target.value) })}
                value={config.revision}
              >
                {record.revisions.map((revision) => (
                  <option key={revision.number} value={revision.number}>
                    {revision.number}
                  </option>
                ))}
              </select>
            </label>
          )}
        </div>
      )}
      {config.recipe && onOpenNode && (
        <div aria-label="Shared recipe steps" className="flex flex-wrap gap-2">
          {config.recipe.nodes.map((node) => (
            <Button key={node.id} onClick={() => onOpenNode(node.id)} size="xs" variant="secondary">
              <Icon.edit />
              {node.title}
            </Button>
          ))}
        </div>
      )}
      {!config.recipe && recipe && !locked && (
        <Button
          onClick={() => {
            const { experiment: _, revision: __, ...rest } = config;
            onChange({ ...rest, recipe: structuredClone(recipe) });
          }}
          size="xs"
          variant="secondary"
        >
          <Icon.copy />
          Copy recipe here to edit
        </Button>
      )}
      {(recipes.error || selected.error) && (
        <Alert variant="destructive">{errorMessage(recipes.error || selected.error)}</Alert>
      )}
      {recipe && (
        <>
          <details className="text-muted-foreground">
            <summary className="cursor-pointer">Shared input bindings</summary>
            <div className="mt-2 space-y-1">
              {Object.keys(parameters).map((name) => (
                <label className="flex items-center gap-2" key={name}>
                  <span className="min-w-0 flex-1 truncate">{name}</span>
                  <select
                    aria-label={`${name} shared input`}
                    className={`${control} w-40`}
                    disabled={locked}
                    onChange={(event) => {
                      const inputs = { ...config.inputs };
                      if (event.target.value) inputs[name] = event.target.value;
                      else delete inputs[name];
                      change({
                        bindings: bindings.map((binding) =>
                          Object.fromEntries(
                            Object.entries(binding).filter(([field]) => !inputs[field])
                          )
                        ),
                        inputs,
                      });
                    }}
                    value={config.inputs?.[name] ?? ""}
                  >
                    <option value="">Candidate parameter</option>
                    {["data", "development", "model", "program", "suite"].map((port) => (
                      <option key={port} value={port}>
                        {port}
                      </option>
                    ))}
                  </select>
                </label>
              ))}
            </div>
          </details>
          <div className="overflow-x-auto py-1">
            <div style={{ minWidth: 240 + fields.length * 128 }}>
              <div aria-hidden="true" className="flex h-6 items-center gap-1 text-muted-foreground">
                <span className="min-w-36 flex-1 px-2">Candidate</span>
                {fields.map(([name]) => (
                  <span className="w-32 truncate px-2" key={name}>
                    {name.replaceAll("_", " ")}
                  </span>
                ))}
                <span className="w-6" />
              </div>
              <ul className="m-0 list-none p-0">
                <AnimatePresence initial={false}>
                  {bindings.map((binding, index) => {
                    const key = keys[index];
                    const label = config.labels?.[key] ?? `Candidate ${index + 1}`;
                    return (
                      <VariantRow key={key}>
                        <div className="group/variant flex items-center gap-1">
                          <input
                            aria-label={`Candidate ${index + 1} name`}
                            className={`${control} min-w-36 flex-1`}
                            data-variant={key}
                            onChange={(event) =>
                              change({ labels: { ...config.labels, [key]: event.target.value } })
                            }
                            readOnly={locked}
                            value={label}
                          />
                          {fields.map(([name, definition]) => (
                            <div className="w-32 shrink-0" key={name}>
                              <VariantField
                                definition={definition}
                                locked={locked}
                                name={`${label} ${name}`}
                                onChange={(value) =>
                                  change({
                                    bindings: bindings.map((row, at) =>
                                      at === index ? { ...row, [name]: value } : row
                                    ),
                                  })
                                }
                                value={
                                  binding[name] ?? config.parameters?.[name] ?? definition.default
                                }
                              />
                            </div>
                          ))}
                          <Button
                            aria-label={`Remove ${label}`}
                            className="opacity-0 transition-opacity duration-150 group-focus-within/variant:opacity-100 group-hover/variant:opacity-100 focus-visible:opacity-100 pointer-coarse:opacity-100"
                            disabled={locked || bindings.length <= 1}
                            onClick={() => {
                              const labels = { ...config.labels };
                              delete labels[key];
                              change({
                                bindings: bindings.filter((_, at) => at !== index),
                                keys: keys.filter((_, at) => at !== index),
                                labels,
                              });
                              const next = keys[index + 1] ?? keys[index - 1];
                              if (next) setFocus(next);
                              else add.current?.focus();
                            }}
                            size="icon-xs"
                            variant="ghost"
                          >
                            <Icon.close />
                          </Button>
                        </div>
                      </VariantRow>
                    );
                  })}
                </AnimatePresence>
              </ul>
            </div>
          </div>
          <div className="flex items-center justify-between gap-3">
            <Button
              disabled={locked || bindings.length >= 32}
              onClick={() => {
                const key = crypto.randomUUID();
                change({ bindings: [...bindings, {}], keys: [...keys, key] });
                setFocus(key);
              }}
              ref={add}
              size="xs"
              variant="secondary"
            >
              <Icon.add />
              Add candidate
            </Button>
            <label className="flex items-center gap-2 text-muted-foreground">
              Concurrent jobs
              <Input
                aria-label="Variant concurrency"
                className="w-16"
                disabled={locked}
                max={4}
                min={1}
                onChange={(event) => change({ concurrency: Number(event.target.value) })}
                size="sm"
                type="number"
                value={config.concurrency ?? 2}
              />
            </label>
          </div>
          <details className="text-muted-foreground">
            <summary className="cursor-pointer">Reported outputs</summary>
            <div className="mt-2 flex items-center gap-2">
              <span>Comparison scores</span>
              <select
                aria-label="Variant score output"
                className={`${control} flex-1`}
                disabled={locked}
                onChange={(event) =>
                  change({ outputs: event.target.value ? { scores: event.target.value } : {} })
                }
                value={config.outputs?.scores ?? ""}
              >
                <option value="">Typed outputs only</option>
                {Object.entries(recipe.outputs ?? {})
                  .filter(([, output]) => {
                    const node = recipe.nodes.find((node) => node.id === output.node);
                    return node && blockPorts(node, "outputs")[output.port] === "scores";
                  })
                  .map(([name]) => (
                    <option key={name} value={name}>
                      {name}
                    </option>
                  ))}
              </select>
            </div>
          </details>
        </>
      )}
    </div>
  );
}

export function VariantSummary({
  config,
  receipt,
  onOpen,
}: {
  config: VariantConfig;
  receipt?: NodeReceipt;
  onOpen: () => void;
}) {
  const results = (receipt?.outputs.variants?.variants ?? []) as { key: string; state: string }[];
  const bindings = config.bindings ?? [];
  return (
    <div className="space-y-2 text-xs">
      <div className="flex h-6 items-center gap-2">
        <Icon.gitBranch className="size-4 text-cat-6" />
        <span className="flex-1">Variants</span>
        <span className="text-muted-foreground">
          {results.length
            ? `${results.filter((item) => item.state === "completed").length} / ${bindings.length} complete`
            : `${bindings.length} candidates`}
        </span>
      </div>
      {bindings.slice(0, 3).map((binding, index) => (
        <div
          className="flex gap-2 rounded-sm bg-muted px-2 py-1.5"
          key={config.keys?.[index] ?? index}
        >
          <span className="flex-1 truncate">
            {config.labels?.[config.keys?.[index] ?? ""] ?? `Candidate ${index + 1}`}
          </span>
          <span className="max-w-40 truncate text-muted-foreground">
            {Object.entries(binding)
              .map(([name, value]) => `${name}: ${typeof value === "object" ? "…" : value}`)
              .join(" · ")}
          </span>
        </div>
      ))}
      <Button onClick={onOpen} size="xs" variant="secondary">
        Open variants{bindings.length > 3 ? ` · ${bindings.length}` : ""}
      </Button>
    </div>
  );
}
