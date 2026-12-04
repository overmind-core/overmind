import { type ReactNode, useCallback, useEffect, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { modelsQuery, servicesQuery } from "@/lib/otel-rpc/queries";
import type {
  CostFloor,
  DurationFloor,
  Order,
  Range,
  StatusFilter,
  TokenFloor,
  TracesSearch,
} from "@/lib/otel-rpc/search";

const ranges: { value: Range; label: string }[] = [
  { label: "15 minutes", value: "15m" },
  { label: "1 hour", value: "1h" },
  { label: "24 hours", value: "24h" },
  { label: "7 days", value: "7d" },
  { label: "All time", value: "all" },
];

const statuses: { value: StatusFilter; label: string }[] = [
  { label: "Any status", value: "any" },
  { label: "Error", value: "error" },
  { label: "OK", value: "ok" },
  { label: "Unset", value: "unset" },
];

const durations: { value: DurationFloor; label: string }[] = [
  { label: "≥ 250 ms", value: "250ms" },
  { label: "≥ 1 s", value: "1s" },
  { label: "≥ 5 s", value: "5s" },
  { label: "≥ 15 s", value: "15s" },
  { label: "≥ 30 s", value: "30s" },
];

const costs: { value: CostFloor; label: string }[] = [
  { label: "≥ $0.0001", value: "0.0001" },
  { label: "≥ $0.001", value: "0.001" },
  { label: "≥ $0.01", value: "0.01" },
  { label: "≥ $0.10", value: "0.1" },
  { label: "≥ $1", value: "1" },
];

const tokenFloors: { value: TokenFloor; label: string }[] = [
  { label: "≥ 1k tokens", value: "1k" },
  { label: "≥ 4k tokens", value: "4k" },
  { label: "≥ 16k tokens", value: "16k" },
  { label: "≥ 64k tokens", value: "64k" },
];

const orders: { value: Order; label: string }[] = [
  { label: "Start time", value: "start" },
  { label: "Duration", value: "duration" },
  { label: "Name", value: "name" },
  { label: "Status", value: "status" },
  { label: "Service", value: "service" },
  { label: "Tokens", value: "tokens" },
  { label: "Cost", value: "cost" },
  { label: "Model", value: "model" },
];

const tracesRoute = getRouteApi("/_auth/telemetry/");

export function Filters() {
  const search = tracesRoute.useSearch();
  const navigate = tracesRoute.useNavigate();
  const services = useQuery(servicesQuery());
  const models = useQuery(modelsQuery());
  const [query, setQuery] = useState(search.q ?? "");
  const update = useCallback(
    (patch: Partial<TracesSearch>) => {
      void navigate({
        replace: true,
        resetScroll: false,
        search: (prev) => ({ ...prev, ...patch }),
      });
    },
    [navigate]
  );

  useEffect(() => {
    setQuery(search.q ?? "");
  }, [search.q]);

  useEffect(() => {
    const handle = setTimeout(() => {
      const next = query.trim();
      if (next === (search.q ?? "")) return;
      update({ q: next || undefined });
    }, 250);
    return () => clearTimeout(handle);
  }, [query, search.q, update]);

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
    search.llm;

  const active = chips(search);

  return (
    <div className="grid gap-2 border-b border-border/70 bg-card px-4 py-2.5">
      <div className="flex items-center gap-2">
        <Field className="min-w-40 flex-1" label="Span name">
          <Input
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Filter by name"
            value={query}
          />
        </Field>
        <Field className="w-32 shrink-0" label="Time">
          <Choice
            onChange={(value) => update({ range: value === "24h" ? undefined : (value as Range) })}
            options={ranges}
            placeholder="24 hours"
            value={search.range ?? "24h"}
          />
        </Field>
        <Field className="hidden w-36 shrink-0 sm:grid" label="Sort">
          <Choice
            onChange={(value) =>
              update({ order: value === "start" ? undefined : (value as Order) })
            }
            options={orders}
            placeholder="Start time"
            value={search.order ?? "start"}
          />
        </Field>
        <Button
          className="hidden sm:inline-flex"
          onClick={() => update({ asc: search.asc ? undefined : true })}
          type="button"
          variant="secondary"
        >
          {search.asc ? "Asc" : "Desc"}
        </Button>
        <Popover>
          <PopoverTrigger asChild>
            <Button type="button" variant={active.length > 0 ? "default" : "secondary"}>
              <Icon.filter />
              Filters
              {active.length > 0 ? (
                <span className="font-mono text-xs">{active.length}</span>
              ) : null}
            </Button>
          </PopoverTrigger>
          <PopoverContent className="grid w-80 gap-3">
            <div className="grid grid-cols-2 gap-3">
              <Field label="Service" visible>
                <Choice
                  onChange={(value) => update({ service: value === "all" ? undefined : value })}
                  options={[
                    { label: "All services", value: "all" },
                    ...(services.data?.serviceNames ?? []).map((name) => ({
                      label: name,
                      value: name,
                    })),
                  ]}
                  placeholder="All services"
                  value={search.service ?? "all"}
                />
              </Field>
              <Field label="Model" visible>
                <Choice
                  onChange={(value) => update({ model: value === "all" ? undefined : value })}
                  options={[
                    { label: "All models", value: "all" },
                    ...(models.data?.models ?? []).map((name) => ({ label: name, value: name })),
                  ]}
                  placeholder="All models"
                  value={search.model ?? "all"}
                />
              </Field>
              <Field label="Status" visible>
                <Choice
                  onChange={(value) =>
                    update({ status: value === "any" ? undefined : (value as StatusFilter) })
                  }
                  options={statuses}
                  placeholder="Any status"
                  value={search.status ?? "any"}
                />
              </Field>
              <Field label="Calls" visible>
                <Choice
                  onChange={(value) => update({ llm: value === "llm" ? true : undefined })}
                  options={[
                    { label: "All calls", value: "all" },
                    { label: "LLM calls", value: "llm" },
                  ]}
                  placeholder="All calls"
                  value={search.llm ? "llm" : "all"}
                />
              </Field>
              <Field label="Duration" visible>
                <Choice
                  onChange={(value) =>
                    update({ dur: value === "any" ? undefined : (value as DurationFloor) })
                  }
                  options={[{ label: "Any", value: "any" }, ...durations]}
                  placeholder="Any duration"
                  value={search.dur ?? "any"}
                />
              </Field>
              <Field label="Cost" visible>
                <Choice
                  onChange={(value) =>
                    update({ cost: value === "any" ? undefined : (value as CostFloor) })
                  }
                  options={[{ label: "Any", value: "any" }, ...costs]}
                  placeholder="Any cost"
                  value={search.cost ?? "any"}
                />
              </Field>
              <Field className="col-span-2" label="Tokens" visible>
                <Choice
                  onChange={(value) =>
                    update({ tok: value === "any" ? undefined : (value as TokenFloor) })
                  }
                  options={[{ label: "Any size", value: "any" }, ...tokenFloors]}
                  placeholder="Any size"
                  value={search.tok ?? "any"}
                />
              </Field>
            </div>
          </PopoverContent>
        </Popover>
        <Button
          disabled={!filtering}
          onClick={() =>
            void navigate({
              replace: true,
              search: {},
            })
          }
          type="button"
          variant="outline"
        >
          Reset
        </Button>
      </div>
      {active.length > 0 ? (
        <div className="flex flex-wrap gap-1.5">
          {active.map((chip) => (
            <button
              className="chip-label inline-flex items-center gap-1 rounded-sm border border-muted-foreground/50 bg-wash-raised px-2 py-1 text-xs text-foreground transition-colors duration-150 hover:bg-control"
              key={chip.key}
              onClick={() => update(cleared(chip.key))}
              type="button"
            >
              {chip.label}
              <Icon.close className="size-3 text-muted-foreground" />
              <span className="sr-only">Remove {chip.label}</span>
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

function chips(search: TracesSearch): { key: keyof TracesSearch; label: string }[] {
  const items: { key: keyof TracesSearch; label: string }[] = [];
  if (search.service) items.push({ key: "service", label: search.service });
  if (search.model) items.push({ key: "model", label: search.model });
  if (search.status) items.push({ key: "status", label: labelOf(statuses, search.status) });
  if (search.llm) items.push({ key: "llm", label: "LLM calls" });
  if (search.dur) items.push({ key: "dur", label: `Duration ${labelOf(durations, search.dur)}` });
  if (search.cost) items.push({ key: "cost", label: `Cost ${labelOf(costs, search.cost)}` });
  if (search.tok) items.push({ key: "tok", label: labelOf(tokenFloors, search.tok) });
  if (search.range) items.push({ key: "range", label: labelOf(ranges, search.range) });
  return items;
}

function labelOf(options: { value: string; label: string }[], value: string): string {
  return options.find((option) => option.value === value)?.label ?? value;
}

function cleared(key: keyof TracesSearch): Partial<TracesSearch> {
  return { [key]: undefined };
}

function Field({
  label,
  className,
  visible = false,
  children,
}: {
  label: string;
  className?: string;
  visible?: boolean;
  children: ReactNode;
}) {
  return (
    <div className={`grid gap-1 ${className ?? ""}`}>
      <Label
        className={visible ? "pixel-label text-xs font-normal text-muted-foreground" : "sr-only"}
      >
        {label}
      </Label>
      {children}
    </div>
  );
}

function Choice({
  value,
  placeholder,
  options,
  onChange,
}: {
  value: string;
  placeholder: string;
  options: { value: string; label: string }[];
  onChange: (value: string) => void;
}) {
  return (
    <Select onValueChange={onChange} value={value}>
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
  );
}
