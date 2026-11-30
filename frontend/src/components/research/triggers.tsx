import { useRef, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import api from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { formatSmart } from "@/components/ui/datetime";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { errorMessage } from "@/lib/notify";
import { type ExperimentTrigger, ExperimentTriggerKindEnum } from "@/openapi";
import type { ExperimentDocument } from "./document";

const KINDS = [
  { label: "Schedule", value: ExperimentTriggerKindEnum.schedule },
  { label: "Failing traces", value: ExperimentTriggerKindEnum.failing_traces },
];

export const triggerCondition = (trigger: ExperimentTrigger) =>
  trigger.kind === ExperimentTriggerKindEnum.schedule
    ? `Every ${trigger.everyHours} h`
    : trigger.kind === ExperimentTriggerKindEnum.failing_traces
      ? `${trigger.threshold} failing traces in ${trigger.everyHours} h · ${trigger.capabilityName}`
      : trigger.kind === ExperimentTriggerKindEnum.dataset
        ? "Dataset publication"
        : "API event";

export const triggerState = (trigger: ExperimentTrigger) =>
  [
    trigger.maxSends == null
      ? `${trigger.sends} sent`
      : `${trigger.sends} of ${trigger.maxSends} sent`,
    trigger.enabled ? `next ${formatSmart(trigger.nextAt)}` : "ended",
    trigger.note,
  ]
    .filter(Boolean)
    .join(" · ");

export function ExperimentTriggers({
  experimentId,
  projectId,
  disabled,
}: {
  experimentId: string;
  projectId: string;
  disabled: boolean;
}) {
  const client = useQueryClient();
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<ExperimentTriggerKindEnum>(ExperimentTriggerKindEnum.schedule);
  const [instruction, setInstruction] = useState("");
  const [everyHours, setEveryHours] = useState("24");
  const [maxSends, setMaxSends] = useState("5");
  const [capability, setCapability] = useState("");
  const [threshold, setThreshold] = useState("10");
  const request = useRef({ identity: "", key: "" });
  const countsTraces = kind === ExperimentTriggerKindEnum.failing_traces;
  const queryKey = ["research-experiment-triggers", experimentId];
  const triggers = useQuery({
    enabled: open,
    queryFn: () => api.researchExperiments.researchExperimentsTriggersList({ id: experimentId }),
    queryKey,
  });
  const capabilities = useQuery({
    enabled: open && countsTraces,
    queryFn: () => api.capabilities.capabilitiesList({ pageSize: 100, project: projectId }),
    queryKey: ["capabilities", projectId],
  });
  const refresh = () => client.invalidateQueries({ queryKey });
  const add = useMutation({
    mutationFn: async () => {
      const detail = await api.researchExperiments.researchExperimentsRetrieve({
        id: experimentId,
      });
      const document = (detail.record as { document: ExperimentDocument }).document;
      const input = {
        _configuration: {
          budget: {},
          mandate: {
            authority: "observe" as const,
            constraints: {},
            experiment: experimentId,
            families: ["read", "author"] as ("read" | "author")[],
            sources: document.nodes
              .filter((node) => node.kind === "data")
              .map((node) => ({
                descendants: true,
                fingerprint: String(node.config.fingerprint),
                id: String(node.config.cell),
                kind: "cell" as const,
              })),
          },
          revision: "current" as const,
        },
        capability: countsTraces ? capability : null,
        everyHours: Number(everyHours),
        instruction: instruction.trim(),
        kind,
        maxSends: Number(maxSends),
        target: "investigate" as const,
        threshold: countsTraces ? Number(threshold) : null,
      };
      const identity = JSON.stringify(input);
      if (request.current.identity !== identity)
        request.current = { identity, key: crypto.randomUUID() };
      return api.researchExperiments.researchExperimentsTriggersCreate({
        experimentTriggerInputRequest: { ...input, requestKey: request.current.key },
        id: experimentId,
      });
    },
    onSuccess: () => {
      request.current = { identity: "", key: "" };
      setInstruction("");
      void refresh();
    },
  });
  const remove = useMutation({
    mutationFn: (trigger: string) =>
      api.researchExperiments.researchExperimentsTriggersDestroy({ id: experimentId, trigger }),
    onSuccess: refresh,
  });
  const failure = triggers.error || add.error || remove.error;
  const incomplete = !instruction.trim() || (countsTraces && !capability);
  return (
    <Popover onOpenChange={setOpen} open={open}>
      <PopoverTrigger asChild>
        <Button disabled={disabled} size="sm" variant="outline">
          <Icon.history />
          Triggers
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-96 space-y-4 p-3">
        <div className="space-y-2">
          <h3 className="text-xs font-medium">Triggers</h3>
          {triggers.data?.length === 0 && <p className="text-muted-foreground text-xs">None</p>}
          {triggers.data?.map((trigger) => (
            <div className="flex items-start gap-2 text-xs" key={trigger.id}>
              <div className="min-w-0 flex-1">
                <p className="truncate">{triggerCondition(trigger)}</p>
                <p className="truncate text-muted-foreground">{trigger.instruction}</p>
                <p className="text-muted-foreground">{triggerState(trigger)}</p>
              </div>
              <Button
                aria-label={`Remove trigger: ${triggerCondition(trigger)}`}
                disabled={remove.isPending}
                onClick={() => remove.mutate(trigger.id)}
                size="icon-xs"
                variant="ghost"
              >
                <Icon.close />
              </Button>
            </div>
          ))}
        </div>
        <form
          className="space-y-2 border-border border-t pt-3"
          onSubmit={(event) => {
            event.preventDefault();
            add.mutate();
          }}
        >
          <h3 className="text-xs font-medium">New trigger</h3>
          <Select
            onValueChange={(value) => setKind(value as ExperimentTriggerKindEnum)}
            value={kind}
          >
            <SelectTrigger aria-label="Trigger kind" size="sm">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {KINDS.map((item) => (
                <SelectItem key={item.value} value={item.value}>
                  {item.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Textarea
            aria-label="Instruction to the lead"
            className="text-xs"
            maxLength={8000}
            onChange={(event) => setInstruction(event.target.value)}
            placeholder="Instruction to the lead"
            required
            rows={3}
            value={instruction}
          />
          {countsTraces && (
            <div className="flex gap-2">
              <Select onValueChange={setCapability} value={capability}>
                <SelectTrigger aria-label="Capability" className="min-w-0 flex-1" size="sm">
                  <SelectValue placeholder="Capability" />
                </SelectTrigger>
                <SelectContent>
                  {capabilities.data?.results.map((item) => (
                    <SelectItem key={item.id} value={item.id}>
                      {item.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <label className="flex items-center gap-1 text-muted-foreground text-xs">
                Failing traces
                <Input
                  aria-label="Failing traces threshold"
                  className="w-20"
                  min={1}
                  onChange={(event) => setThreshold(event.target.value)}
                  required
                  size="sm"
                  type="number"
                  value={threshold}
                />
              </label>
            </div>
          )}
          <div className="flex items-center gap-2 text-muted-foreground text-xs">
            <label className="flex items-center gap-1">
              {countsTraces ? "Window, hours" : "Every, hours"}
              <Input
                aria-label={countsTraces ? "Window in hours" : "Interval in hours"}
                className="w-16"
                max={720}
                min={1}
                onChange={(event) => setEveryHours(event.target.value)}
                required
                size="sm"
                type="number"
                value={everyHours}
              />
            </label>
            <label className="flex items-center gap-1">
              Sends, at most
              <Input
                aria-label="Maximum sends"
                className="w-16"
                max={100}
                min={1}
                onChange={(event) => setMaxSends(event.target.value)}
                required
                size="sm"
                type="number"
                value={maxSends}
              />
            </label>
            <Button
              className="ml-auto"
              disabled={incomplete || add.isPending}
              size="sm"
              type="submit"
              variant="secondary"
            >
              Add
            </Button>
          </div>
        </form>
        {!!failure && (
          <Alert className="text-xs">{errorMessage(failure, "Could not save the trigger.")}</Alert>
        )}
      </PopoverContent>
    </Popover>
  );
}
