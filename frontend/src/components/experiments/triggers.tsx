import { useState } from "react";

import { useMutation, useQueryClient } from "@tanstack/react-query";

import apiClient from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Textarea } from "@/components/ui/textarea";
import { useProjectCapabilitiesQuery } from "@/hooks/use-evaluations";
import { invalidateExperiment } from "@/hooks/use-experiments";
import { errorMessage } from "@/lib/notify";
import type { ExperimentTrigger } from "@/openapi";
import { control, Field } from "./stage-settings";

function describe(trigger: ExperimentTrigger, capability?: string) {
  return trigger.kind === "schedule"
    ? `Every ${trigger.hours} h`
    : `${trigger.threshold} failing traces in ${trigger.hours} h · ${capability ?? "Capability"}`;
}

/** Instructions sent to the experiment's agent on a schedule or when traces fail. */
export function ExperimentTriggers({
  experimentId,
  projectId,
  triggers,
  disabled,
}: {
  experimentId: string;
  projectId: string;
  triggers: ExperimentTrigger[];
  disabled: boolean;
}) {
  const qc = useQueryClient();
  const capabilities = useProjectCapabilitiesQuery(projectId);
  const names = new Map((capabilities.data?.results ?? []).map((item) => [item.id, item.name]));
  const [kind, setKind] = useState<"schedule" | "failing_traces">("schedule");
  const [instruction, setInstruction] = useState("");
  const [capability, setCapability] = useState("");
  const [threshold, setThreshold] = useState(10);
  const [hours, setHours] = useState(24);
  const [sends, setSends] = useState(5);
  const [cap, setCap] = useState("");
  const add = useMutation({
    mutationFn: () =>
      apiClient.experiments.experimentsTriggersCreate({
        experimentTriggerInputRequest: {
          capability: kind === "failing_traces" ? capability : null,
          hours,
          instruction,
          kind,
          maxSends: sends,
          maxSpendCredits: cap.trim() ? cap.trim() : undefined,
          threshold: kind === "failing_traces" ? threshold : null,
        },
        id: experimentId,
      }),
    onSuccess: () => {
      setInstruction("");
      invalidateExperiment(qc, experimentId);
    },
  });
  const remove = useMutation({
    mutationFn: (trigger: string) =>
      apiClient.experiments.experimentsTriggersDestroy({ id: experimentId, trigger }),
    onSuccess: () => invalidateExperiment(qc, experimentId),
  });
  const failure = add.error ?? remove.error;
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button size="sm" variant="secondary">
          Triggers
          {triggers.length > 0 && <span className="text-muted-foreground">{triggers.length}</span>}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="flex max-h-[70vh] w-96 flex-col gap-3 overflow-y-auto p-3 text-xs"
        side="left"
      >
        {triggers.length ? (
          <ul className="space-y-2">
            {triggers.map((trigger) => (
              <li className="flex items-start gap-2" key={trigger.id}>
                <span className="min-w-0 flex-1">
                  <span className="block">
                    {describe(trigger, names.get(trigger.capability ?? ""))}
                  </span>
                  <span
                    className="block truncate text-muted-foreground"
                    title={trigger.instruction}
                  >
                    {trigger.instruction}
                  </span>
                  <span className="block text-muted-foreground">
                    {trigger.sends} of {trigger.maxSends} sent
                    {trigger.maxSpendCredits &&
                      ` · stops at ${Number(trigger.maxSpendCredits).toLocaleString("en-US")} credits charged`}
                    {trigger.sends >= trigger.maxSends
                      ? " · ended"
                      : trigger.nextAt
                        ? ` · next ${new Date(trigger.nextAt).toLocaleString()}`
                        : ""}
                  </span>
                </span>
                <Button
                  aria-label="Remove trigger"
                  disabled={disabled || remove.isPending}
                  onClick={() => remove.mutate(trigger.id)}
                  size="icon-xs"
                  variant="ghost"
                >
                  <Icon.close />
                </Button>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-muted-foreground">None</p>
        )}
        <form
          className="flex flex-col gap-2 border-t border-border/70 pt-3"
          onSubmit={(event) => {
            event.preventDefault();
            add.mutate();
          }}
        >
          <p className="font-medium">New trigger</p>
          <select
            aria-label="Trigger kind"
            className={control}
            disabled={disabled}
            onChange={(event) => setKind(event.target.value as typeof kind)}
            value={kind}
          >
            <option value="schedule">Schedule</option>
            <option value="failing_traces">Failing traces</option>
          </select>
          <Field label="Instruction to the lead">
            <Textarea
              className="min-h-16 text-xs"
              disabled={disabled}
              maxLength={8000}
              onChange={(event) => setInstruction(event.target.value)}
              required
              value={instruction}
            />
          </Field>
          {kind === "failing_traces" && (
            <div className="grid grid-cols-[minmax(0,1fr)_96px] gap-2">
              <Field label="Capability">
                <select
                  aria-label="Capability"
                  className={control}
                  disabled={disabled}
                  onChange={(event) => setCapability(event.target.value)}
                  required
                  value={capability}
                >
                  <option value="">Choose</option>
                  {(capabilities.data?.results ?? []).map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="Failing traces">
                <Input
                  min={1}
                  onChange={(event) => setThreshold(Number(event.target.value))}
                  type="number"
                  value={threshold}
                />
              </Field>
            </div>
          )}
          <div className="grid grid-cols-2 gap-2">
            <Field label={kind === "schedule" ? "Every, hours" : "Window, hours"}>
              <Input
                max={720}
                min={1}
                onChange={(event) => setHours(Number(event.target.value))}
                type="number"
                value={hours}
              />
            </Field>
            <Field label="Sends, at most">
              <Input
                max={100}
                min={1}
                onChange={(event) => setSends(Number(event.target.value))}
                type="number"
                value={sends}
              />
            </Field>
            <Field label="Charged credits, at most">
              <Input
                aria-label="Charged credits, at most"
                inputMode="decimal"
                onChange={(event) => setCap(event.target.value)}
                placeholder="No cap"
                value={cap}
              />
            </Field>
          </div>
          {failure && (
            <Alert variant="destructive">
              {errorMessage(failure, "Could not save the trigger.")}
            </Alert>
          )}
          <Button
            disabled={disabled || add.isPending || !instruction.trim()}
            size="sm"
            type="submit"
          >
            Add
          </Button>
        </form>
      </PopoverContent>
    </Popover>
  );
}
