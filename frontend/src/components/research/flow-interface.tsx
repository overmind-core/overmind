import { useState } from "react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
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
import { blockPorts } from "./canvas-document";
import type { ExperimentDocument } from "./document";

type Parameter = NonNullable<ExperimentDocument["parameters"]>[string];

export function FlowInterface({
  document,
  disabled,
  onChange,
}: {
  document: () => ExperimentDocument;
  disabled: boolean;
  onChange: (document: ExperimentDocument) => void;
}) {
  const [draft, setDraft] = useState<ExperimentDocument | null>(null);
  const [error, setError] = useState("");
  const [name, setName] = useState("");
  const [type, setType] = useState("string");
  const [value, setValue] = useState("");
  const [output, setOutput] = useState("");
  const updateParameter = (key: string, parameter?: Parameter) => {
    if (!draft) return;
    const parameters = { ...draft.parameters };
    if (parameter) parameters[key] = parameter;
    else delete parameters[key];
    setDraft({ ...draft, parameters });
  };
  return (
    <Popover
      onOpenChange={(open) => {
        setDraft(open ? document() : null);
        setError("");
      }}
      open={draft !== null}
    >
      <PopoverTrigger asChild>
        <Button disabled={disabled} size="sm" variant="outline">
          <Icon.settings />
          Inputs & outputs
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-96 space-y-4">
        {draft && (
          <>
            <div className="space-y-2">
              <h3 className="text-xs font-medium">Run parameters</h3>
              {Object.entries(draft.parameters ?? {}).map(([key, parameter]) => (
                <div className="flex items-center gap-2 text-xs" key={key}>
                  <code className="min-w-0 flex-1 truncate">{key}</code>
                  <span className="text-muted-foreground">{parameter.type}</span>
                  <Button
                    aria-label={`Remove parameter ${key}`}
                    onClick={() => updateParameter(key)}
                    size="icon-xs"
                    variant="ghost"
                  >
                    <Icon.close />
                  </Button>
                </div>
              ))}
              <form
                className="space-y-2"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (!/^[a-zA-Z][a-zA-Z0-9_]*$/.test(name)) {
                    setError("Use a parameter name beginning with a letter.");
                    return;
                  }
                  try {
                    const parsed =
                      value === "" ? undefined : type === "string" ? value : JSON.parse(value);
                    updateParameter(name, {
                      type,
                      ...(parsed === undefined ? {} : { default: parsed }),
                      required: true,
                    });
                    setName("");
                    setValue("");
                    setError("");
                  } catch {
                    setError(`Enter a valid ${type} default.`);
                  }
                }}
              >
                <div className="flex gap-2">
                  <Input
                    aria-label="Parameter name"
                    onChange={(event) => setName(event.target.value)}
                    placeholder="Parameter name"
                    required
                    size="sm"
                    value={name}
                  />
                  <Select onValueChange={setType} value={type}>
                    <SelectTrigger aria-label="Parameter type" size="sm">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {["string", "number", "integer", "boolean", "object", "array"].map((kind) => (
                        <SelectItem key={kind} value={kind}>
                          {kind}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <div className="flex gap-2">
                  <Input
                    aria-label="Parameter default"
                    onChange={(event) => setValue(event.target.value)}
                    placeholder="Default (optional)"
                    size="sm"
                    value={value}
                  />
                  <Button size="sm" type="submit" variant="secondary">
                    Add
                  </Button>
                </div>
              </form>
            </div>
            <div className="space-y-2 border-t border-border pt-3">
              <h3 className="text-xs font-medium">Retained outputs</h3>
              {Object.entries(draft.outputs ?? {}).map(([key, binding]) => (
                <div className="flex items-center gap-2 text-xs" key={key}>
                  <span className="min-w-0 flex-1 truncate">
                    {key} · {binding.node}.{binding.port}
                  </span>
                  <Button
                    aria-label={`Remove output ${key}`}
                    onClick={() => {
                      const outputs = { ...draft.outputs };
                      delete outputs[key];
                      setDraft({ ...draft, outputs });
                    }}
                    size="icon-xs"
                    variant="ghost"
                  >
                    <Icon.close />
                  </Button>
                </div>
              ))}
              <div className="flex gap-2">
                <Select onValueChange={setOutput} value={output}>
                  <SelectTrigger aria-label="Output port" className="min-w-0 flex-1" size="sm">
                    <SelectValue placeholder="Choose an output" />
                  </SelectTrigger>
                  <SelectContent>
                    {draft.nodes.flatMap((node) =>
                      Object.keys(blockPorts(node, "outputs")).map((port) => (
                        <SelectItem key={`${node.id}.${port}`} value={`${node.id}.${port}`}>
                          {node.title} · {port}
                        </SelectItem>
                      ))
                    )}
                  </SelectContent>
                </Select>
                <Button
                  disabled={!output}
                  onClick={() => {
                    const separator = output.indexOf(".");
                    const node = output.slice(0, separator);
                    const port = output.slice(separator + 1);
                    setDraft({
                      ...draft,
                      outputs: { ...draft.outputs, [`${node}_${port}`]: { node, port } },
                    });
                    setOutput("");
                  }}
                  size="sm"
                  variant="secondary"
                >
                  Add
                </Button>
              </div>
            </div>
            {error && <Alert variant="destructive">{error}</Alert>}
            <Button
              className="w-full"
              onClick={() => {
                if (JSON.stringify(draft) !== JSON.stringify(document())) onChange(draft);
                setDraft(null);
              }}
              size="sm"
            >
              Apply
            </Button>
          </>
        )}
      </PopoverContent>
    </Popover>
  );
}
