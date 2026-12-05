import { useRef, useState } from "react";

import { useMutation } from "@tanstack/react-query";

import apiClient from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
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
import { errorMessage } from "@/lib/notify";
import type { ExperimentPlan, ExperimentRunInputRequestOperatorEnum } from "@/openapi";
import type { ExperimentDocument, ExperimentRecord, ExperimentRun } from "./document";
import { RunReview } from "./run-review";

export function RunFlow({
  experiment,
  document,
  save,
  onStarted,
  disabled,
  previous,
}: {
  experiment: string;
  document: ExperimentDocument;
  save: () => Promise<number>;
  onStarted: (record: ExperimentRecord, runId: string | undefined) => void;
  disabled: boolean;
  previous?: ExperimentRun;
}) {
  const [open, setOpen] = useState(false);
  const [plan, setPlan] = useState<ExperimentPlan>();
  const [values, setValues] = useState<Record<string, string>>({});
  const [reuse, setReuse] = useState(false);
  const [rerunFrom, setRerunFrom] = useState("changed");
  const [operator, setOperator] = useState<ExperimentRunInputRequestOperatorEnum>("suggest");
  const reusable =
    previous?.execution === "flow" &&
    ["completed", "unmet"].includes(previous.state) &&
    previous.nodes.some((node) => Object.keys(node.outputs).length > 0);
  const request = useRef({ identity: "", key: "" });
  const parameters = document.parameters ?? {};
  const review = useMutation({
    mutationFn: async () => {
      const bindings: Record<string, unknown> = {};
      for (const [name, definition] of Object.entries(parameters)) {
        const value = values[name];
        if (value === undefined || value === "") continue;
        try {
          bindings[name] = definition.type === "string" ? value : JSON.parse(value);
        } catch {
          throw new Error(`${name}: enter a valid ${definition.type}`);
        }
      }
      const revision = await save();
      const reuseOptions =
        reusable && reuse
          ? {
              rerunFrom: rerunFrom === "changed" ? [] : [rerunFrom.slice(5)],
              reuseRun: previous.id,
            }
          : {};
      return apiClient.researchExperiments.researchExperimentsPlanCreate({
        experimentPlanInputRequest: { parameters: bindings, revision, ...reuseOptions },
        id: experiment,
      });
    },
    onSuccess: setPlan,
  });
  const run = useMutation({
    mutationFn: async () => {
      if (!plan) throw new Error("Review this run before starting");
      const identity = JSON.stringify([plan.fingerprint, operator]);
      if (request.current.identity !== identity)
        request.current = { identity, key: crypto.randomUUID() };
      return apiClient.researchExperiments.researchExperimentsRunCreate({
        experimentRunInputRequest: {
          operator,
          parameters: plan.parameters,
          planFingerprint: plan.fingerprint,
          requestKey: request.current.key,
          rerunFrom: plan.rerunFrom,
          reuseRun: plan.reuseRun ?? undefined,
          revision: plan.revision,
        },
        id: experiment,
      });
    },
    onError: () => setOpen(true),
    onSuccess: (result) => {
      const record = result.record as unknown as ExperimentRecord;
      const started = record.runs.find(
        (run) => run.request_key === `flow:${experiment}:${request.current.key}`
      );
      request.current = { identity: "", key: "" };
      setOpen(false);
      setPlan(undefined);
      onStarted(record, started?.id);
    },
  });
  return (
    <Popover
      onOpenChange={(next) => {
        if (!run.isPending) setOpen(next);
      }}
      open={open}
    >
      <PopoverTrigger asChild>
        <Button disabled={disabled || run.isPending} size="sm">
          <Icon.play />
          {run.isPending ? "Starting…" : "Run"}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        className="max-h-[72vh] w-[26rem] max-w-[calc(100vw-2rem)] space-y-3 overflow-auto p-3"
      >
        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            if (plan) run.mutate();
            else review.mutate();
          }}
        >
          {plan ? (
            <>
              <RunReview plan={plan} />
              <p className="text-xs">
                Monitoring:{" "}
                {operator === "remediate" ? "Apply permitted corrections" : "Suggest corrections"}
              </p>
            </>
          ) : (
            <>
              <label className="grid gap-1.5 text-xs">
                <span>Monitoring</span>
                <Select
                  onValueChange={(value) =>
                    setOperator(value as ExperimentRunInputRequestOperatorEnum)
                  }
                  value={operator}
                >
                  <SelectTrigger aria-label="Monitoring" size="sm">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="suggest">Suggest corrections</SelectItem>
                    <SelectItem value="remediate">Apply permitted corrections</SelectItem>
                  </SelectContent>
                </Select>
              </label>
              {reusable && (
                <div className="space-y-2">
                  <label className="flex items-center gap-2 text-xs">
                    <Checkbox
                      checked={reuse}
                      onCheckedChange={(checked) => setReuse(checked === true)}
                    />
                    Reuse recorded development results
                  </label>
                  {reuse && (
                    <label className="grid gap-1.5 text-xs">
                      <span>Rerun from</span>
                      <Select onValueChange={setRerunFrom} value={rerunFrom}>
                        <SelectTrigger aria-label="Rerun from" size="sm">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="changed">Changed steps</SelectItem>
                          {document.nodes.map((node) => (
                            <SelectItem key={node.id} value={`node:${node.id}`}>
                              {node.title}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                    </label>
                  )}
                </div>
              )}
              {Object.entries(parameters).map(([name, definition]) => (
                <label className="grid gap-1.5 text-xs" key={name}>
                  <span>{name}</span>
                  {definition.enum?.length || definition.type === "boolean" ? (
                    <Select
                      onValueChange={(value) =>
                        setValues((current) => ({ ...current, [name]: value }))
                      }
                      value={
                        values[name] ??
                        (definition.default == null ? undefined : String(definition.default))
                      }
                    >
                      <SelectTrigger aria-label={name} size="sm">
                        <SelectValue placeholder={`Choose ${name}`} />
                      </SelectTrigger>
                      <SelectContent>
                        {(definition.enum ?? [true, false]).map((value) => (
                          <SelectItem
                            key={JSON.stringify(value)}
                            value={typeof value === "string" ? value : JSON.stringify(value)}
                          >
                            {String(value)}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  ) : (
                    <Input
                      onChange={(event) =>
                        setValues((current) => ({ ...current, [name]: event.target.value }))
                      }
                      placeholder={
                        definition.default == null
                          ? definition.type
                          : typeof definition.default === "string"
                            ? definition.default
                            : JSON.stringify(definition.default)
                      }
                      required={definition.required !== false && definition.default == null}
                      size="sm"
                      value={values[name] ?? ""}
                    />
                  )}
                  {definition.description && (
                    <span className="text-muted-foreground">{definition.description}</span>
                  )}
                </label>
              ))}
            </>
          )}
          {(run.error || review.error) && (
            <Alert variant="destructive">{errorMessage(run.error || review.error)}</Alert>
          )}
          {plan && (
            <Button
              disabled={run.isPending}
              onClick={() => {
                setPlan(undefined);
                run.reset();
                review.reset();
              }}
              size="xs"
              variant="secondary"
            >
              Edit run options
            </Button>
          )}
          <Button
            className="w-full"
            disabled={disabled || run.isPending || review.isPending}
            size="sm"
            type="submit"
          >
            <Icon.play />
            {run.isPending
              ? "Starting…"
              : review.isPending
                ? "Reviewing…"
                : plan
                  ? "Start reviewed run"
                  : "Review run"}
          </Button>
        </form>
      </PopoverContent>
    </Popover>
  );
}
