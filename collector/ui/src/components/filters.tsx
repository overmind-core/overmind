import { useEffect, useState, type ReactNode } from "react"
import { useNavigate, useSearch } from "@tanstack/react-router"
import { useQuery } from "@tanstack/react-query"
import { SlidersHorizontalIcon, XIcon } from "lucide-react"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { modelsQuery, servicesQuery } from "@/lib/queries"
import type { CostFloor, DurationFloor, Order, Range, StatusFilter, TokenFloor, TracesSearch } from "@/lib/search"

const ranges: { value: Range; label: string }[] = [
  { value: "15m", label: "15 minutes" },
  { value: "1h", label: "1 hour" },
  { value: "24h", label: "24 hours" },
  { value: "7d", label: "7 days" },
  { value: "all", label: "All time" },
]

const statuses: { value: StatusFilter; label: string }[] = [
  { value: "any", label: "Any status" },
  { value: "error", label: "Error" },
  { value: "ok", label: "OK" },
  { value: "unset", label: "Unset" },
]

const durations: { value: DurationFloor; label: string }[] = [
  { value: "250ms", label: "≥ 250 ms" },
  { value: "1s", label: "≥ 1 s" },
  { value: "5s", label: "≥ 5 s" },
  { value: "15s", label: "≥ 15 s" },
  { value: "30s", label: "≥ 30 s" },
]

const costs: { value: CostFloor; label: string }[] = [
  { value: "0.0001", label: "≥ $0.0001" },
  { value: "0.001", label: "≥ $0.001" },
  { value: "0.01", label: "≥ $0.01" },
  { value: "0.1", label: "≥ $0.10" },
  { value: "1", label: "≥ $1" },
]

const tokenFloors: { value: TokenFloor; label: string }[] = [
  { value: "1k", label: "≥ 1k tokens" },
  { value: "4k", label: "≥ 4k tokens" },
  { value: "16k", label: "≥ 16k tokens" },
  { value: "64k", label: "≥ 64k tokens" },
]

const orders: { value: Order; label: string }[] = [
  { value: "start", label: "Start time" },
  { value: "duration", label: "Duration" },
  { value: "name", label: "Name" },
  { value: "status", label: "Status" },
  { value: "service", label: "Service" },
  { value: "tokens", label: "Tokens" },
  { value: "cost", label: "Cost" },
  { value: "model", label: "Model" },
]

export function Filters() {
  const search = useSearch({ from: "/$projectId/traces" })
  const navigate = useNavigate({ from: "/$projectId/traces" })
  const services = useQuery(servicesQuery())
  const models = useQuery(modelsQuery())
  const [query, setQuery] = useState(search.q ?? "")

  useEffect(() => {
    setQuery(search.q ?? "")
  }, [search.q])

  useEffect(() => {
    const handle = setTimeout(() => {
      const next = query.trim()
      if (next === (search.q ?? "")) return
      update({ q: next || undefined })
    }, 250)
    return () => clearTimeout(handle)
  }, [query, search.q])

  function update(patch: Partial<TracesSearch>) {
    void navigate({
      search: (prev) => ({ ...prev, ...patch }),
      replace: true,
      resetScroll: false,
    })
  }

  const filtering =
    search.q ||
    search.service ||
    search.model ||
    search.status ||
    search.range ||
    search.order ||
    search.asc ||
    search.dur ||
    search.cost ||
    search.tok ||
    search.llm

  const active = chips(search)

  return (
    <div className="grid gap-2 border-b border-border/70 bg-card px-4 py-2.5">
      <div className="flex items-center gap-2">
        <Field label="Span name" className="min-w-40 flex-1">
          <Input
            value={query}
            placeholder="Filter by name"
            onChange={(event) => setQuery(event.target.value)}
          />
        </Field>
        <Field label="Time" className="w-32 shrink-0">
          <Choice
            value={search.range ?? "24h"}
            placeholder="24 hours"
            onChange={(value) => update({ range: value === "24h" ? undefined : (value as Range) })}
            options={ranges}
          />
        </Field>
        <Field label="Sort" className="hidden w-36 shrink-0 sm:grid">
          <Choice
            value={search.order ?? "start"}
            placeholder="Start time"
            onChange={(value) => update({ order: value === "start" ? undefined : (value as Order) })}
            options={orders}
          />
        </Field>
        <Button
          type="button"
          variant="secondary"
          className="hidden sm:inline-flex"
          onClick={() => update({ asc: search.asc ? undefined : true })}
        >
          {search.asc ? "Asc" : "Desc"}
        </Button>
        <Popover>
          <PopoverTrigger asChild>
            <Button type="button" variant={active.length > 0 ? "default" : "secondary"}>
              <SlidersHorizontalIcon />
              Filters
              {active.length > 0 ? <span className="font-mono text-xs">{active.length}</span> : null}
            </Button>
          </PopoverTrigger>
          <PopoverContent className="grid w-80 gap-3">
            <div className="grid grid-cols-2 gap-3">
              <Field label="Service" visible>
                <Choice
                  value={search.service ?? "all"}
                  placeholder="All services"
                  onChange={(value) => update({ service: value === "all" ? undefined : value })}
                  options={[
                    { value: "all", label: "All services" },
                    ...(services.data?.serviceNames ?? []).map((name) => ({ value: name, label: name })),
                  ]}
                />
              </Field>
              <Field label="Model" visible>
                <Choice
                  value={search.model ?? "all"}
                  placeholder="All models"
                  onChange={(value) => update({ model: value === "all" ? undefined : value })}
                  options={[
                    { value: "all", label: "All models" },
                    ...(models.data?.models ?? []).map((name) => ({ value: name, label: name })),
                  ]}
                />
              </Field>
              <Field label="Status" visible>
                <Choice
                  value={search.status ?? "any"}
                  placeholder="Any status"
                  onChange={(value) =>
                    update({ status: value === "any" ? undefined : (value as StatusFilter) })
                  }
                  options={statuses}
                />
              </Field>
              <Field label="Calls" visible>
                <Choice
                  value={search.llm ? "llm" : "all"}
                  placeholder="All calls"
                  onChange={(value) => update({ llm: value === "llm" ? true : undefined })}
                  options={[
                    { value: "all", label: "All calls" },
                    { value: "llm", label: "LLM calls" },
                  ]}
                />
              </Field>
              <Field label="Duration" visible>
                <Choice
                  value={search.dur ?? "any"}
                  placeholder="Any duration"
                  onChange={(value) => update({ dur: value === "any" ? undefined : (value as DurationFloor) })}
                  options={[{ value: "any", label: "Any" }, ...durations]}
                />
              </Field>
              <Field label="Cost" visible>
                <Choice
                  value={search.cost ?? "any"}
                  placeholder="Any cost"
                  onChange={(value) => update({ cost: value === "any" ? undefined : (value as CostFloor) })}
                  options={[{ value: "any", label: "Any" }, ...costs]}
                />
              </Field>
              <Field label="Tokens" visible className="col-span-2">
                <Choice
                  value={search.tok ?? "any"}
                  placeholder="Any size"
                  onChange={(value) => update({ tok: value === "any" ? undefined : (value as TokenFloor) })}
                  options={[{ value: "any", label: "Any size" }, ...tokenFloors]}
                />
              </Field>
            </div>
          </PopoverContent>
        </Popover>
        <Button
          type="button"
          variant="outline"
          disabled={!filtering}
          onClick={() =>
            void navigate({
              search: {},
              replace: true,
            })
          }
        >
          Reset
        </Button>
      </div>
      {active.length > 0 ? (
        <div className="flex flex-wrap gap-1.5">
          {active.map((chip) => (
            <button
              key={chip.key}
              type="button"
              className="chip-label inline-flex items-center gap-1 rounded-sm border border-muted-foreground/50 bg-wash-raised px-2 py-1 text-xs text-foreground transition-colors duration-150 hover:bg-control"
              onClick={() => update(cleared(chip.key))}
            >
              {chip.label}
              <XIcon className="size-3 text-muted-foreground" />
              <span className="sr-only">Remove {chip.label}</span>
            </button>
          ))}
        </div>
      ) : null}
    </div>
  )
}

function chips(search: TracesSearch): { key: keyof TracesSearch; label: string }[] {
  const items: { key: keyof TracesSearch; label: string }[] = []
  if (search.service) items.push({ key: "service", label: search.service })
  if (search.model) items.push({ key: "model", label: search.model })
  if (search.status) items.push({ key: "status", label: labelOf(statuses, search.status) })
  if (search.llm) items.push({ key: "llm", label: "LLM calls" })
  if (search.dur) items.push({ key: "dur", label: `Duration ${labelOf(durations, search.dur)}` })
  if (search.cost) items.push({ key: "cost", label: `Cost ${labelOf(costs, search.cost)}` })
  if (search.tok) items.push({ key: "tok", label: labelOf(tokenFloors, search.tok) })
  if (search.range) items.push({ key: "range", label: labelOf(ranges, search.range) })
  return items
}

function labelOf(options: { value: string; label: string }[], value: string): string {
  return options.find((option) => option.value === value)?.label ?? value
}

function cleared(key: keyof TracesSearch): Partial<TracesSearch> {
  return { [key]: undefined }
}

function Field({
  label,
  className,
  visible = false,
  children,
}: {
  label: string
  className?: string
  visible?: boolean
  children: ReactNode
}) {
  return (
    <div className={`grid gap-1 ${className ?? ""}`}>
      <Label className={visible ? "pixel-label text-xs font-normal text-muted-foreground" : "sr-only"}>{label}</Label>
      {children}
    </div>
  )
}

function Choice({
  value,
  placeholder,
  options,
  onChange,
}: {
  value: string
  placeholder: string
  options: { value: string; label: string }[]
  onChange: (value: string) => void
}) {
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger className="w-full">
        <SelectValue placeholder={placeholder} />
      </SelectTrigger>
      <SelectContent>
        {options.map((option) => (
          <SelectItem key={option.value} value={option.value}>
            {option.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
