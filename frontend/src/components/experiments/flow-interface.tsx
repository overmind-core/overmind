import { useState } from "react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type { StageKind } from "@/openapi";
import { type FlowDocument, type FlowParameter, portLabel } from "./flow";
import { control } from "./stage-settings";

const TYPES: FlowParameter["type"][] = [
  "string",
  "number",
  "integer",
  "boolean",
  "object",
  "array",
  "data",
  "model",
];

function parseDefault(type: FlowParameter["type"], raw: string) {
  if (type === "string" || type === "data") return raw;
  const value = JSON.parse(raw);
  const ok = {
    array: Array.isArray(value),
    boolean: typeof value === "boolean",
    integer: Number.isInteger(value),
    model:
      typeof value === "string" || (!!value && typeof value === "object" && !Array.isArray(value)),
    number: typeof value === "number",
    object: !!value && typeof value === "object" && !Array.isArray(value),
  }[type];
  if (!ok) throw new Error();
  return value;
}

/** The latest list with the popover's additions and removals applied, so a revision that
 *  arrived while it was open keeps what the popover did not touch. */
function merge<T>(opened: T[], edited: T[], latest: T[], id: (item: T) => string) {
  const kept = new Set(edited.map(id));
  const removed = new Set(opened.map(id).filter((key) => !kept.has(key)));
  const held = new Set(opened.map(id));
  const result = latest.filter((item) => !removed.has(id(item)));
  for (const item of edited)
    if (!held.has(id(item)) && !result.some((other) => id(other) === id(item))) result.push(item);
  return result;
}
const parameterId = (parameter: FlowParameter) => parameter.name;
const outputId = (output: FlowDocument["outputs"][number]) => `${output.node}.${output.port}`;

/** The run parameters a flow declares and the stage outputs a run retains. */
export function FlowInterface({
  flow,
  catalog,
  disabled,
  onChange,
}: {
  flow: () => FlowDocument;
  catalog: Map<string, StageKind>;
  disabled: boolean;
  onChange: (flow: FlowDocument) => void;
}) {
  const [open, setOpen] = useState(false);
  const [opened, setOpened] = useState<FlowDocument>(flow);
  const [draft, setDraft] = useState<FlowDocument>(flow);
  const [name, setName] = useState("");
  const [type, setType] = useState<FlowParameter["type"]>("string");
  const [fallback, setFallback] = useState("");
  const [output, setOutput] = useState("");
  const [error, setError] = useState("");
  const outputs = draft.nodes.flatMap((node) =>
    (catalog.get(node.kind)?.outputs ?? []).map((port) => ({
      label: `${node.title} · ${portLabel(port.name)}`,
      value: `${node.id}.${port.name}`,
    }))
  );
  const add = () => {
    if (!/^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(name))
      return setError("Use a parameter name beginning with a letter.");
    if (draft.parameters.some((parameter) => parameter.name === name))
      return setError(`A parameter is already named ${name}.`);
    const parameter: FlowParameter = { name, type };
    if (fallback) {
      try {
        parameter.default = parseDefault(type, fallback);
      } catch {
        return setError(`Enter a valid ${type} default.`);
      }
    }
    setDraft({ ...draft, parameters: [...draft.parameters, parameter] });
    setName("");
    setFallback("");
    setError("");
  };
  return (
    <Popover
      onOpenChange={(next) => {
        setOpen(next);
        if (next) {
          setOpened(flow());
          setDraft(flow());
        }
      }}
      open={open}
    >
      <PopoverTrigger asChild>
        <Button size="sm" variant="secondary">
          Inputs & outputs
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="flex max-h-[70vh] w-96 flex-col gap-3 overflow-y-auto p-3 text-xs"
        side="left"
      >
        <section className="space-y-1.5">
          <p className="font-medium">Run parameters</p>
          {draft.parameters.length ? (
            <ul className="space-y-1">
              {draft.parameters.map((parameter) => (
                <li className="flex items-center gap-2" key={parameter.name}>
                  <span className="min-w-0 flex-1 truncate">
                    {parameter.name}
                    <span className="ml-1.5 text-muted-foreground">
                      {parameter.type}
                      {parameter.default !== undefined && ` · ${JSON.stringify(parameter.default)}`}
                    </span>
                  </span>
                  <Button
                    aria-label={`Remove ${parameter.name}`}
                    disabled={disabled}
                    onClick={() =>
                      setDraft({
                        ...draft,
                        parameters: draft.parameters.filter((item) => item !== parameter),
                      })
                    }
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
          <div className="grid grid-cols-[minmax(0,1fr)_96px] gap-1.5">
            <Input
              aria-label="Parameter name"
              disabled={disabled}
              onChange={(event) => setName(event.target.value)}
              placeholder="Name"
              value={name}
            />
            <select
              aria-label="Parameter type"
              className={control}
              disabled={disabled}
              onChange={(event) => setType(event.target.value as FlowParameter["type"])}
              value={type}
            >
              {TYPES.map((item) => (
                <option key={item}>{item}</option>
              ))}
            </select>
            <Input
              aria-label="Parameter default"
              disabled={disabled}
              onChange={(event) => setFallback(event.target.value)}
              placeholder="Default (optional)"
              value={fallback}
            />
            <Button disabled={disabled || !name} onClick={add} variant="secondary">
              Add
            </Button>
          </div>
        </section>
        <section className="space-y-1.5">
          <p className="font-medium">Retained outputs</p>
          {draft.outputs.length ? (
            <ul className="space-y-1">
              {draft.outputs.map((item) => (
                <li className="flex items-center gap-2" key={`${item.node}.${item.port}`}>
                  <span className="min-w-0 flex-1 truncate">
                    {outputs.find((option) => option.value === `${item.node}.${item.port}`)
                      ?.label ?? `${item.node} · ${item.port}`}
                  </span>
                  <Button
                    aria-label={`Remove ${item.node} ${item.port}`}
                    disabled={disabled}
                    onClick={() =>
                      setDraft({
                        ...draft,
                        outputs: draft.outputs.filter((value) => value !== item),
                      })
                    }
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
          <div className="grid grid-cols-[minmax(0,1fr)_auto] gap-1.5">
            <select
              aria-label="Choose an output"
              className={control}
              disabled={disabled}
              onChange={(event) => setOutput(event.target.value)}
              value={output}
            >
              <option value="">Choose an output</option>
              {outputs.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
            <Button
              disabled={disabled || !output}
              onClick={() => {
                const [node, port] = output.split(".");
                if (!draft.outputs.some((item) => item.node === node && item.port === port))
                  setDraft({ ...draft, outputs: [...draft.outputs, { node, port }] });
                setOutput("");
              }}
              variant="secondary"
            >
              Add
            </Button>
          </div>
        </section>
        {error && <Alert variant="destructive">{error}</Alert>}
        <Button
          disabled={disabled}
          onClick={() => {
            const latest = flow();
            onChange({
              ...latest,
              outputs: merge(opened.outputs, draft.outputs, latest.outputs, outputId),
              parameters: merge(
                opened.parameters,
                draft.parameters,
                latest.parameters,
                parameterId
              ),
            });
            setOpen(false);
          }}
          size="sm"
        >
          Apply
        </Button>
      </PopoverContent>
    </Popover>
  );
}
