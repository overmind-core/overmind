import { useState } from "react";

import type { JsonObject } from "@bufbuild/protobuf";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
  SheetTrigger,
} from "@/components/ui/sheet";
import { signalClient } from "@/lib/otel-rpc/connect";
import { structJson } from "@/lib/otel-rpc/format";
import type { SignalCatalogItem } from "@/lib/otel-rpc/gen/v1/signals_pb";

const CATEGORY_ORDER = [
  { key: "reliability", label: "Reliability" },
  { key: "performance", label: "Performance" },
  { key: "cost", label: "Cost" },
  { key: "quality", label: "Quality" },
  { key: "safety", label: "Safety" },
] as const;

type SignalChecksSheetProps = {
  service: string;
  catalogItems: SignalCatalogItem[];
  onCreateCustom: () => void;
  onEditCustom: (item: SignalCatalogItem) => void;
};

export function SignalChecksSheet({
  service,
  catalogItems,
  onCreateCustom,
  onEditCustom,
}: SignalChecksSheetProps) {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);

  async function invalidateSignals() {
    await queryClient.invalidateQueries({ queryKey: ["signals"] });
  }

  const toggleRuleMutation = useMutation({
    mutationFn: (item: SignalCatalogItem) =>
      signalClient.setSignalSubscription({
        config: item.effectiveConfig,
        enabled: !item.enabled,
        serviceName: service,
        signalType: item.signalType,
      }),
    onSuccess: invalidateSignals,
  });

  const updateConfigMutation = useMutation({
    mutationFn: async (params: { item: SignalCatalogItem; config: JsonObject }) => {
      await signalClient.setSignalSubscription({
        config: params.config,
        enabled: params.item.enabled,
        serviceName: service,
        signalType: params.item.signalType,
      });
      await signalClient.runSignals({});
    },
    onSuccess: invalidateSignals,
  });

  const deleteCustomMutation = useMutation({
    mutationFn: (signalType: string) => signalClient.deleteCustomSignal({ signalType }),
    onSuccess: async () => {
      setConfirmDelete(null);
      await invalidateSignals();
    },
  });

  const customItems = catalogItems.filter((item) => item.isCustom);
  const builtinItems = catalogItems.filter((item) => !item.isCustom);

  return (
    <Sheet onOpenChange={setOpen} open={open}>
      <SheetTrigger asChild>
        <Button type="button" variant="secondary">
          <Icon.filter />
          Checks
          <span className="font-mono text-xs text-muted-foreground">{catalogItems.length}</span>
        </Button>
      </SheetTrigger>
      <SheetContent className="w-full gap-0" side="right">
        <SheetHeader className="pr-14">
          <div className="flex items-center justify-between gap-2">
            <div>
              <SheetTitle>Signal checks</SheetTitle>
              <SheetDescription>
                {service
                  ? `Configure checks for service "${service}".`
                  : "Configure default checks applied to all services."}
              </SheetDescription>
            </div>
            <Button
              onClick={() => {
                setOpen(false);
                onCreateCustom();
              }}
              size="xs"
              type="button"
            >
              <Icon.add />
              New signal
            </Button>
          </div>
        </SheetHeader>

        <div className="min-h-0 flex-1 overflow-y-auto">
          {/* Custom signals section */}
          <section className="border-b border-border/70">
            <div className="flex items-center justify-between border-b border-border/70 bg-wash-subtle px-5 py-2">
              <span className="pixel-label text-xs text-muted-foreground">
                Custom signals ({customItems.length})
              </span>
            </div>

            {customItems.length === 0 ? (
              <div className="flex items-center justify-between gap-2 px-5 py-3 text-xs text-muted-foreground">
                <span>No custom signals defined yet.</span>
                <Button
                  onClick={() => {
                    setOpen(false);
                    onCreateCustom();
                  }}
                  size="xs"
                  type="button"
                  variant="secondary"
                >
                  Create one
                </Button>
              </div>
            ) : (
              <div className="divide-y divide-border/70">
                {customItems.map((item) => {
                  const isDeleting = confirmDelete === item.signalType;
                  return (
                    <div
                      className="flex items-start justify-between gap-3 px-5 py-4"
                      key={item.signalType}
                    >
                      <div className="grid min-w-0 gap-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="text-sm font-medium text-foreground">{item.title}</span>
                          <Badge variant="info">Custom</Badge>
                          <SeverityBadge severity={item.severity} />
                        </div>
                        {item.description ? (
                          <p className="text-xs text-muted-foreground">{item.description}</p>
                        ) : null}
                        {item.spec ? (
                          <div className="mt-0.5 flex flex-wrap items-center gap-1.5">
                            <span className="chip-label rounded-sm border border-border bg-wash-raised px-1.5 py-0.5 font-mono text-xs text-muted-foreground">
                              scope:{item.spec.scope}
                            </span>
                            {item.spec.conditions.slice(0, 3).map((cond, idx) => (
                              <span
                                className="chip-label rounded-sm border border-border bg-wash-raised px-1.5 py-0.5 font-mono text-xs text-muted-foreground"
                                key={`${cond.field}-${idx}`}
                              >
                                {cond.field} {cond.op}
                                {cond.value ? ` ${cond.value}` : ""}
                              </span>
                            ))}
                            {item.spec.conditions.length > 3 ? (
                              <span className="font-mono text-xs text-muted-foreground">
                                +{item.spec.conditions.length - 3} more
                              </span>
                            ) : null}
                          </div>
                        ) : null}
                      </div>

                      <div className="flex shrink-0 items-center gap-1">
                        {isDeleting ? (
                          <>
                            <Button
                              disabled={deleteCustomMutation.isPending}
                              onClick={() => deleteCustomMutation.mutate(item.signalType)}
                              size="xs"
                              type="button"
                              variant="destructive"
                            >
                              Delete
                            </Button>
                            <Button
                              onClick={() => setConfirmDelete(null)}
                              size="xs"
                              type="button"
                              variant="secondary"
                            >
                              Cancel
                            </Button>
                          </>
                        ) : (
                          <>
                            <Button
                              aria-label="Edit custom signal"
                              onClick={() => {
                                setOpen(false);
                                onEditCustom(item);
                              }}
                              size="icon-xs"
                              title="Edit custom signal"
                              type="button"
                              variant="ghost"
                            >
                              <Icon.edit className="text-muted-foreground" />
                            </Button>
                            <Button
                              aria-label="Delete custom signal"
                              onClick={() => setConfirmDelete(item.signalType)}
                              size="icon-xs"
                              title="Delete custom signal"
                              type="button"
                              variant="ghost"
                            >
                              <Icon.delete className="text-muted-foreground" />
                            </Button>
                            <Button
                              disabled={toggleRuleMutation.isPending}
                              onClick={() => toggleRuleMutation.mutate(item)}
                              size="xs"
                              type="button"
                              variant={item.enabled ? "default" : "secondary"}
                            >
                              {item.enabled ? "On" : "Off"}
                            </Button>
                          </>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          {/* Built-in signals grouped by category */}
          {CATEGORY_ORDER.map(({ key, label }) => {
            const items = builtinItems.filter((item) => item.category === key);
            if (items.length === 0) return null;
            return (
              <section className="border-b border-border/70 last:border-b-0" key={key}>
                <div className="border-b border-border/70 bg-wash-subtle px-5 py-2">
                  <span className="pixel-label text-xs text-muted-foreground">
                    {label} ({items.length})
                  </span>
                </div>
                <div className="divide-y divide-border/70">
                  {items.map((item) => (
                    <BuiltinCheckRow
                      item={item}
                      key={`${service}:${item.signalType}:${JSON.stringify(structJson(item.effectiveConfig))}`}
                      onSaveConfig={(config) => updateConfigMutation.mutate({ config, item })}
                      onToggle={() => toggleRuleMutation.mutate(item)}
                      savingConfig={updateConfigMutation.isPending}
                      toggling={toggleRuleMutation.isPending}
                    />
                  ))}
                </div>
              </section>
            );
          })}
        </div>
      </SheetContent>
    </Sheet>
  );
}

function BuiltinCheckRow({
  item,
  toggling,
  savingConfig,
  onToggle,
  onSaveConfig,
}: {
  item: SignalCatalogItem;
  toggling: boolean;
  savingConfig: boolean;
  onToggle: () => void;
  onSaveConfig: (config: JsonObject) => void;
}) {
  const effective = structJson(item.effectiveConfig);
  const defaults = structJson(item.defaultParams);
  const paramKeys = Object.keys(defaults).filter((k) => typeof defaults[k] === "number");

  const [drafts, setDrafts] = useState<Record<string, string>>(() => {
    const out: Record<string, string> = {};
    for (const k of paramKeys) {
      const val = effective[k] ?? defaults[k];
      out[k] = val !== undefined ? String(val) : "";
    }
    return out;
  });

  const dirty = paramKeys.some((k) => {
    const currentVal = effective[k] ?? defaults[k];
    return drafts[k] !== String(currentVal);
  });

  function handleSave() {
    const nextConfig: JsonObject = { ...effective };
    for (const k of paramKeys) {
      const parsed = Number(drafts[k]);
      if (Number.isFinite(parsed)) {
        nextConfig[k] = parsed;
      }
    }
    onSaveConfig(nextConfig);
  }

  return (
    <div className="flex items-start justify-between gap-3 px-5 py-4">
      <div className="grid min-w-0 flex-1 gap-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium text-foreground">{item.title}</span>
          <SeverityBadge severity={item.severity} />
        </div>
        <p className="text-xs text-muted-foreground">{item.description}</p>
        {paramKeys.length > 0 ? (
          <div className="mt-1.5 flex flex-wrap items-center gap-2">
            {paramKeys.map((k) => (
              <label className="flex items-center gap-1.5 text-xs text-muted-foreground" key={k}>
                <span className="font-mono">{k}</span>
                <Input
                  className="w-24 font-mono"
                  onChange={(e) => setDrafts((prev) => ({ ...prev, [k]: e.target.value }))}
                  size="xs"
                  step="any"
                  type="number"
                  value={drafts[k] ?? ""}
                />
              </label>
            ))}
            {dirty ? (
              <Button
                disabled={savingConfig}
                onClick={handleSave}
                size="xs"
                type="button"
                variant="secondary"
              >
                Save
              </Button>
            ) : null}
          </div>
        ) : null}
      </div>

      <Button
        disabled={toggling}
        onClick={onToggle}
        size="xs"
        type="button"
        variant={item.enabled ? "default" : "secondary"}
      >
        {item.enabled ? "On" : "Off"}
      </Button>
    </div>
  );
}

function SeverityBadge({ severity }: { severity: string }) {
  if (severity === "high") {
    return <Badge variant="error">High</Badge>;
  }
  if (severity === "medium") {
    return <Badge variant="warning">Medium</Badge>;
  }
  return <Badge variant="neutral">Low</Badge>;
}
