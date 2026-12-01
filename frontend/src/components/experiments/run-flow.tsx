import { useRef, useState } from "react";

import { useMutation } from "@tanstack/react-query";

import apiClient from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { errorMessage } from "@/lib/notify";
import type { ExperimentPlan, ExperimentRun, ExperimentRunSummary } from "@/openapi";
import type { FlowDocument, FlowParameter } from "./flow";
import { control, Field } from "./stage-settings";

function parse(parameter: FlowParameter, raw: string): unknown {
  if (parameter.type === "string" || parameter.type === "data") return raw;
  if (parameter.type === "boolean") return raw === "true";
  return JSON.parse(raw);
}

/** Review a run of the saved flow, then start exactly what was reviewed. */
export function RunFlow({
  experimentId,
  flow,
  disabled,
  previous,
  save,
  onStarted,
}: {
  experimentId: string;
  flow: FlowDocument;
  disabled: boolean;
  /** An ended run whose unchanged stages may be reused. */
  previous?: ExperimentRunSummary;
  /** Saves the draft first and returns the revision to run. */
  save: () => Promise<number>;
  onStarted: (run: ExperimentRun) => void;
}) {
  const [open, setOpen] = useState(false);
  const [values, setValues] = useState<Record<string, string>>({});
  const [reuse, setReuse] = useState(false);
  const [rerunFrom, setRerunFrom] = useState("");
  const [plan, setPlan] = useState<ExperimentPlan | null>(null);
  const [error, setError] = useState("");
  const request = useRef({ fingerprint: "", key: "" });
  const options = () => {
    const parameters: Record<string, unknown> = {};
    for (const parameter of flow.parameters) {
      const raw = values[parameter.name];
      if (raw === undefined || raw === "") continue;
      try {
        parameters[parameter.name] = parse(parameter, raw);
      } catch {
        throw new Error(`Enter a valid ${parameter.type} for ${parameter.name}.`);
      }
    }
    return {
      parameters,
      rerunFrom: reuse && rerunFrom ? [rerunFrom] : [],
      reuseRun: reuse && previous ? previous.id : null,
    };
  };
  const review = useMutation({
    mutationFn: async () => {
      const revision = await save();
      return apiClient.experiments.experimentsPlanCreate({
        experimentRunOptionsRequest: { ...options(), revision },
        id: experimentId,
      });
    },
    onError: (e) => setError(errorMessage(e)),
    onSuccess: (next) => {
      setError("");
      setPlan(next);
    },
  });
  const start = useMutation({
    mutationFn: () => {
      if (!plan) throw new Error("Review the run first.");
      if (request.current.fingerprint !== plan.fingerprint)
        request.current = { fingerprint: plan.fingerprint, key: crypto.randomUUID() };
      return apiClient.experiments.experimentsRunCreate({
        experimentStartRequest: {
          ...options(),
          plan: plan.fingerprint,
          requestKey: request.current.key,
          revision: plan.revision,
        },
        id: experimentId,
      });
    },
    onError: (e) => setError(errorMessage(e)),
    onSuccess: (run) => {
      // A started run's key is spent: the next review of the same plan starts a new run.
      request.current = { fingerprint: "", key: "" };
      setOpen(false);
      setPlan(null);
      onStarted(run);
    },
  });
  return (
    <Popover
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) setPlan(null);
      }}
      open={open}
    >
      <PopoverTrigger asChild>
        <Button disabled={disabled} size="sm" variant="secondary">
          <Icon.play />
          {start.isPending ? "Starting…" : "Run"}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="flex max-h-[70vh] w-96 flex-col gap-3 overflow-y-auto p-3"
        side="left"
      >
        {error && <Alert variant="destructive">{error}</Alert>}
        {plan ? (
          <>
            <div>
              <p className="text-xs text-muted-foreground">Review run · Revision {plan.revision}</p>
              <p className="text-2xl tabular-nums">
                {plan.executions}
                <span className="ml-2 text-sm text-muted-foreground">execution requests</span>
              </p>
              <p className="text-xs text-muted-foreground">
                {plan.reused} reused · Cost estimate unavailable · Stops after {plan.deadlineHours}{" "}
                hours
              </p>
            </div>
            {Object.keys(plan.resources).length > 0 && (
              <ul className="flex flex-wrap gap-1.5 text-xs">
                {Object.entries(plan.resources).map(([tool, count]) => (
                  <li className="rounded-sm border border-border px-1.5 py-0.5" key={tool}>
                    {count} × {tool.replaceAll("_", " ")}
                  </li>
                ))}
              </ul>
            )}
            <section aria-label="Resolved work" className="space-y-1">
              <p className="text-xs font-medium">Resolved work</p>
              <ul className="space-y-1 text-xs">
                {plan.entries.map((entry) => (
                  <li className="grid grid-cols-[64px_minmax(0,1fr)] gap-2" key={entry.node}>
                    <span className="text-muted-foreground">{entry.action}</span>
                    <span className="min-w-0">
                      <span className="block truncate">{entry.title}</span>
                      <span className="block truncate text-muted-foreground">{entry.reason}</span>
                    </span>
                  </li>
                ))}
              </ul>
            </section>
            <div className="flex items-center justify-between gap-2">
              <Button onClick={() => setPlan(null)} size="sm" variant="secondary">
                Edit run options
              </Button>
              <Button disabled={start.isPending} onClick={() => start.mutate()} size="sm">
                {start.isPending ? "Starting…" : "Start reviewed run"}
              </Button>
            </div>
          </>
        ) : (
          <form
            className="flex flex-col gap-3"
            onSubmit={(event) => {
              event.preventDefault();
              review.mutate();
            }}
          >
            {previous && (
              <>
                <label className="flex items-center gap-2 text-xs">
                  <Checkbox checked={reuse} onCheckedChange={(next) => setReuse(next === true)} />
                  Reuse recorded results of run {previous.number}
                </label>
                {reuse && (
                  <Field label="Rerun from">
                    <select
                      aria-label="Rerun from"
                      className={control}
                      onChange={(event) => setRerunFrom(event.target.value)}
                      value={rerunFrom}
                    >
                      <option value="">Changed steps</option>
                      {flow.nodes.map((node) => (
                        <option key={node.id} value={node.id}>
                          {node.title}
                        </option>
                      ))}
                    </select>
                  </Field>
                )}
              </>
            )}
            {flow.parameters.map((parameter) => (
              <Field hint={parameter.description} key={parameter.name} label={parameter.name}>
                {parameter.type === "boolean" ? (
                  <select
                    aria-label={parameter.name}
                    className={control}
                    onChange={(event) =>
                      setValues({ ...values, [parameter.name]: event.target.value })
                    }
                    value={values[parameter.name] ?? String(parameter.default ?? "")}
                  >
                    {parameter.default === undefined && <option value="">Choose</option>}
                    <option value="true">true</option>
                    <option value="false">false</option>
                  </select>
                ) : (
                  <Input
                    aria-label={parameter.name}
                    onChange={(event) =>
                      setValues({ ...values, [parameter.name]: event.target.value })
                    }
                    placeholder={
                      parameter.default !== undefined
                        ? `Default ${JSON.stringify(parameter.default)}`
                        : "Required"
                    }
                    required={parameter.default === undefined}
                    value={values[parameter.name] ?? ""}
                  />
                )}
              </Field>
            ))}
            <Button disabled={review.isPending} size="sm" type="submit">
              {review.isPending ? "Reviewing…" : "Review run"}
            </Button>
          </form>
        )}
      </PopoverContent>
    </Popover>
  );
}
