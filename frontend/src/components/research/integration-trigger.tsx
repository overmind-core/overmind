import { useEffect, useRef, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import api from "@/client";
import { type EventRule, EventTrigger } from "@/components/ai-components/event-trigger";
import { TriggerList } from "@/components/ai-components/trigger-list";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { LoadingState } from "@/components/ui/spinner";
import { errorMessage } from "@/lib/notify";
import {
  type IntegrationRuleRequest,
  type ExperimentTrigger as Trigger,
  TriggerConfigurationRequestFromJSON,
} from "@/openapi";
import type { ExperimentDocument, ExperimentRecord } from "./document";

export function benchmarkTargets(document: ExperimentDocument) {
  return document.nodes.flatMap((node) => {
    if (node.kind !== "evaluate") return [];
    const settings = { ...node.operation?.arguments, ...node.config };
    if (!Array.isArray(settings.participants)) return [];
    return settings.participants.flatMap((participant: Record<string, unknown>) =>
      participant.kind === "external" && participant.key !== settings.baseline
        ? [
            {
              key: String(participant.key),
              label: `${node.title} · ${participant.name || participant.key}`,
              model: participant.model,
              node: node.id,
              value: `${node.id}:${participant.key}`,
            },
          ]
        : []
    );
  });
}

export function bindReleaseModel(document: ExperimentDocument, target: string, parameter: string) {
  const selected = benchmarkTargets(document).find((item) => item.value === target);
  if (!selected) throw new Error("Choose a benchmark candidate for the discovered model.");
  const next = structuredClone(document);
  next.parameters = {
    ...next.parameters,
    [parameter]: {
      description: "OpenRouter model discovered by the event trigger",
      required: true,
      type: "string",
    },
  };
  const node = next.nodes.find((item) => item.id === selected.node);
  if (!node) throw new Error("The benchmark node is unavailable.");
  for (const settings of [node.config, node.operation?.arguments]) {
    if (!Array.isArray(settings?.participants)) continue;
    settings.participants = settings.participants.map((participant: Record<string, unknown>) =>
      participant.key === selected.key
        ? { ...participant, model: { $parameter: parameter }, name: { $parameter: parameter } }
        : participant
    );
  }
  return next;
}

/** The cap as the API takes it: a decimal string of at least 0.01 credits, or null for none. */
export function spendCap(text: string): { value: string | null; valid: boolean } {
  const trimmed = text.trim();
  if (!trimmed) return { valid: true, value: null };
  const amount = Number(trimmed);
  return { valid: Number.isFinite(amount) && amount >= 0.01, value: trimmed };
}

export function capLabel(cap: string | null | undefined) {
  return cap == null ? undefined : `Cap ${Number(cap)} credits`;
}

export function IntegrationTriggers({
  record,
  disabled,
}: {
  record: ExperimentRecord;
  disabled: boolean;
}) {
  const [editor, setEditor] = useState<string | null>(null);
  const client = useQueryClient();
  const toggle = useMutation({
    mutationFn: ({ trigger, enabled }: { trigger: Trigger; enabled: boolean }) =>
      api.researchExperiments.researchExperimentsTriggersPartialUpdate({
        id: record.id,
        patchedExperimentTriggerInputRequest: {
          _configuration: TriggerConfigurationRequestFromJSON(trigger._configuration),
          enabled,
          everyHours: trigger.everyHours,
          expectedVersion: trigger.version,
          instruction: trigger.instruction,
          kind: "integration",
          maxSends: trigger.maxSends,
          maxSpendCredits: trigger.maxSpendCredits,
          requestKey: crypto.randomUUID(),
          target: "run",
        },
        trigger: trigger.id,
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["experiment-triggers", record.id] }),
  });
  const partners = useQuery({
    queryFn: () =>
      api.researchExperiments.researchExperimentsIntegrationEventsList({ id: record.id }),
    queryKey: ["integration-trigger-catalogue", record.id],
  });
  const triggers = useQuery({
    queryFn: () => api.researchExperiments.researchExperimentsTriggersList({ id: record.id }),
    queryKey: ["experiment-triggers", record.id],
    refetchInterval: 15000,
  });
  if (partners.error || triggers.error)
    return <Alert variant="destructive">{errorMessage(partners.error || triggers.error)}</Alert>;
  if (!partners.data || !triggers.data) return <LoadingState label="Loading event triggers" />;
  const existing = triggers.data.filter((trigger) => trigger.kind === "integration");
  const selected = existing.find((trigger) => trigger.id === editor);
  if (editor !== null && (editor === "new" || selected))
    return (
      <>
        <div className="px-3 pt-3">
          <Button onClick={() => setEditor(null)} size="sm" variant="ghost">
            <Icon.chevronLeft />
            Triggers
          </Button>
        </div>
        <IntegrationRuleEditor
          disabled={disabled}
          key={editor}
          onSaved={selected ? undefined : () => setEditor(null)}
          partners={partners.data}
          record={record}
          trigger={selected}
        />
      </>
    );
  return (
    <>
      <TriggerList
        disabled={disabled}
        onAdd={() => setEditor("new")}
        onOpen={setEditor}
        onToggle={(id, enabled) => {
          const trigger = existing.find((item) => item.id === id);
          if (trigger) toggle.mutate({ enabled, trigger });
        }}
        pending={toggle.isPending ? toggle.variables.trigger.id : undefined}
        triggers={existing.map((trigger) => {
          const rule = trigger._configuration?.integration;
          const partner = partners.data.find((item) => item.id === rule?.partner);
          const event = partner?.events.find((item) => item.id === rule?.event);
          const conditions = rule?.conditions
            ?.map(
              (condition: { field: string; operator: string; value: unknown }) =>
                `${condition.field} ${condition.operator} ${String(condition.value)}`
            )
            .join(", ");
          return {
            detail:
              [conditions, capLabel(trigger.maxSpendCredits)].filter(Boolean).join(" · ") ||
              undefined,
            enabled: trigger.enabled,
            id: trigger.id,
            lastStartedAt: trigger.lastSentAt,
            title: `${partner?.label ?? "Integration"} ${event?.label ?? "event"}`,
          };
        })}
      />
      {toggle.error && <Alert variant="destructive">{errorMessage(toggle.error)}</Alert>}
    </>
  );
}

function IntegrationRuleEditor({
  record,
  trigger,
  disabled,
  partners,
  onSaved,
}: {
  record: ExperimentRecord;
  trigger?: Trigger;
  disabled: boolean;
  partners: Awaited<
    ReturnType<typeof api.researchExperiments.researchExperimentsIntegrationEventsList>
  >;
  onSaved?: () => void;
}) {
  const client = useQueryClient();
  const configuration = trigger?._configuration;
  const saved = configuration?.integration;
  const [rule, setRule] = useState<EventRule>(
    saved ?? { conditions: [], event: "model_added", partner: "openrouter" }
  );
  const includeExisting = saved?.include_existing ?? false;
  const hours = trigger?.everyHours ?? 1;
  const [capText, setCapText] = useState(trigger?.maxSpendCredits ?? "");
  const cap = spendCap(capText);
  const [dirty, setDirty] = useState(false);
  const targets = benchmarkTargets(record.document);
  const [parameter] = useState(
    () =>
      Object.keys(configuration?.event_parameters ?? {})[0] ??
      `release_${crypto.randomUUID().replaceAll("-", "")}`
  );
  const attempts = useRef(new Map<string, { key: string; revision?: number }>());
  const initialTarget =
    targets.find(
      (target) =>
        typeof target.model === "object" &&
        target.model !== null &&
        "$parameter" in target.model &&
        target.model.$parameter === parameter
    )?.value ??
    targets[0]?.value ??
    "";
  const target = initialTarget;
  const integration = { ...rule, includeExisting } as IntegrationRuleRequest;
  const complete = !!rule.event && rule.conditions.every((condition) => condition.value !== "");
  const [previewRule, setPreviewRule] = useState(rule);
  useEffect(() => {
    const timer = setTimeout(() => setPreviewRule(rule), 250);
    return () => clearTimeout(timer);
  }, [rule]);
  const preview = useQuery({
    enabled: complete && previewRule === rule,
    queryFn: () =>
      api.researchExperiments.researchExperimentsIntegrationPreviewCreate({
        id: record.id,
        integrationRuleRequest: previewRule as IntegrationRuleRequest,
      }),
    queryKey: ["integration-trigger-preview", record.id, previewRule],
  });
  const save = useMutation({
    mutationFn: async (enabled: boolean) => {
      const identity = JSON.stringify({
        cap: cap.value,
        enabled,
        hours,
        includeExisting,
        rule,
        target,
      });
      let attempt = attempts.current.get(identity);
      if (!attempt) {
        attempt = { key: crypto.randomUUID() };
        attempts.current.set(identity, attempt);
      }
      let revision = attempt.revision ?? configuration?.revision ?? record.version;
      if (enabled && !attempt.revision && (!trigger || target !== initialTarget)) {
        const document = bindReleaseModel(record.document, target, parameter);
        const revised = await api.researchExperiments.researchExperimentsReviseCreate({
          experimentRevisionInputRequest: {
            document,
            expectedVersion: record.version,
            note: "Bind the integration event model to the benchmark candidate",
            requestKey: `${attempt.key}:revision`,
          },
          id: record.id,
        });
        revision = revised.version;
        attempt.revision = revision;
        client.setQueryData(["research-experiment", record.id], revised);
      }
      const body = {
        _configuration: {
          budget: configuration?.budget,
          eventParameters: { [parameter]: "model" },
          integration,
          mandate: configuration?.mandate ?? {
            authority: "act" as const,
            experiment: record.id,
            families: ["read" as const, "evaluate" as const],
            sources: [],
          },
          parameters: configuration?.parameters,
          revision,
        },
        enabled,
        everyHours: hours,
        instruction: "Run the saved benchmark for the matching integration event.",
        kind: "integration" as const,
        maxSends: trigger?.maxSends,
        maxSpendCredits: cap.value,
        requestKey: attempt.key,
        target: "run" as const,
      };
      const result = trigger
        ? await api.researchExperiments.researchExperimentsTriggersPartialUpdate({
            id: record.id,
            patchedExperimentTriggerInputRequest: { ...body, expectedVersion: trigger.version },
            trigger: trigger.id,
          })
        : await api.researchExperiments.researchExperimentsTriggersCreate({
            experimentTriggerInputRequest: body,
            id: record.id,
          });
      await client.invalidateQueries({ queryKey: ["experiment-triggers", record.id] });
      setDirty(false);
      onSaved?.();
      return result;
    },
  });
  const saveRule = save.mutate;
  useEffect(() => {
    if (!trigger || !dirty || !complete || disabled || !cap.valid || rule !== previewRule) return;
    const timer = setTimeout(() => saveRule(trigger.enabled), 500);
    return () => clearTimeout(timer);
  }, [trigger, dirty, complete, disabled, cap.valid, rule, previewRule, saveRule]);
  const changed = () => {
    setDirty(true);
  };
  return (
    <>
      <EventTrigger
        disabled={disabled || save.isPending}
        enabled={trigger?.enabled ?? false}
        onChange={(next) => {
          setRule(next);
          changed();
        }}
        onEnabledChange={(enabled) => save.mutate(enabled)}
        partners={partners}
        preview={
          preview.data
            ? {
                ...preview.data,
                models: preview.data.models.map((model) => ({
                  id: String(model.id),
                  name: typeof model.name === "string" ? model.name : undefined,
                })),
              }
            : undefined
        }
        reason={
          disabled
            ? "Save the current draft before configuring a trigger."
            : !Number.isInteger(hours) || hours < 1 || hours > 8760
              ? "Choose a check interval between 1 and 8760 hours."
              : !target
                ? "Add a benchmark candidate alongside a baseline model."
                : !cap.valid
                  ? "Set a spend cap of at least 0.01 credits, or leave it empty."
                  : undefined
        }
        rule={rule}
      />
      <div className="flex items-center justify-between gap-3 px-3 pb-3">
        <Label className="text-xs text-muted-foreground" htmlFor={`spend-cap-${parameter}`}>
          Spend cap (credits)
        </Label>
        <Input
          aria-invalid={!cap.valid || undefined}
          className="w-32 text-right"
          disabled={disabled || save.isPending}
          id={`spend-cap-${parameter}`}
          min={0.01}
          onChange={(event) => {
            setCapText(event.target.value);
            changed();
          }}
          placeholder="No cap"
          size="sm"
          step={0.01}
          type="number"
          value={capText}
        />
      </div>
      {(save.error || preview.error) && (
        <Alert variant="destructive">{errorMessage(save.error || preview.error)}</Alert>
      )}
    </>
  );
}
