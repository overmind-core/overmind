import { type ReactNode, useEffect, useRef, useState } from "react";

import { SearchableSelect } from "@/components/evaluations/searchable-select";
import { rankedModels } from "@/components/finetuning/train/model-picker";
import { ModelOptionLabel } from "@/components/model-option-label";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { datasetDisplayName, useDatasetQuery, useProjectDatasetsQuery } from "@/hooks/use-datasets";
import { useModelCatalogQuery } from "@/hooks/use-finetuning";
import { cn } from "@/lib/utils";
import type { PinnedDataset, StageKind } from "@/openapi";
import { bind, type FlowDocument, type FlowNode, inputOptions, portLabel } from "./flow";
import { StageIcon } from "./stage-card";

export const control =
  "h-8 w-full min-w-0 rounded-sm border border-border bg-background px-2.5 text-sm leading-none transition-colors hover:border-foreground/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50";

export function Field({
  label,
  optional,
  action,
  hint,
  children,
}: {
  label: string;
  optional?: boolean;
  action?: ReactNode;
  hint?: string;
  children: ReactNode;
}) {
  return (
    <div className="flex min-w-0 flex-col">
      <div className="mb-1.5 flex min-h-5 min-w-0 items-center gap-2">
        <span className="min-w-0 flex-1 truncate text-xs leading-4 font-medium">
          {label}
          {optional && <span className="ml-1.5 font-normal text-muted-foreground">optional</span>}
        </span>
        {action}
      </div>
      {children}
      {hint && <p className="mt-1.5 text-xs leading-4 text-muted-foreground">{hint}</p>}
    </div>
  );
}

export function Disclosure({
  title,
  initialOpen = false,
  children,
}: {
  title: string;
  initialOpen?: boolean;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(initialOpen);
  return (
    <div className="min-w-0">
      <button
        aria-expanded={open}
        className="flex h-6 w-full items-center gap-1.5 rounded-sm text-left text-xs text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/50"
        onClick={() => setOpen(!open)}
        type="button"
      >
        <Icon.chevronDown className={cn("size-3 transition-transform", !open && "-rotate-90")} />
        {title}
      </button>
      {open && <div className="flex min-w-0 flex-col gap-3 pt-2">{children}</div>}
    </div>
  );
}

type Schema = {
  type?: string;
  title?: string;
  description?: string;
  enum?: string[];
  default?: unknown;
  minimum?: number;
  maximum?: number;
  properties?: Record<string, Schema>;
};

// The backend reads only a single-key object as a reference.
const isParameter = (value: unknown): value is { $parameter: string } =>
  !!value && typeof value === "object" && "$parameter" in value && Object.keys(value).length === 1;

const formatJson = (value: unknown) => (value === undefined ? "" : JSON.stringify(value, null, 2));

/** A JSON text field over a draft value. The user's text stays while it fails to parse or
 *  still reads as the value; a value changed elsewhere replaces it. */
function useJsonText(value: unknown, shown: unknown, onInvalid: (invalid: boolean) => void) {
  const [edit, setEdit] = useState<{ text: string; value?: string; invalid: boolean }>();
  const report = useRef(onInvalid);
  report.current = onInvalid;
  // Unmounting discards text that did not parse; the draft keeps the last valid value.
  useEffect(() => () => report.current(false), []);
  const current = JSON.stringify(value) ?? "";
  const kept = edit && (edit.invalid || edit.value === current) ? edit : undefined;
  return {
    discard: () => {
      setEdit(undefined);
      onInvalid(false);
    },
    invalid: !!kept?.invalid,
    /** Keeps the text and applies its value, or marks the field invalid when `parse` throws. */
    set: (text: string, parse: (text: string) => unknown, apply: (value: unknown) => void) => {
      let parsed: unknown;
      try {
        parsed = parse(text);
      } catch {
        setEdit({ invalid: true, text });
        onInvalid(true);
        return;
      }
      setEdit({ invalid: false, text, value: JSON.stringify(parsed) ?? "" });
      onInvalid(false);
      apply(parsed);
    },
    text: kept ? kept.text : formatJson(shown),
  };
}

/** One settings value, edited by its schema's type. */
function SettingInput({
  name,
  schema,
  value,
  disabled,
  onChange,
  onInvalid,
}: {
  name: string;
  schema: Schema;
  value: unknown;
  disabled: boolean;
  onChange: (value: unknown) => void;
  onInvalid: (invalid: boolean) => void;
}) {
  const json = useJsonText(value, value ?? schema.default, onInvalid);
  if (isParameter(value))
    return (
      <span className="inline-flex h-8 items-center gap-1.5 rounded-sm border border-border px-2 text-xs">
        <Icon.link className="size-3 text-muted-foreground" />
        Run parameter · {value.$parameter}
      </span>
    );
  if (schema.type === "boolean")
    return (
      <Switch
        aria-label={name}
        checked={Boolean(value ?? schema.default)}
        disabled={disabled}
        onCheckedChange={onChange}
      />
    );
  if (schema.enum)
    return (
      <select
        aria-label={name}
        className={control}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
        value={String(value ?? schema.default ?? "")}
      >
        {schema.enum.map((option) => (
          <option key={option} value={option}>
            {option}
          </option>
        ))}
      </select>
    );
  if (schema.type === "number" || schema.type === "integer" || schema.type === "string")
    return (
      <Input
        aria-label={name}
        disabled={disabled}
        max={schema.maximum}
        min={schema.minimum}
        onChange={(event) => {
          const raw = event.target.value;
          if (schema.type === "string") return onChange(raw || undefined);
          if (raw === "") return onChange(undefined);
          const number = Number(raw);
          if (Number.isFinite(number))
            onChange(schema.type === "integer" ? Math.trunc(number) : number);
        }}
        placeholder={schema.default !== undefined ? `Default ${String(schema.default)}` : undefined}
        step={schema.type === "integer" ? 1 : "any"}
        type={schema.type === "string" ? "text" : "number"}
        value={value === undefined || value === null ? "" : String(value)}
      />
    );
  return (
    <>
      <Textarea
        aria-invalid={json.invalid}
        aria-label={name}
        className="min-h-24 font-mono text-xs"
        disabled={disabled}
        onChange={(event) =>
          json.set(
            event.target.value,
            (text) => (text.trim() ? JSON.parse(text) : undefined),
            onChange
          )
        }
        spellCheck={false}
        value={json.text}
      />
      {json.invalid && <p className="text-xs text-destructive">Enter valid JSON.</p>}
    </>
  );
}

function SettingsFields({
  schema,
  values,
  skip,
  disabled,
  path = "",
  onChange,
  onInvalid,
}: {
  schema: Record<string, Schema>;
  values: Record<string, unknown>;
  skip: Set<string>;
  disabled: boolean;
  path?: string;
  onChange: (values: Record<string, unknown>) => void;
  onInvalid: (field: string, invalid: boolean) => void;
}) {
  const set = (key: string, value: unknown) => {
    const next = { ...values, [key]: value };
    if (value === undefined) delete next[key];
    onChange(next);
  };
  return (
    <>
      {Object.entries(schema)
        .filter(([key]) => !skip.has(key))
        .map(([key, field]) =>
          field.type === "object" && field.properties && !isParameter(values[key]) ? (
            <Disclosure key={key} title={field.title ?? key}>
              <SettingsFields
                disabled={disabled}
                onChange={(nested) => set(key, Object.keys(nested).length ? nested : undefined)}
                onInvalid={onInvalid}
                path={`${path}${key}.`}
                schema={field.properties}
                skip={new Set()}
                values={(values[key] ?? {}) as Record<string, unknown>}
              />
            </Disclosure>
          ) : (
            <Field hint={field.description || undefined} key={key} label={field.title ?? key}>
              <SettingInput
                disabled={disabled}
                name={field.title ?? key}
                onChange={(value) => set(key, value)}
                onInvalid={(invalid) => onInvalid(`${path}${key}`, invalid)}
                schema={field}
                value={values[key]}
              />
            </Field>
          )
        )}
    </>
  );
}

function ModelField({
  value,
  disabled,
  onChange,
}: {
  value: string;
  disabled: boolean;
  onChange: (model: string) => void;
}) {
  const catalog = useModelCatalogQuery();
  return (
    <Field label="Base model">
      <SearchableSelect
        ariaLabel="Base model"
        disabled={disabled}
        isLoading={catalog.isLoading}
        onChange={onChange}
        options={
          catalog.data
            ? rankedModels(catalog.data).map(({ model }) => ({
                label: model.display,
                tag: model.params || undefined,
                value: model.id,
              }))
            : []
        }
        placeholder={value || "Choose a model"}
        renderOption={(option) => <ModelOptionLabel model={option.value} name={option.label} />}
        searchPlaceholder="Search models…"
        triggerClassName={control}
        value={value}
      />
      {catalog.error && <Alert variant="destructive">{catalog.error.message}</Alert>}
    </Field>
  );
}

function DataField({
  projectId,
  value,
  pinned,
  disabled,
  onChange,
}: {
  projectId: string;
  value: string;
  /** The saved version, which may no longer be its dataset's active one. */
  pinned?: PinnedDataset;
  disabled: boolean;
  onChange: (cell: string) => void;
}) {
  const datasets = useProjectDatasetsQuery(projectId);
  const options = (datasets.data ?? []).flatMap((dataset) =>
    dataset.activeCell
      ? [
          {
            label: datasetDisplayName(dataset),
            tag: `${dataset.rows.toLocaleString()} rows`,
            value: dataset.activeCell,
          },
        ]
      : []
  );
  if (pinned && !options.some((option) => option.value === pinned.cell))
    options.unshift({
      label: pinned.name,
      tag: `${pinned.rows.toLocaleString()} rows`,
      value: pinned.cell,
    });
  const owner =
    datasets.data?.find((dataset) => dataset.activeCell === value)?.id ??
    (pinned?.cell === value ? pinned.dataset : undefined);
  const current = useDatasetQuery(owner).data?.cells?.find((cell) => cell.id === value);
  return (
    <>
      <Field label="Dataset version">
        <SearchableSelect
          ariaLabel="Dataset version"
          disabled={disabled}
          isLoading={datasets.isLoading}
          onChange={onChange}
          options={options}
          placeholder={value ? "Pinned version" : "Choose a dataset"}
          searchPlaceholder="Search datasets…"
          triggerClassName={control}
          value={value}
        />
      </Field>
      {value && (
        <dl className="space-y-2 text-xs">
          <div className="flex justify-between gap-2">
            <dt className="text-muted-foreground">Version</dt>
            <dd>{current?.title ?? "Unknown"}</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">Source fingerprint</dt>
            <dd className="mt-1 break-all">{current?.fingerprint || "Unknown"}</dd>
          </div>
        </dl>
      )}
    </>
  );
}

/** A stage's settings: its input bindings, model, settings, notes and raw JSON. Edits change
 *  the page's draft; Save writes a revision. */
export function StageSettings({
  node,
  flow,
  catalog,
  datasets,
  projectId,
  locked,
  saved,
  saving,
  error,
  onFlowChange,
  onInvalidChange,
  onSave,
  onDelete,
  onClose,
}: {
  node: FlowNode;
  flow: FlowDocument;
  catalog: Map<string, StageKind>;
  /** The dataset versions the saved flow pins. */
  datasets: PinnedDataset[];
  projectId: string;
  locked: boolean;
  saved: boolean;
  saving: boolean;
  error?: string;
  onFlowChange: (flow: FlowDocument) => void;
  /** Whether a field holds text that is not yet a valid setting. */
  onInvalidChange: (invalid: boolean) => void;
  onSave: () => void;
  onDelete: () => void;
  onClose: () => void;
}) {
  const kind = catalog.get(node.kind);
  const schema = (kind?.settings?.properties ?? {}) as Record<string, Schema>;
  // Fields whose text does not parse; Save waits until each is fixed or discarded.
  const broken = useRef(new Set<string>());
  const [invalid, setInvalid] = useState(false);
  const markInvalid = (field: string, bad: boolean) => {
    if (broken.current.has(field) === bad) return;
    if (bad) broken.current.add(field);
    else broken.current.delete(field);
    setInvalid(broken.current.size > 0);
    onInvalidChange(broken.current.size > 0);
  };
  const json = useJsonText(node.settings, node.settings, (bad) => markInvalid("json", bad));
  const update = (next: Partial<FlowNode>) =>
    onFlowChange({
      ...flow,
      nodes: flow.nodes.map((item) => (item.id === node.id ? { ...item, ...next } : item)),
    });
  // A change from a field replaces settings text that did not parse.
  const setSettings = (settings: Record<string, unknown>) => {
    update({ settings });
    json.discard();
  };
  const boundModel = (node.inputs.model ?? []).length > 0;
  const showModel = node.kind === "model" || (node.kind === "train" && !boundModel);
  const skip = new Set(
    [
      node.kind === "data" && "cell",
      showModel && "base_model",
      node.kind === "model" && "finetune",
    ].filter(Boolean) as string[]
  );
  return (
    <section
      aria-label={`${node.title} settings`}
      className="flex min-h-0 min-w-0 flex-col gap-3 bg-card p-3"
    >
      <div className="flex shrink-0 flex-col gap-2">
        <div className="flex h-6 min-w-0 items-center gap-2">
          <StageIcon kind={kind} node={node} />
          <input
            aria-label="Step name"
            className="-mx-1 h-6 min-w-0 flex-1 truncate rounded-sm border-0 bg-transparent px-1 text-sm leading-none font-medium tracking-tight outline-none hover:bg-wash focus:bg-background focus-visible:ring-2 focus-visible:ring-ring/50"
            maxLength={120}
            onChange={(event) => update({ title: event.target.value })}
            onKeyDown={(event) => {
              if (event.key === "Enter") event.currentTarget.blur();
            }}
            readOnly={locked}
            value={node.title}
          />
          <span className="rounded-sm bg-cat-1/10 px-1.5 py-0.5 text-xs leading-none text-cat-1">
            {kind?.label ?? node.kind}
          </span>
          <Button aria-label="Close editor" onClick={onClose} size="icon-xs" variant="ghost">
            <Icon.close />
          </Button>
        </div>
        {kind?.description && (
          <p className="pl-0.5 text-xs leading-4 text-muted-foreground">{kind.description}</p>
        )}
      </div>
      <div className="-m-1 flex min-h-0 flex-col gap-3 overflow-y-auto scroll-fade-y p-1">
        {error && <Alert variant="destructive">{error}</Alert>}
        {kind?.inputs.map((port) => {
          const values = node.inputs[port.name] ?? [];
          const options = inputOptions(flow, catalog, node.id, port.name);
          const slots = port.many ? [...values, ""] : [values[0] ?? ""];
          return (
            <Field
              action={
                <span className="inline-flex h-5 items-center gap-1 rounded-sm px-1.5 text-xs text-muted-foreground">
                  <Icon.link className="size-3" />
                  Step output
                </span>
              }
              key={port.name}
              label={portLabel(port.name)}
              optional={!port.required}
            >
              <div className="space-y-1">
                {slots.map((value, index) => (
                  <div className="flex min-w-0 items-center gap-1" key={value || `empty-${index}`}>
                    <SearchableSelect
                      ariaLabel={`${node.title} ${port.name} input${port.many ? ` ${index + 1}` : ""}`}
                      disabled={locked}
                      emptyMessage="No compatible outputs."
                      onChange={(next) => onFlowChange(bind(flow, node.id, port.name, next, value))}
                      options={options.filter(
                        (option) => option.value === value || !values.includes(option.value)
                      )}
                      placeholder="Choose an output"
                      searchPlaceholder="Search outputs…"
                      triggerClassName={control}
                      value={value}
                    />
                    {value && !locked && (
                      <Button
                        aria-label={`Clear ${port.name} input${port.many ? ` ${index + 1}` : ""}`}
                        onClick={() => onFlowChange(bind(flow, node.id, port.name, "", value))}
                        size="icon-xs"
                        variant="ghost"
                      >
                        <Icon.close />
                      </Button>
                    )}
                  </div>
                ))}
              </div>
            </Field>
          );
        })}
        {showModel && (
          <ModelField
            disabled={locked}
            onChange={(model) => setSettings({ ...node.settings, base_model: model })}
            value={String(node.settings.base_model ?? "")}
          />
        )}
        {node.kind === "data" && (
          <DataField
            disabled={locked}
            onChange={(cell) => setSettings({ ...node.settings, cell })}
            pinned={datasets.find((item) => item.cell === node.settings.cell)}
            projectId={projectId}
            value={String(node.settings.cell ?? "")}
          />
        )}
        <SettingsFields
          disabled={locked}
          onChange={setSettings}
          onInvalid={markInvalid}
          schema={schema}
          skip={skip}
          values={node.settings}
        />
        <Disclosure title="Notes">
          <Textarea
            aria-label={`${node.title} notes`}
            className="min-h-16 resize-none text-sm"
            disabled={locked}
            onChange={(event) => update({ notes: event.target.value })}
            placeholder="Hypothesis or interpretation"
            value={node.notes}
          />
        </Disclosure>
        <Disclosure title="Advanced settings">
          {kind?.tool && (
            <Field label="Execution">
              <span className="text-xs text-muted-foreground">
                {kind.tool.replaceAll("_", " ")}
              </span>
            </Field>
          )}
          <Field label="Settings JSON">
            <Textarea
              aria-invalid={json.invalid}
              aria-label={`${node.title} settings`}
              className="min-h-32 font-mono text-xs"
              disabled={locked}
              onChange={(event) =>
                json.set(
                  event.target.value,
                  (text) => {
                    const value = JSON.parse(text);
                    if (!value || typeof value !== "object" || Array.isArray(value))
                      throw new Error();
                    return value;
                  },
                  (settings) => update({ settings: settings as Record<string, unknown> })
                )
              }
              spellCheck={false}
              value={json.text}
            />
          </Field>
          {json.invalid && <p className="text-xs text-destructive">Enter a JSON object.</p>}
        </Disclosure>
        {kind && kind.outputs.length > 0 && (
          <div className="flex flex-col gap-1 text-xs">
            <span className="text-muted-foreground">Output</span>
            <ul className="m-0 list-none p-0">
              {kind.outputs.map((port) => (
                <li className="flex h-6 items-center gap-2" key={port.name}>
                  <span>{portLabel(port.name)}</span>
                  <span className="text-muted-foreground">{port.type}</span>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
      <div className="flex min-h-6 shrink-0 items-center gap-2">
        <Button
          aria-label="Remove node"
          disabled={locked}
          onClick={onDelete}
          size="icon-xs"
          variant="ghost"
        >
          <Icon.delete />
        </Button>
        <span className="min-w-0 flex-1 text-xs text-muted-foreground">
          {locked ? "Read only" : saved ? "Saved" : "Unsaved changes"}
        </span>
        <Button
          disabled={locked || saved || saving || invalid}
          onClick={onSave}
          size="xs"
          variant="secondary"
        >
          {saving ? "Saving…" : "Save"}
        </Button>
      </div>
    </section>
  );
}
