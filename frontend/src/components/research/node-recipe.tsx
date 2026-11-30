// Row alignment and inline controls follow AI SDK Agents model-settings.
import { useId, useState } from "react";

import { useQuery } from "@tanstack/react-query";

import api from "@/client";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import type { EditorBlock } from "./canvas-document";
import type { NodeReceipt } from "./document";
import {
  nodeFacts,
  setTrainingOverride,
  trainingFields,
  trainingOverrides,
  trainingWork,
} from "./node-overview-data";

export function NodeRecipe({
  block,
  receipt,
  locked,
  onChange,
}: {
  block: EditorBlock;
  receipt?: NodeReceipt;
  locked: boolean;
  onChange: (block: EditorBlock) => void;
}) {
  const [editing, setEditing] = useState(false);
  const work = trainingWork(receipt);
  const query = useQuery({
    enabled: !!work,
    queryFn: () => api.trainingCampaigns.trainingCampaignsRetrieve({ id: work!.campaign }),
    queryKey: ["training-campaign", work?.campaign],
    staleTime: 30_000,
  });
  const trials = query.data?.record.trials as
    | { job: string; accepted_recipe?: Record<string, unknown> }[]
    | undefined;
  const executed = trials?.find((trial) => trial.job === work?.job)?.accepted_recipe;
  const overrides = trainingOverrides(block);
  const configured = Object.keys(overrides).length > 0;
  const values = configured || editing ? overrides : executed;
  const fields = trainingFields.filter(
    (field) => editing || typeof values?.[field.key] === "number"
  );
  const otherFacts = nodeFacts(block).filter(
    ([label]) => !trainingFields.some((field) => field.label === label)
  );
  return (
    <section aria-label="Training recipe" className="space-y-1">
      <div className="flex min-h-6 items-center justify-between gap-2 text-xs">
        <span className="text-muted-foreground">
          {editing
            ? "Next run settings"
            : configured
              ? "Recipe overrides"
              : executed
                ? "Executed recipe"
                : "Recipe"}
        </span>
        {!locked && (
          <Button
            aria-expanded={editing}
            aria-label={editing ? "Close recipe settings" : "Edit training recipe"}
            onClick={() => setEditing(!editing)}
            size="icon-xs"
            variant="ghost"
          >
            {editing ? <Icon.success /> : <Icon.edit />}
          </Button>
        )}
      </div>
      {fields.length > 0 ? (
        <dl className="space-y-1">
          {fields.map((field) => (
            <div
              className="flex min-h-6 items-center justify-between gap-3 text-xs"
              key={field.key}
            >
              <dt>{field.label}</dt>
              <dd className="tabular-nums">
                {editing && !locked ? (
                  <RecipeValue
                    field={field}
                    key={`${field.key}:${overrides[field.key] ?? "default"}`}
                    onCommit={(value) => onChange(setTrainingOverride(block, field.key, value))}
                    value={overrides[field.key]}
                  />
                ) : (
                  String(values?.[field.key] ?? "Default")
                )}
              </dd>
            </div>
          ))}
        </dl>
      ) : (
        <p className="py-1 text-xs text-muted-foreground">
          {work
            ? query.isPending
              ? "Loading executed recipe…"
              : "No recorded recipe"
            : otherFacts.length
              ? "Custom recipe"
              : "No trial overrides"}
        </p>
      )}
      {otherFacts.length > 0 && (
        <dl className="space-y-1">
          {otherFacts.map(([label, value]) => (
            <div className="flex min-h-6 items-center justify-between gap-3 text-xs" key={label}>
              <dt>{label}</dt>
              <dd className="tabular-nums">{value}</dd>
            </div>
          ))}
        </dl>
      )}
      {query.isError && !editing && (
        <Button onClick={() => void query.refetch()} size="xs" variant="secondary">
          Retry executed recipe
        </Button>
      )}
    </section>
  );
}

function RecipeValue({
  field,
  value,
  onCommit,
}: {
  field: (typeof trainingFields)[number];
  value: unknown;
  onCommit: (value: number | undefined) => void;
}) {
  const [text, setText] = useState(typeof value === "number" ? String(value) : "");
  const id = useId();
  return (
    <Input
      aria-label={field.label}
      className="w-28 bg-background text-right"
      id={id}
      min={field.min}
      onBlur={(event) => {
        if (!event.currentTarget.checkValidity()) return;
        const number = text.trim() === "" ? undefined : Number(text);
        if (number !== value && (number === undefined || Number.isFinite(number))) onCommit(number);
      }}
      onChange={(event) => setText(event.target.value)}
      onKeyDown={(event) => {
        event.stopPropagation();
        if (event.key === "Enter") event.currentTarget.blur();
        if (event.key === "Escape") {
          setText(typeof value === "number" ? String(value) : "");
        }
      }}
      placeholder="Default"
      size="xs"
      step={field.step}
      type="number"
      value={text}
    />
  );
}
