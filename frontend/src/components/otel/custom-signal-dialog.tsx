import { useState } from "react";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetFooter,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { signalClient } from "@/lib/otel-rpc/connect";
import { errorMessage } from "@/lib/otel-rpc/error";
import { formatTime } from "@/lib/otel-rpc/format";
import type { SignalCatalogItem, TestCustomSignalResponse } from "@/lib/otel-rpc/gen/v1/signals_pb";
import { useConsoleProjectId } from "@/lib/otel-rpc/project";

type Scope = "span" | "trace";
type MatchMode = "all" | "any";
type Severity = "high" | "medium" | "low";
type FieldKind = "numeric" | "text" | "dynamic";

type FieldOption = {
  value: string;
  label: string;
  kind: FieldKind;
  placeholder: string;
};

const ATTR_SENTINEL = "__attr__";

const SPAN_NUMERIC_FIELDS: FieldOption[] = [
  { kind: "numeric", label: "Duration (ms)", placeholder: "4000", value: "duration_ms" },
  { kind: "numeric", label: "Input tokens", placeholder: "8000", value: "input_tokens" },
  { kind: "numeric", label: "Output tokens", placeholder: "2000", value: "output_tokens" },
  { kind: "numeric", label: "Total tokens", placeholder: "10000", value: "total_tokens" },
  { kind: "numeric", label: "Cost (USD)", placeholder: "0.02", value: "cost_usd" },
  { kind: "numeric", label: "Status code (0/1/2)", placeholder: "2", value: "status_code" },
];

const SPAN_TEXT_FIELDS: FieldOption[] = [
  { kind: "text", label: "Span name", placeholder: "llm.chat", value: "span_name" },
  { kind: "text", label: "Span type", placeholder: "llm", value: "span_type" },
  { kind: "text", label: "Model", placeholder: "gpt-5", value: "model" },
  { kind: "text", label: "Service name", placeholder: "support-agent", value: "service_name" },
  { kind: "text", label: "Input", placeholder: "refund", value: "input" },
  { kind: "text", label: "Output", placeholder: "cannot assist", value: "output" },
  { kind: "text", label: "Status message", placeholder: "timeout", value: "status_message" },
  { kind: "text", label: "Error type", placeholder: "RateLimitError", value: "error_type" },
  { kind: "text", label: "Tool name", placeholder: "search_kb", value: "tool_name" },
];

const TRACE_NUMERIC_FIELDS: FieldOption[] = [
  {
    kind: "numeric",
    label: "Trace duration (ms)",
    placeholder: "5000",
    value: "trace_duration_ms",
  },
  { kind: "numeric", label: "Trace cost (USD)", placeholder: "0.05", value: "trace_cost_usd" },
  {
    kind: "numeric",
    label: "Trace total tokens",
    placeholder: "16000",
    value: "trace_total_tokens",
  },
  {
    kind: "numeric",
    label: "Trace input tokens",
    placeholder: "12000",
    value: "trace_input_tokens",
  },
  {
    kind: "numeric",
    label: "Trace output tokens",
    placeholder: "4000",
    value: "trace_output_tokens",
  },
  { kind: "numeric", label: "Span count", placeholder: "10", value: "span_count" },
  { kind: "numeric", label: "LLM call count", placeholder: "6", value: "llm_call_count" },
  { kind: "numeric", label: "Tool call count", placeholder: "5", value: "tool_call_count" },
  { kind: "numeric", label: "Error span count", placeholder: "1", value: "error_span_count" },
  {
    kind: "numeric",
    label: "Max repeats of one tool",
    placeholder: "3",
    value: "max_tool_repeats",
  },
];

const ALL_FIELDS = [...SPAN_NUMERIC_FIELDS, ...SPAN_TEXT_FIELDS, ...TRACE_NUMERIC_FIELDS];

type OpOption = { value: string; label: string };

const NUMERIC_OPS: OpOption[] = [
  { label: ">=", value: "gte" },
  { label: ">", value: "gt" },
  { label: "<=", value: "lte" },
  { label: "<", value: "lt" },
  { label: "=", value: "eq" },
  { label: "!=", value: "neq" },
  { label: "exists", value: "exists" },
  { label: "not exists", value: "not_exists" },
];

const TEXT_OPS: OpOption[] = [
  { label: "contains", value: "contains" },
  { label: "not contains", value: "not_contains" },
  { label: "regex", value: "regex" },
  { label: "=", value: "eq" },
  { label: "!=", value: "neq" },
  { label: "exists", value: "exists" },
  { label: "not exists", value: "not_exists" },
];

const DYNAMIC_OPS: OpOption[] = [
  { label: "=", value: "eq" },
  { label: "!=", value: "neq" },
  { label: "contains", value: "contains" },
  { label: "not contains", value: "not_contains" },
  { label: "regex", value: "regex" },
  { label: ">", value: "gt" },
  { label: ">=", value: "gte" },
  { label: "<", value: "lt" },
  { label: "<=", value: "lte" },
  { label: "exists", value: "exists" },
  { label: "not exists", value: "not_exists" },
];

type ConditionDraft = {
  id: number;
  field: string;
  attrKey: string;
  op: string;
  value: string;
};

type Preset = {
  label: string;
  title: string;
  description: string;
  severity: Severity;
  remedy: string;
  scope: Scope;
  matchMode: MatchMode;
  filters: {
    serviceName: string;
    spanType: string;
    spanNameContains: string;
    modelContains: string;
  };
  conditions: Array<{ field: string; attrKey?: string; op: string; value: string }>;
};

const PRESETS: Preset[] = [
  {
    conditions: [{ field: "duration_ms", op: "gte", value: "4000" }],
    description: "Fires when a single LLM call takes longer than 4 seconds.",
    filters: { modelContains: "", serviceName: "", spanNameContains: "", spanType: "llm" },
    label: "Slow LLM span",
    matchMode: "all",
    remedy: "Switch to a lower-latency model or trim prompt size.",
    scope: "span",
    severity: "medium",
    title: "Slow LLM span",
  },
  {
    conditions: [{ field: "output", op: "regex", value: "(?i)(cannot assist|unable to|as an ai)" }],
    description: "Fires when span output matches a refusal or apology pattern.",
    filters: { modelContains: "", serviceName: "", spanNameContains: "", spanType: "llm" },
    label: "Output regex match",
    matchMode: "all",
    remedy: "Review prompt constraints and retrieval context for unnecessary refusals.",
    scope: "span",
    severity: "medium",
    title: "Apology or refusal phrase",
  },
  {
    conditions: [{ field: "trace_cost_usd", op: "gte", value: "0.02" }],
    description: "Fires when total cost across a trace reaches $0.02.",
    filters: { modelContains: "", serviceName: "", spanNameContains: "", spanType: "" },
    label: "High trace cost",
    matchMode: "all",
    remedy: "Audit multi-step prompts and route routine turns to a smaller model.",
    scope: "trace",
    severity: "medium",
    title: "Expensive trace",
  },
  {
    conditions: [
      { attrKey: "gen_ai.provider.name", field: ATTR_SENTINEL, op: "eq", value: "openrouter" },
    ],
    description: "Fires when a span carries a specific custom attribute value.",
    filters: { modelContains: "", serviceName: "", spanNameContains: "", spanType: "" },
    label: "Attribute check",
    matchMode: "all",
    remedy: "Verify instrumentation attaches the expected attribute on every request.",
    scope: "span",
    severity: "low",
    title: "Missing user ID attribute",
  },
];

function slugify(input: string): string {
  return input
    .toLowerCase()
    .trim()
    .replace(/[^a-z0-9_-]+/g, "_")
    .replace(/^[^a-z0-9]+/, "")
    .replace(/_+/g, "_")
    .slice(0, 64);
}

function fieldKind(field: string): FieldKind {
  if (field === ATTR_SENTINEL || field.startsWith("attr:")) return "dynamic";
  return ALL_FIELDS.find((f) => f.value === field)?.kind ?? "text";
}

function opsForField(field: string): OpOption[] {
  const kind = fieldKind(field);
  if (kind === "numeric") return NUMERIC_OPS;
  if (kind === "dynamic") return DYNAMIC_OPS;
  return TEXT_OPS;
}

function placeholderForField(field: string): string {
  if (field === ATTR_SENTINEL) return "value";
  return ALL_FIELDS.find((f) => f.value === field)?.placeholder ?? "value";
}

function conditionFromItem(
  cond: { field: string; op: string; value: string },
  id: number
): ConditionDraft {
  if (cond.field.startsWith("attr:")) {
    return {
      attrKey: cond.field.slice(5),
      field: ATTR_SENTINEL,
      id,
      op: cond.op,
      value: cond.value,
    };
  }
  return { attrKey: "", field: cond.field, id, op: cond.op, value: cond.value };
}

type CustomSignalDialogProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  editingItem: SignalCatalogItem | null;
  services: string[];
};

export function CustomSignalDialog({
  open,
  onOpenChange,
  editingItem,
  services,
}: CustomSignalDialogProps) {
  const key = editingItem
    ? `edit:${editingItem.signalType}`
    : open
      ? "create:open"
      : "create:closed";

  return (
    <Sheet onOpenChange={onOpenChange} open={open}>
      <SheetContent className="w-full gap-0" side="right">
        <CustomSignalForm
          editingItem={editingItem}
          key={key}
          onClose={() => onOpenChange(false)}
          services={services}
        />
      </SheetContent>
    </Sheet>
  );
}

function CustomSignalForm({
  editingItem,
  services,
  onClose,
}: {
  editingItem: SignalCatalogItem | null;
  services: string[];
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const projectId = useConsoleProjectId();
  const isEdit = editingItem !== null;
  const initialSpec = editingItem?.spec;

  const [title, setTitle] = useState(editingItem?.title ?? "");
  const [signalType, setSignalType] = useState(editingItem?.signalType ?? "");
  const [slugTouched, setSlugTouched] = useState(isEdit);
  const [severity, setSeverity] = useState<Severity>(
    (editingItem?.severity as Severity | undefined) ?? "medium"
  );
  const [description, setDescription] = useState(editingItem?.description ?? "");
  const [remedy, setRemedy] = useState(editingItem?.remedy ?? "");
  const [scope, setScope] = useState<Scope>(initialSpec?.scope === "trace" ? "trace" : "span");
  const [matchMode, setMatchMode] = useState<MatchMode>(
    initialSpec?.matchMode === "any" ? "any" : "all"
  );
  const [serviceName, setServiceName] = useState(initialSpec?.filters?.serviceName ?? "");
  const [spanType, setSpanType] = useState(initialSpec?.filters?.spanType ?? "");
  const [spanNameContains, setSpanNameContains] = useState(
    initialSpec?.filters?.spanNameContains ?? ""
  );
  const [modelContains, setModelContains] = useState(initialSpec?.filters?.modelContains ?? "");
  const [filtersOpen, setFiltersOpen] = useState(
    Boolean(
      initialSpec?.filters?.serviceName ||
        initialSpec?.filters?.spanType ||
        initialSpec?.filters?.spanNameContains ||
        initialSpec?.filters?.modelContains
    )
  );
  const [nextId, setNextId] = useState((initialSpec?.conditions.length ?? 1) + 1);
  const [conditions, setConditions] = useState<ConditionDraft[]>(() => {
    if (initialSpec && initialSpec.conditions.length > 0) {
      return initialSpec.conditions.map((c, idx) => conditionFromItem(c, idx + 1));
    }
    return [{ attrKey: "", field: "duration_ms", id: 1, op: "gte", value: "4000" }];
  });

  const [testResult, setTestResult] = useState<TestCustomSignalResponse | null>(null);
  const [formError, setFormError] = useState<string | null>(null);

  function buildSpecPayload() {
    return {
      conditions: conditions.map((c) => ({
        field: c.field === ATTR_SENTINEL ? `attr:${c.attrKey.trim()}` : c.field,
        op: c.op,
        value: c.op === "exists" || c.op === "not_exists" ? "" : c.value,
      })),
      filters: {
        modelContains: modelContains.trim(),
        serviceName: serviceName.trim(),
        spanNameContains: spanNameContains.trim(),
        spanType: spanType.trim(),
      },
      matchMode,
      scope,
    };
  }

  const testMutation = useMutation({
    mutationFn: () =>
      signalClient.testCustomSignal({
        severity,
        spec: buildSpecPayload(),
        title: title.trim() || "Custom signal preview",
        windowDays: 30,
      }),
    onError: (err) => {
      setTestResult(null);
      setFormError(errorMessage(err));
    },
    onMutate: () => {
      setFormError(null);
    },
    onSuccess: (res) => {
      setTestResult(res);
    },
  });

  const saveMutation = useMutation({
    mutationFn: async () => {
      const spec = buildSpecPayload();
      if (isEdit && editingItem) {
        await signalClient.updateCustomSignal({
          description: description.trim(),
          enabled: editingItem.enabled,
          remedy: remedy.trim(),
          severity,
          signalType: editingItem.signalType,
          spec,
          title: title.trim(),
        });
      } else {
        await signalClient.createCustomSignal({
          description: description.trim(),
          enabled: true,
          remedy: remedy.trim(),
          severity,
          signalType: signalType.trim(),
          spec,
          title: title.trim(),
        });
      }
      await signalClient.runSignals({});
    },
    onError: (err) => {
      setFormError(errorMessage(err));
    },
    onMutate: () => {
      setFormError(null);
    },
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["signals"] });
      onClose();
    },
  });

  function handleTitleChange(val: string) {
    setTitle(val);
    if (!isEdit && !slugTouched) {
      setSignalType(slugify(val));
    }
  }

  function handleScopeChange(nextScope: Scope) {
    if (nextScope === scope) return;
    setScope(nextScope);
    setTestResult(null);
    const defaultField = nextScope === "span" ? "duration_ms" : "trace_duration_ms";
    setConditions([{ attrKey: "", field: defaultField, id: nextId, op: "gte", value: "5000" }]);
    setNextId((n) => n + 1);
  }

  function applyPreset(preset: Preset) {
    setTitle(preset.title);
    if (!isEdit) {
      setSignalType(slugify(preset.title));
      setSlugTouched(false);
    }
    setDescription(preset.description);
    setSeverity(preset.severity);
    setRemedy(preset.remedy);
    setScope(preset.scope);
    setMatchMode(preset.matchMode);
    setServiceName(preset.filters.serviceName);
    setSpanType(preset.filters.spanType);
    setSpanNameContains(preset.filters.spanNameContains);
    setModelContains(preset.filters.modelContains);
    setFiltersOpen(
      Boolean(
        preset.filters.serviceName ||
          preset.filters.spanType ||
          preset.filters.spanNameContains ||
          preset.filters.modelContains
      )
    );
    const base = nextId;
    setConditions(
      preset.conditions.map((c, idx) => ({
        attrKey: c.attrKey ?? "",
        field: c.field,
        id: base + idx,
        op: c.op,
        value: c.value,
      }))
    );
    setNextId(base + preset.conditions.length);
    setTestResult(null);
    setFormError(null);
  }

  function updateCondition(id: number, patch: Partial<ConditionDraft>) {
    setConditions((prev) =>
      prev.map((c) => {
        if (c.id !== id) return c;
        const merged = { ...c, ...patch };
        if (patch.field !== undefined && patch.field !== c.field) {
          const validOps = opsForField(patch.field);
          if (!validOps.some((o) => o.value === merged.op)) {
            merged.op = validOps[0]?.value ?? "eq";
          }
        }
        return merged;
      })
    );
    setTestResult(null);
  }

  function addCondition() {
    const defaultField = scope === "span" ? "duration_ms" : "trace_duration_ms";
    setConditions((prev) => [
      ...prev,
      { attrKey: "", field: defaultField, id: nextId, op: "gte", value: "" },
    ]);
    setNextId((n) => n + 1);
    setTestResult(null);
  }

  function removeCondition(id: number) {
    if (conditions.length <= 1) return;
    setConditions((prev) => prev.filter((c) => c.id !== id));
    setTestResult(null);
  }

  const activeFilterCount = [serviceName, spanType, spanNameContains, modelContains].filter((v) =>
    v.trim()
  ).length;

  return (
    <>
      <SheetHeader className="pr-14">
        <SheetTitle>{isEdit ? `Edit "${editingItem.title}"` : "New custom signal"}</SheetTitle>
        <SheetDescription>
          Define deterministic conditions evaluated across spans or traces. Test against recent data
          before saving.
        </SheetDescription>
      </SheetHeader>

      <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-5 py-4">
        {/* Starter presets (create mode) */}
        {!isEdit ? (
          <div className="grid gap-1.5">
            <span className="pixel-label text-xs text-muted-foreground">Starter presets</span>
            <div className="flex flex-wrap gap-1.5">
              {PRESETS.map((preset) => (
                <Button
                  key={preset.label}
                  onClick={() => applyPreset(preset)}
                  size="xs"
                  type="button"
                  variant="secondary"
                >
                  {preset.label}
                </Button>
              ))}
            </div>
          </div>
        ) : null}

        {/* Metadata */}
        <div className="grid gap-3">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div className="grid gap-1.5">
              <Label
                className="pixel-label text-xs font-normal text-muted-foreground"
                htmlFor="cs-title"
              >
                Title
              </Label>
              <Input
                id="cs-title"
                onChange={(e) => handleTitleChange(e.target.value)}
                placeholder="e.g. Slow GPT-5 span"
                value={title}
              />
            </div>

            <div className="grid gap-1.5">
              <Label
                className="pixel-label text-xs font-normal text-muted-foreground"
                htmlFor="cs-slug"
              >
                Signal ID
              </Label>
              <Input
                className="font-mono text-xs"
                disabled={isEdit}
                id="cs-slug"
                onChange={(e) => {
                  setSlugTouched(true);
                  setSignalType(e.target.value);
                }}
                placeholder="slow_gpt5_span"
                value={signalType}
              />
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[10rem_minmax(0,1fr)]">
            <div className="grid gap-1.5">
              <Label className="pixel-label text-xs font-normal text-muted-foreground">
                Severity
              </Label>
              <Select onValueChange={(v) => setSeverity(v as Severity)} value={severity}>
                <SelectTrigger className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="high">High</SelectItem>
                  <SelectItem value="medium">Medium</SelectItem>
                  <SelectItem value="low">Low</SelectItem>
                </SelectContent>
              </Select>
            </div>

            <div className="grid gap-1.5">
              <Label
                className="pixel-label text-xs font-normal text-muted-foreground"
                htmlFor="cs-desc"
              >
                Description
              </Label>
              <Input
                id="cs-desc"
                onChange={(e) => setDescription(e.target.value)}
                placeholder="Short description of what this signal catches"
                value={description}
              />
            </div>
          </div>

          <div className="grid gap-1.5">
            <Label
              className="pixel-label text-xs font-normal text-muted-foreground"
              htmlFor="cs-remedy"
            >
              Remedy
            </Label>
            <Input
              id="cs-remedy"
              onChange={(e) => setRemedy(e.target.value)}
              placeholder="Actionable suggestion when this signal fires"
              value={remedy}
            />
          </div>
        </div>

        {/* Scope toggle */}
        <div className="grid gap-1.5">
          <Label className="pixel-label text-xs font-normal text-muted-foreground">
            Evaluation scope
          </Label>
          <div className="grid grid-cols-2 gap-2">
            <button
              className={`rounded-md border px-3 py-2 text-left transition-colors duration-150 ${
                scope === "span"
                  ? "border-foreground bg-wash-raised"
                  : "border-border bg-card hover:bg-wash-subtle"
              }`}
              onClick={() => handleScopeChange("span")}
              type="button"
            >
              <div className="text-xs font-medium text-foreground">Per span</div>
              <div className="mt-0.5 text-xs text-muted-foreground">
                Fires when any span matches conditions
              </div>
            </button>
            <button
              className={`rounded-md border px-3 py-2 text-left transition-colors duration-150 ${
                scope === "trace"
                  ? "border-foreground bg-wash-raised"
                  : "border-border bg-card hover:bg-wash-subtle"
              }`}
              onClick={() => handleScopeChange("trace")}
              type="button"
            >
              <div className="text-xs font-medium text-foreground">Per trace</div>
              <div className="mt-0.5 text-xs text-muted-foreground">
                Evaluates aggregate trace metrics
              </div>
            </button>
          </div>
        </div>

        {/* Optional filters */}
        <div className="rounded-md border border-border bg-card">
          <button
            className="flex w-full items-center justify-between px-3 py-2 text-xs font-medium text-foreground transition-colors duration-150 hover:bg-wash-subtle"
            onClick={() => setFiltersOpen((o) => !o)}
            type="button"
          >
            <span className="flex items-center gap-1.5">
              {filtersOpen ? (
                <Icon.chevronDown className="size-3.5 text-muted-foreground" />
              ) : (
                <Icon.chevronRight className="size-3.5 text-muted-foreground" />
              )}
              Pre-filters (optional)
            </span>
            {activeFilterCount > 0 ? (
              <Badge variant="info">{activeFilterCount} active</Badge>
            ) : (
              <span className="text-xs font-normal text-muted-foreground">All spans</span>
            )}
          </button>

          {filtersOpen ? (
            <div className="grid grid-cols-1 gap-2.5 border-t border-border/70 p-3 sm:grid-cols-2">
              <div className="grid gap-1">
                <Label className="pixel-label text-xs font-normal text-muted-foreground">
                  Service
                </Label>
                <Select
                  onValueChange={(v) => {
                    setServiceName(v === "__any__" ? "" : v);
                    setTestResult(null);
                  }}
                  value={serviceName || "__any__"}
                >
                  <SelectTrigger className="w-full">
                    <SelectValue placeholder="Any service" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="__any__">Any service</SelectItem>
                    {services.map((svc) => (
                      <SelectItem key={svc} value={svc}>
                        {svc}
                      </SelectItem>
                    ))}
                    {serviceName && !services.includes(serviceName) ? (
                      <SelectItem value={serviceName}>{serviceName}</SelectItem>
                    ) : null}
                  </SelectContent>
                </Select>
              </div>

              <div className="grid gap-1">
                <Label className="pixel-label text-xs font-normal text-muted-foreground">
                  Span type
                </Label>
                <Select
                  onValueChange={(v) => {
                    setSpanType(v === "__any__" ? "" : v);
                    setTestResult(null);
                  }}
                  value={spanType || "__any__"}
                >
                  <SelectTrigger className="w-full">
                    <SelectValue placeholder="Any type" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="__any__">Any type</SelectItem>
                    <SelectItem value="llm">llm</SelectItem>
                    <SelectItem value="tool">tool</SelectItem>
                    <SelectItem value="agent">agent</SelectItem>
                    <SelectItem value="retrieval">retrieval</SelectItem>
                    <SelectItem value="workflow">workflow</SelectItem>
                  </SelectContent>
                </Select>
              </div>

              <div className="grid gap-1">
                <Label className="pixel-label text-xs font-normal text-muted-foreground">
                  Span name contains
                </Label>
                <Input
                  onChange={(e) => {
                    setSpanNameContains(e.target.value);
                    setTestResult(null);
                  }}
                  placeholder="e.g. chat"
                  value={spanNameContains}
                />
              </div>

              <div className="grid gap-1">
                <Label className="pixel-label text-xs font-normal text-muted-foreground">
                  Model contains
                </Label>
                <Input
                  onChange={(e) => {
                    setModelContains(e.target.value);
                    setTestResult(null);
                  }}
                  placeholder="e.g. gpt-5"
                  value={modelContains}
                />
              </div>
            </div>
          ) : null}
        </div>

        {/* Conditions builder */}
        <div className="grid gap-2.5">
          <div className="flex items-center justify-between gap-2">
            <Label className="pixel-label text-xs font-normal text-muted-foreground">
              Conditions
            </Label>
            <div className="inline-flex rounded-md border border-border bg-muted p-0.5 text-xs">
              <button
                className={`pixel-label rounded-sm px-2 py-0.5 transition-colors duration-150 ${
                  matchMode === "all"
                    ? "bg-primary text-primary-foreground"
                    : "text-muted-foreground hover:text-foreground"
                }`}
                onClick={() => {
                  setMatchMode("all");
                  setTestResult(null);
                }}
                type="button"
              >
                Match all
              </button>
              <button
                className={`pixel-label rounded-sm px-2 py-0.5 transition-colors duration-150 ${
                  matchMode === "any"
                    ? "bg-primary text-primary-foreground"
                    : "text-muted-foreground hover:text-foreground"
                }`}
                onClick={() => {
                  setMatchMode("any");
                  setTestResult(null);
                }}
                type="button"
              >
                Match any
              </button>
            </div>
          </div>

          <div className="grid gap-2">
            {conditions.map((cond) => {
              const ops = opsForField(cond.field);
              const hideValue = cond.op === "exists" || cond.op === "not_exists";
              return (
                <div
                  className="grid gap-1.5 rounded-md border border-border bg-card p-2.5"
                  key={cond.id}
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Select
                      onValueChange={(v) => updateCondition(cond.id, { field: v })}
                      value={cond.field}
                    >
                      <SelectTrigger className="min-w-40 flex-1">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {scope === "span" ? (
                          <>
                            <SelectGroup>
                              <SelectLabel>Span numeric</SelectLabel>
                              {SPAN_NUMERIC_FIELDS.map((f) => (
                                <SelectItem key={f.value} value={f.value}>
                                  {f.label}
                                </SelectItem>
                              ))}
                            </SelectGroup>
                            <SelectGroup>
                              <SelectLabel>Span text</SelectLabel>
                              {SPAN_TEXT_FIELDS.map((f) => (
                                <SelectItem key={f.value} value={f.value}>
                                  {f.label}
                                </SelectItem>
                              ))}
                            </SelectGroup>
                            <SelectGroup>
                              <SelectLabel>Custom attribute</SelectLabel>
                              <SelectItem value={ATTR_SENTINEL}>
                                Span attribute (attr:...)
                              </SelectItem>
                            </SelectGroup>
                          </>
                        ) : (
                          <SelectGroup>
                            <SelectLabel>Trace aggregates</SelectLabel>
                            {TRACE_NUMERIC_FIELDS.map((f) => (
                              <SelectItem key={f.value} value={f.value}>
                                {f.label}
                              </SelectItem>
                            ))}
                          </SelectGroup>
                        )}
                      </SelectContent>
                    </Select>

                    <Select
                      onValueChange={(v) => updateCondition(cond.id, { op: v })}
                      value={cond.op}
                    >
                      <SelectTrigger className="w-28">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {ops.map((op) => (
                          <SelectItem key={op.value} value={op.value}>
                            {op.label}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>

                    {!hideValue ? (
                      <Input
                        className="min-w-28 flex-1 font-mono text-xs"
                        onChange={(e) => updateCondition(cond.id, { value: e.target.value })}
                        placeholder={placeholderForField(cond.field)}
                        value={cond.value}
                      />
                    ) : null}

                    <Button
                      aria-label="Remove condition"
                      disabled={conditions.length <= 1}
                      onClick={() => removeCondition(cond.id)}
                      size="icon-xs"
                      title="Remove condition"
                      type="button"
                      variant="ghost"
                    >
                      <Icon.delete className="text-muted-foreground" />
                    </Button>
                  </div>

                  {cond.field === ATTR_SENTINEL ? (
                    <div className="flex items-center gap-1.5">
                      <span className="font-mono text-xs text-muted-foreground">attr:</span>
                      <Input
                        className="font-mono text-xs"
                        onChange={(e) => updateCondition(cond.id, { attrKey: e.target.value })}
                        placeholder="e.g. gen_ai.provider.name or http.status_code"
                        size="sm"
                        value={cond.attrKey}
                      />
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>

          <div>
            <Button onClick={addCondition} size="xs" type="button" variant="secondary">
              <Icon.add />
              Add condition
            </Button>
          </div>
        </div>

        {/* Validation / RPC error */}
        {formError ? (
          <div className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
            {formError}
          </div>
        ) : null}

        {/* Dry-run preview */}
        {testResult ? (
          <div className="grid gap-2 rounded-md border border-border bg-wash-subtle p-3">
            <div className="flex items-center justify-between gap-2 text-xs">
              <span className="font-medium text-foreground">
                Matched{" "}
                <span className="font-mono font-semibold">
                  {testResult.matchedGroups.toLocaleString()}
                </span>{" "}
                of <span className="font-mono">{testResult.scannedGroups.toLocaleString()}</span>{" "}
                traces (last 30d)
              </span>
              {testResult.matchedGroups > 5 ? (
                <span className="text-xs text-muted-foreground">Showing top 5</span>
              ) : null}
            </div>
            {testResult.samples.length > 0 ? (
              <ul className="grid gap-1.5">
                {testResult.samples.slice(0, 5).map((sample) => (
                  <li
                    className="grid gap-1 rounded-sm border border-border bg-card p-2.5 text-xs"
                    key={`${sample.traceId}-${sample.occurredAtNs}`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate font-medium text-foreground">{sample.summary}</span>
                      <Link
                        className="inline-flex shrink-0 items-center gap-1 text-xs text-muted-foreground transition-colors duration-150 hover:text-foreground"
                        params={{ traceId: sample.traceId }}
                        search={{ projectId }}
                        to="/observability/$traceId"
                      >
                        View trace
                        <Icon.circle className="size-3" />
                      </Link>
                    </div>
                    <p className="line-clamp-2 text-xs text-muted-foreground">{sample.why}</p>
                    <div className="flex items-center gap-2 font-mono text-xs text-muted-foreground">
                      <span>{sample.serviceName || "unknown"}</span>
                      <span>·</span>
                      <span>
                        {sample.evidenceCount} span{sample.evidenceCount === 1 ? "" : "s"}
                      </span>
                      <span>·</span>
                      <span>{formatTime(sample.occurredAtNs)}</span>
                    </div>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-xs text-muted-foreground">
                No matching traces found in the last 30 days.
              </p>
            )}
          </div>
        ) : null}
      </div>

      <SheetFooter className="justify-between">
        <Button
          disabled={testMutation.isPending || saveMutation.isPending}
          onClick={() => testMutation.mutate()}
          size="sm"
          type="button"
          variant="secondary"
        >
          <Icon.circle />
          {testMutation.isPending ? "Testing…" : "Test signal"}
        </Button>

        <div className="flex items-center gap-2">
          <Button onClick={onClose} size="sm" type="button" variant="secondary">
            Cancel
          </Button>
          <Button
            disabled={saveMutation.isPending}
            onClick={() => saveMutation.mutate()}
            size="sm"
            type="button"
          >
            {saveMutation.isPending ? "Saving…" : isEdit ? "Save changes" : "Create signal"}
          </Button>
        </div>
      </SheetFooter>
    </>
  );
}
