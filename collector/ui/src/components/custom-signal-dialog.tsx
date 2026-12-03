import { useState } from "react"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { Link, useParams } from "@tanstack/react-router"
import {
  ChevronDownIcon,
  ChevronRightIcon,
  ExternalLinkIcon,
  FlaskConicalIcon,
  PlusIcon,
  Trash2Icon,
} from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetFooter,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import type {
  SignalCatalogItem,
  TestCustomSignalResponse,
} from "@/gen/v1/signals_pb"
import { signalClient } from "@/lib/connect"
import { errorMessage } from "@/lib/error"
import { formatTime } from "@/lib/format"

type Scope = "span" | "trace"
type MatchMode = "all" | "any"
type Severity = "high" | "medium" | "low"
type FieldKind = "numeric" | "text" | "dynamic"

type FieldOption = {
  value: string
  label: string
  kind: FieldKind
  placeholder: string
}

const ATTR_SENTINEL = "__attr__"

const SPAN_NUMERIC_FIELDS: FieldOption[] = [
  { value: "duration_ms", label: "Duration (ms)", kind: "numeric", placeholder: "4000" },
  { value: "input_tokens", label: "Input tokens", kind: "numeric", placeholder: "8000" },
  { value: "output_tokens", label: "Output tokens", kind: "numeric", placeholder: "2000" },
  { value: "total_tokens", label: "Total tokens", kind: "numeric", placeholder: "10000" },
  { value: "cost_usd", label: "Cost (USD)", kind: "numeric", placeholder: "0.02" },
  { value: "status_code", label: "Status code (0/1/2)", kind: "numeric", placeholder: "2" },
]

const SPAN_TEXT_FIELDS: FieldOption[] = [
  { value: "span_name", label: "Span name", kind: "text", placeholder: "llm.chat" },
  { value: "span_type", label: "Span type", kind: "text", placeholder: "llm" },
  { value: "model", label: "Model", kind: "text", placeholder: "gpt-5" },
  { value: "service_name", label: "Service name", kind: "text", placeholder: "support-agent" },
  { value: "input", label: "Input", kind: "text", placeholder: "refund" },
  { value: "output", label: "Output", kind: "text", placeholder: "cannot assist" },
  { value: "status_message", label: "Status message", kind: "text", placeholder: "timeout" },
  { value: "error_type", label: "Error type", kind: "text", placeholder: "RateLimitError" },
  { value: "tool_name", label: "Tool name", kind: "text", placeholder: "search_kb" },
]

const TRACE_NUMERIC_FIELDS: FieldOption[] = [
  { value: "trace_duration_ms", label: "Trace duration (ms)", kind: "numeric", placeholder: "5000" },
  { value: "trace_cost_usd", label: "Trace cost (USD)", kind: "numeric", placeholder: "0.05" },
  { value: "trace_total_tokens", label: "Trace total tokens", kind: "numeric", placeholder: "16000" },
  { value: "trace_input_tokens", label: "Trace input tokens", kind: "numeric", placeholder: "12000" },
  { value: "trace_output_tokens", label: "Trace output tokens", kind: "numeric", placeholder: "4000" },
  { value: "span_count", label: "Span count", kind: "numeric", placeholder: "10" },
  { value: "llm_call_count", label: "LLM call count", kind: "numeric", placeholder: "6" },
  { value: "tool_call_count", label: "Tool call count", kind: "numeric", placeholder: "5" },
  { value: "error_span_count", label: "Error span count", kind: "numeric", placeholder: "1" },
  { value: "max_tool_repeats", label: "Max repeats of one tool", kind: "numeric", placeholder: "3" },
]

const ALL_FIELDS = [...SPAN_NUMERIC_FIELDS, ...SPAN_TEXT_FIELDS, ...TRACE_NUMERIC_FIELDS]

type OpOption = { value: string; label: string }

const NUMERIC_OPS: OpOption[] = [
  { value: "gte", label: ">=" },
  { value: "gt", label: ">" },
  { value: "lte", label: "<=" },
  { value: "lt", label: "<" },
  { value: "eq", label: "=" },
  { value: "neq", label: "!=" },
  { value: "exists", label: "exists" },
  { value: "not_exists", label: "not exists" },
]

const TEXT_OPS: OpOption[] = [
  { value: "contains", label: "contains" },
  { value: "not_contains", label: "not contains" },
  { value: "regex", label: "regex" },
  { value: "eq", label: "=" },
  { value: "neq", label: "!=" },
  { value: "exists", label: "exists" },
  { value: "not_exists", label: "not exists" },
]

const DYNAMIC_OPS: OpOption[] = [
  { value: "eq", label: "=" },
  { value: "neq", label: "!=" },
  { value: "contains", label: "contains" },
  { value: "not_contains", label: "not contains" },
  { value: "regex", label: "regex" },
  { value: "gt", label: ">" },
  { value: "gte", label: ">=" },
  { value: "lt", label: "<" },
  { value: "lte", label: "<=" },
  { value: "exists", label: "exists" },
  { value: "not_exists", label: "not exists" },
]

type ConditionDraft = {
  id: number
  field: string
  attrKey: string
  op: string
  value: string
}

type Preset = {
  label: string
  title: string
  description: string
  severity: Severity
  remedy: string
  scope: Scope
  matchMode: MatchMode
  filters: {
    serviceName: string
    spanType: string
    spanNameContains: string
    modelContains: string
  }
  conditions: Array<{ field: string; attrKey?: string; op: string; value: string }>
}

const PRESETS: Preset[] = [
  {
    label: "Slow LLM span",
    title: "Slow LLM span",
    description: "Fires when a single LLM call takes longer than 4 seconds.",
    severity: "medium",
    remedy: "Switch to a lower-latency model or trim prompt size.",
    scope: "span",
    matchMode: "all",
    filters: { serviceName: "", spanType: "llm", spanNameContains: "", modelContains: "" },
    conditions: [{ field: "duration_ms", op: "gte", value: "4000" }],
  },
  {
    label: "Output regex match",
    title: "Apology or refusal phrase",
    description: "Fires when span output matches a refusal or apology pattern.",
    severity: "medium",
    remedy: "Review prompt constraints and retrieval context for unnecessary refusals.",
    scope: "span",
    matchMode: "all",
    filters: { serviceName: "", spanType: "llm", spanNameContains: "", modelContains: "" },
    conditions: [
      { field: "output", op: "regex", value: "(?i)(cannot assist|unable to|as an ai)" },
    ],
  },
  {
    label: "High trace cost",
    title: "Expensive trace",
    description: "Fires when total cost across a trace reaches $0.02.",
    severity: "medium",
    remedy: "Audit multi-step prompts and route routine turns to a smaller model.",
    scope: "trace",
    matchMode: "all",
    filters: { serviceName: "", spanType: "", spanNameContains: "", modelContains: "" },
    conditions: [{ field: "trace_cost_usd", op: "gte", value: "0.02" }],
  },
  {
    label: "Attribute check",
    title: "Missing user ID attribute",
    description: "Fires when a span carries a specific custom attribute value.",
    severity: "low",
    remedy: "Verify instrumentation attaches the expected attribute on every request.",
    scope: "span",
    matchMode: "all",
    filters: { serviceName: "", spanType: "", spanNameContains: "", modelContains: "" },
    conditions: [
      { field: ATTR_SENTINEL, attrKey: "gen_ai.provider.name", op: "eq", value: "openrouter" },
    ],
  },
]

function slugify(input: string): string {
  return input
    .toLowerCase()
    .trim()
    .replace(/[^a-z0-9_-]+/g, "_")
    .replace(/^[^a-z0-9]+/, "")
    .replace(/_+/g, "_")
    .slice(0, 64)
}

function fieldKind(field: string): FieldKind {
  if (field === ATTR_SENTINEL || field.startsWith("attr:")) return "dynamic"
  return ALL_FIELDS.find((f) => f.value === field)?.kind ?? "text"
}

function opsForField(field: string): OpOption[] {
  const kind = fieldKind(field)
  if (kind === "numeric") return NUMERIC_OPS
  if (kind === "dynamic") return DYNAMIC_OPS
  return TEXT_OPS
}

function placeholderForField(field: string): string {
  if (field === ATTR_SENTINEL) return "value"
  return ALL_FIELDS.find((f) => f.value === field)?.placeholder ?? "value"
}

function conditionFromItem(
  cond: { field: string; op: string; value: string },
  id: number,
): ConditionDraft {
  if (cond.field.startsWith("attr:")) {
    return {
      id,
      field: ATTR_SENTINEL,
      attrKey: cond.field.slice(5),
      op: cond.op,
      value: cond.value,
    }
  }
  return { id, field: cond.field, attrKey: "", op: cond.op, value: cond.value }
}

type CustomSignalDialogProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  editingItem: SignalCatalogItem | null
  services: string[]
}

export function CustomSignalDialog({
  open,
  onOpenChange,
  editingItem,
  services,
}: CustomSignalDialogProps) {
  const key = editingItem ? `edit:${editingItem.signalType}` : open ? "create:open" : "create:closed"

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="w-full gap-0 p-0 sm:max-w-xl">
        <CustomSignalForm
          key={key}
          editingItem={editingItem}
          services={services}
          onClose={() => onOpenChange(false)}
        />
      </SheetContent>
    </Sheet>
  )
}

function CustomSignalForm({
  editingItem,
  services,
  onClose,
}: {
  editingItem: SignalCatalogItem | null
  services: string[]
  onClose: () => void
}) {
  const queryClient = useQueryClient()
  const { projectId } = useParams({ from: "/$projectId" })
  const isEdit = editingItem !== null
  const initialSpec = editingItem?.spec

  const [title, setTitle] = useState(editingItem?.title ?? "")
  const [signalType, setSignalType] = useState(editingItem?.signalType ?? "")
  const [slugTouched, setSlugTouched] = useState(isEdit)
  const [severity, setSeverity] = useState<Severity>(
    (editingItem?.severity as Severity | undefined) ?? "medium",
  )
  const [description, setDescription] = useState(editingItem?.description ?? "")
  const [remedy, setRemedy] = useState(editingItem?.remedy ?? "")
  const [scope, setScope] = useState<Scope>(
    initialSpec?.scope === "trace" ? "trace" : "span",
  )
  const [matchMode, setMatchMode] = useState<MatchMode>(
    initialSpec?.matchMode === "any" ? "any" : "all",
  )
  const [serviceName, setServiceName] = useState(initialSpec?.filters?.serviceName ?? "")
  const [spanType, setSpanType] = useState(initialSpec?.filters?.spanType ?? "")
  const [spanNameContains, setSpanNameContains] = useState(
    initialSpec?.filters?.spanNameContains ?? "",
  )
  const [modelContains, setModelContains] = useState(initialSpec?.filters?.modelContains ?? "")
  const [filtersOpen, setFiltersOpen] = useState(
    Boolean(
      initialSpec?.filters?.serviceName ||
        initialSpec?.filters?.spanType ||
        initialSpec?.filters?.spanNameContains ||
        initialSpec?.filters?.modelContains,
    ),
  )
  const [nextId, setNextId] = useState((initialSpec?.conditions.length ?? 1) + 1)
  const [conditions, setConditions] = useState<ConditionDraft[]>(() => {
    if (initialSpec && initialSpec.conditions.length > 0) {
      return initialSpec.conditions.map((c, idx) => conditionFromItem(c, idx + 1))
    }
    return [{ id: 1, field: "duration_ms", attrKey: "", op: "gte", value: "4000" }]
  })

  const [testResult, setTestResult] = useState<TestCustomSignalResponse | null>(null)
  const [formError, setFormError] = useState<string | null>(null)

  function buildSpecPayload() {
    return {
      scope,
      matchMode,
      filters: {
        serviceName: serviceName.trim(),
        spanType: spanType.trim(),
        spanNameContains: spanNameContains.trim(),
        modelContains: modelContains.trim(),
      },
      conditions: conditions.map((c) => ({
        field: c.field === ATTR_SENTINEL ? `attr:${c.attrKey.trim()}` : c.field,
        op: c.op,
        value: c.op === "exists" || c.op === "not_exists" ? "" : c.value,
      })),
    }
  }

  const testMutation = useMutation({
    mutationFn: () =>
      signalClient.testCustomSignal({
        title: title.trim() || "Custom signal preview",
        severity,
        spec: buildSpecPayload(),
        windowDays: 30,
      }),
    onMutate: () => {
      setFormError(null)
    },
    onSuccess: (res) => {
      setTestResult(res)
    },
    onError: (err) => {
      setTestResult(null)
      setFormError(errorMessage(err))
    },
  })

  const saveMutation = useMutation({
    mutationFn: async () => {
      const spec = buildSpecPayload()
      if (isEdit && editingItem) {
        await signalClient.updateCustomSignal({
          signalType: editingItem.signalType,
          title: title.trim(),
          description: description.trim(),
          severity,
          remedy: remedy.trim(),
          enabled: editingItem.enabled,
          spec,
        })
      } else {
        await signalClient.createCustomSignal({
          signalType: signalType.trim(),
          title: title.trim(),
          description: description.trim(),
          severity,
          remedy: remedy.trim(),
          enabled: true,
          spec,
        })
      }
      await signalClient.runSignals({})
    },
    onMutate: () => {
      setFormError(null)
    },
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["signals"] })
      onClose()
    },
    onError: (err) => {
      setFormError(errorMessage(err))
    },
  })

  function handleTitleChange(val: string) {
    setTitle(val)
    if (!isEdit && !slugTouched) {
      setSignalType(slugify(val))
    }
  }

  function handleScopeChange(nextScope: Scope) {
    if (nextScope === scope) return
    setScope(nextScope)
    setTestResult(null)
    const defaultField = nextScope === "span" ? "duration_ms" : "trace_duration_ms"
    setConditions([{ id: nextId, field: defaultField, attrKey: "", op: "gte", value: "5000" }])
    setNextId((n) => n + 1)
  }

  function applyPreset(preset: Preset) {
    setTitle(preset.title)
    if (!isEdit) {
      setSignalType(slugify(preset.title))
      setSlugTouched(false)
    }
    setDescription(preset.description)
    setSeverity(preset.severity)
    setRemedy(preset.remedy)
    setScope(preset.scope)
    setMatchMode(preset.matchMode)
    setServiceName(preset.filters.serviceName)
    setSpanType(preset.filters.spanType)
    setSpanNameContains(preset.filters.spanNameContains)
    setModelContains(preset.filters.modelContains)
    setFiltersOpen(
      Boolean(
        preset.filters.serviceName ||
          preset.filters.spanType ||
          preset.filters.spanNameContains ||
          preset.filters.modelContains,
      ),
    )
    const base = nextId
    setConditions(
      preset.conditions.map((c, idx) => ({
        id: base + idx,
        field: c.field,
        attrKey: c.attrKey ?? "",
        op: c.op,
        value: c.value,
      })),
    )
    setNextId(base + preset.conditions.length)
    setTestResult(null)
    setFormError(null)
  }

  function updateCondition(id: number, patch: Partial<ConditionDraft>) {
    setConditions((prev) =>
      prev.map((c) => {
        if (c.id !== id) return c
        const merged = { ...c, ...patch }
        if (patch.field !== undefined && patch.field !== c.field) {
          const validOps = opsForField(patch.field)
          if (!validOps.some((o) => o.value === merged.op)) {
            merged.op = validOps[0]?.value ?? "eq"
          }
        }
        return merged
      }),
    )
    setTestResult(null)
  }

  function addCondition() {
    const defaultField = scope === "span" ? "duration_ms" : "trace_duration_ms"
    setConditions((prev) => [
      ...prev,
      { id: nextId, field: defaultField, attrKey: "", op: "gte", value: "" },
    ])
    setNextId((n) => n + 1)
    setTestResult(null)
  }

  function removeCondition(id: number) {
    if (conditions.length <= 1) return
    setConditions((prev) => prev.filter((c) => c.id !== id))
    setTestResult(null)
  }

  const activeFilterCount = [serviceName, spanType, spanNameContains, modelContains].filter((v) =>
    v.trim(),
  ).length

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
            <span className="pixel-label text-xs text-muted-foreground">
              Starter presets
            </span>
            <div className="flex flex-wrap gap-1.5">
              {PRESETS.map((preset) => (
                <Button
                  key={preset.label}
                  type="button"
                  variant="secondary"
                  size="xs"
                  onClick={() => applyPreset(preset)}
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
              <Label htmlFor="cs-title" className="pixel-label text-xs font-normal text-muted-foreground">
                Title
              </Label>
              <Input
                id="cs-title"
                placeholder="e.g. Slow GPT-5 span"
                value={title}
                onChange={(e) => handleTitleChange(e.target.value)}
              />
            </div>

            <div className="grid gap-1.5">
              <Label htmlFor="cs-slug" className="pixel-label text-xs font-normal text-muted-foreground">
                Signal ID
              </Label>
              <Input
                id="cs-slug"
                className="font-mono text-xs"
                placeholder="slow_gpt5_span"
                value={signalType}
                disabled={isEdit}
                onChange={(e) => {
                  setSlugTouched(true)
                  setSignalType(e.target.value)
                }}
              />
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[10rem_minmax(0,1fr)]">
            <div className="grid gap-1.5">
              <Label className="pixel-label text-xs font-normal text-muted-foreground">Severity</Label>
              <Select value={severity} onValueChange={(v) => setSeverity(v as Severity)}>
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
              <Label htmlFor="cs-desc" className="pixel-label text-xs font-normal text-muted-foreground">
                Description
              </Label>
              <Input
                id="cs-desc"
                placeholder="Short description of what this signal catches"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
              />
            </div>
          </div>

          <div className="grid gap-1.5">
            <Label htmlFor="cs-remedy" className="pixel-label text-xs font-normal text-muted-foreground">
              Remedy
            </Label>
            <Input
              id="cs-remedy"
              placeholder="Actionable suggestion when this signal fires"
              value={remedy}
              onChange={(e) => setRemedy(e.target.value)}
            />
          </div>
        </div>

        {/* Scope toggle */}
        <div className="grid gap-1.5">
          <Label className="pixel-label text-xs font-normal text-muted-foreground">Evaluation scope</Label>
          <div className="grid grid-cols-2 gap-2">
            <button
              type="button"
              onClick={() => handleScopeChange("span")}
              className={`rounded-md border px-3 py-2 text-left transition-colors duration-150 ${
                scope === "span"
                  ? "border-foreground bg-wash-raised"
                  : "border-border bg-card hover:bg-wash-subtle"
              }`}
            >
              <div className="text-xs font-medium text-foreground">Per span</div>
              <div className="mt-0.5 text-xs text-muted-foreground">
                Fires when any span matches conditions
              </div>
            </button>
            <button
              type="button"
              onClick={() => handleScopeChange("trace")}
              className={`rounded-md border px-3 py-2 text-left transition-colors duration-150 ${
                scope === "trace"
                  ? "border-foreground bg-wash-raised"
                  : "border-border bg-card hover:bg-wash-subtle"
              }`}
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
            type="button"
            onClick={() => setFiltersOpen((o) => !o)}
            className="flex w-full items-center justify-between px-3 py-2 text-xs font-medium text-foreground transition-colors duration-150 hover:bg-wash-subtle"
          >
            <span className="flex items-center gap-1.5">
              {filtersOpen ? (
                <ChevronDownIcon className="size-3.5 text-muted-foreground" />
              ) : (
                <ChevronRightIcon className="size-3.5 text-muted-foreground" />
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
                <Label className="pixel-label text-xs font-normal text-muted-foreground">Service</Label>
                <Select
                  value={serviceName || "__any__"}
                  onValueChange={(v) => {
                    setServiceName(v === "__any__" ? "" : v)
                    setTestResult(null)
                  }}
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
                <Label className="pixel-label text-xs font-normal text-muted-foreground">Span type</Label>
                <Select
                  value={spanType || "__any__"}
                  onValueChange={(v) => {
                    setSpanType(v === "__any__" ? "" : v)
                    setTestResult(null)
                  }}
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
                <Label className="pixel-label text-xs font-normal text-muted-foreground">Span name contains</Label>
                <Input
                  placeholder="e.g. chat"
                  value={spanNameContains}
                  onChange={(e) => {
                    setSpanNameContains(e.target.value)
                    setTestResult(null)
                  }}
                />
              </div>

              <div className="grid gap-1">
                <Label className="pixel-label text-xs font-normal text-muted-foreground">Model contains</Label>
                <Input
                  placeholder="e.g. gpt-5"
                  value={modelContains}
                  onChange={(e) => {
                    setModelContains(e.target.value)
                    setTestResult(null)
                  }}
                />
              </div>
            </div>
          ) : null}
        </div>

        {/* Conditions builder */}
        <div className="grid gap-2.5">
          <div className="flex items-center justify-between gap-2">
            <Label className="pixel-label text-xs font-normal text-muted-foreground">Conditions</Label>
            <div className="inline-flex rounded-md border border-border bg-muted p-0.5 text-xs">
              <button
                type="button"
                onClick={() => {
                  setMatchMode("all")
                  setTestResult(null)
                }}
                className={`pixel-label rounded-sm px-2 py-0.5 transition-colors duration-150 ${
                  matchMode === "all"
                    ? "bg-primary text-primary-foreground"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                Match all
              </button>
              <button
                type="button"
                onClick={() => {
                  setMatchMode("any")
                  setTestResult(null)
                }}
                className={`pixel-label rounded-sm px-2 py-0.5 transition-colors duration-150 ${
                  matchMode === "any"
                    ? "bg-primary text-primary-foreground"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                Match any
              </button>
            </div>
          </div>

          <div className="grid gap-2">
            {conditions.map((cond) => {
              const ops = opsForField(cond.field)
              const hideValue = cond.op === "exists" || cond.op === "not_exists"
              return (
                <div key={cond.id} className="grid gap-1.5 rounded-md border border-border bg-card p-2.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Select
                      value={cond.field}
                      onValueChange={(v) => updateCondition(cond.id, { field: v })}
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
                      value={cond.op}
                      onValueChange={(v) => updateCondition(cond.id, { op: v })}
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
                        placeholder={placeholderForField(cond.field)}
                        value={cond.value}
                        onChange={(e) => updateCondition(cond.id, { value: e.target.value })}
                      />
                    ) : null}

                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-xs"
                      disabled={conditions.length <= 1}
                      onClick={() => removeCondition(cond.id)}
                      aria-label="Remove condition"
                      title="Remove condition"
                    >
                      <Trash2Icon className="text-muted-foreground" />
                    </Button>
                  </div>

                  {cond.field === ATTR_SENTINEL ? (
                    <div className="flex items-center gap-1.5">
                      <span className="font-mono text-xs text-muted-foreground">attr:</span>
                      <Input
                        size="sm"
                        className="font-mono text-xs"
                        placeholder="e.g. gen_ai.provider.name or http.status_code"
                        value={cond.attrKey}
                        onChange={(e) => updateCondition(cond.id, { attrKey: e.target.value })}
                      />
                    </div>
                  ) : null}
                </div>
              )
            })}
          </div>

          <div>
            <Button type="button" variant="secondary" size="xs" onClick={addCondition}>
              <PlusIcon />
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
                of{" "}
                <span className="font-mono">{testResult.scannedGroups.toLocaleString()}</span>{" "}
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
                    key={`${sample.traceId}-${sample.occurredAtNs}`}
                    className="grid gap-1 rounded-sm border border-border bg-card p-2.5 text-xs"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate font-medium text-foreground">{sample.summary}</span>
                      <Link
                        to="/$projectId/traces/$traceId"
                        params={{ projectId, traceId: sample.traceId }}
                        className="inline-flex shrink-0 items-center gap-1 text-xs text-muted-foreground transition-colors duration-150 hover:text-foreground"
                      >
                        View trace
                        <ExternalLinkIcon className="size-3" />
                      </Link>
                    </div>
                    <p className="prose-body line-clamp-2 text-xs text-muted-foreground">{sample.why}</p>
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
              <p className="prose-body text-xs text-muted-foreground">
                No matching traces found in the last 30 days.
              </p>
            )}
          </div>
        ) : null}
      </div>

      <SheetFooter className="justify-between">
        <Button
          type="button"
          variant="secondary"
          size="sm"
          disabled={testMutation.isPending || saveMutation.isPending}
          onClick={() => testMutation.mutate()}
        >
          <FlaskConicalIcon />
          {testMutation.isPending ? "Testing…" : "Test signal"}
        </Button>

        <div className="flex items-center gap-2">
          <Button type="button" variant="secondary" size="sm" onClick={onClose}>
            Cancel
          </Button>
          <Button
            type="button"
            size="sm"
            disabled={saveMutation.isPending}
            onClick={() => saveMutation.mutate()}
          >
            {saveMutation.isPending
              ? "Saving…"
              : isEdit
                ? "Save changes"
                : "Create signal"}
          </Button>
        </div>
      </SheetFooter>
    </>
  )
}
