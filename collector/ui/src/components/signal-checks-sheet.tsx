import { useState } from "react"
import type { JsonObject } from "@bufbuild/protobuf"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { PencilIcon, PlusIcon, SlidersHorizontalIcon, Trash2Icon } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
  SheetTrigger,
} from "@/components/ui/sheet"
import type { SignalCatalogItem } from "@/gen/v1/signals_pb"
import { signalClient } from "@/lib/connect"
import { structJson } from "@/lib/format"

const CATEGORY_ORDER = [
  { key: "reliability", label: "Reliability" },
  { key: "performance", label: "Performance" },
  { key: "cost", label: "Cost" },
  { key: "quality", label: "Quality" },
  { key: "safety", label: "Safety" },
] as const

type SignalChecksSheetProps = {
  service: string
  catalogItems: SignalCatalogItem[]
  onCreateCustom: () => void
  onEditCustom: (item: SignalCatalogItem) => void
}

export function SignalChecksSheet({
  service,
  catalogItems,
  onCreateCustom,
  onEditCustom,
}: SignalChecksSheetProps) {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null)

  async function invalidateSignals() {
    await queryClient.invalidateQueries({ queryKey: ["signals"] })
  }

  const toggleRuleMutation = useMutation({
    mutationFn: (item: SignalCatalogItem) =>
      signalClient.setSignalSubscription({
        serviceName: service,
        signalType: item.signalType,
        enabled: !item.enabled,
        config: item.effectiveConfig,
      }),
    onSuccess: invalidateSignals,
  })

  const updateConfigMutation = useMutation({
    mutationFn: async (params: { item: SignalCatalogItem; config: JsonObject }) => {
      await signalClient.setSignalSubscription({
        serviceName: service,
        signalType: params.item.signalType,
        enabled: params.item.enabled,
        config: params.config,
      })
      await signalClient.runSignals({})
    },
    onSuccess: invalidateSignals,
  })

  const deleteCustomMutation = useMutation({
    mutationFn: (signalType: string) => signalClient.deleteCustomSignal({ signalType }),
    onSuccess: async () => {
      setConfirmDelete(null)
      await invalidateSignals()
    },
  })

  const customItems = catalogItems.filter((item) => item.isCustom)
  const builtinItems = catalogItems.filter((item) => !item.isCustom)

  return (
    <Sheet open={open} onOpenChange={setOpen}>
      <SheetTrigger asChild>
        <Button type="button" variant="secondary">
          <SlidersHorizontalIcon />
          Checks
          <span className="font-mono text-xs text-muted-foreground">{catalogItems.length}</span>
        </Button>
      </SheetTrigger>
      <SheetContent side="right" className="w-full gap-0 p-0 sm:max-w-lg">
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
              type="button"
              size="xs"
              onClick={() => {
                setOpen(false)
                onCreateCustom()
              }}
            >
              <PlusIcon />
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
                  type="button"
                  variant="secondary"
                  size="xs"
                  onClick={() => {
                    setOpen(false)
                    onCreateCustom()
                  }}
                >
                  Create one
                </Button>
              </div>
            ) : (
              <div className="divide-y divide-border/70">
                {customItems.map((item) => {
                  const isDeleting = confirmDelete === item.signalType
                  return (
                    <div
                      key={item.signalType}
                      className="flex items-start justify-between gap-3 px-5 py-4"
                    >
                      <div className="grid min-w-0 gap-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="text-sm font-medium text-foreground">{item.title}</span>
                          <Badge variant="info">Custom</Badge>
                          <SeverityBadge severity={item.severity} />
                        </div>
                        {item.description ? (
                          <p className="prose-body text-xs text-muted-foreground">{item.description}</p>
                        ) : null}
                        {item.spec ? (
                          <div className="mt-0.5 flex flex-wrap items-center gap-1.5">
                            <span className="chip-label rounded-sm border border-border bg-wash-raised px-1.5 py-0.5 font-mono text-xs text-muted-foreground">
                              scope:{item.spec.scope}
                            </span>
                            {item.spec.conditions.slice(0, 3).map((cond, idx) => (
                              <span
                                key={`${cond.field}-${idx}`}
                                className="chip-label rounded-sm border border-border bg-wash-raised px-1.5 py-0.5 font-mono text-xs text-muted-foreground"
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
                              type="button"
                              size="xs"
                              variant="destructive"
                              disabled={deleteCustomMutation.isPending}
                              onClick={() => deleteCustomMutation.mutate(item.signalType)}
                            >
                              Delete
                            </Button>
                            <Button
                              type="button"
                              size="xs"
                              variant="secondary"
                              onClick={() => setConfirmDelete(null)}
                            >
                              Cancel
                            </Button>
                          </>
                        ) : (
                          <>
                            <Button
                              type="button"
                              size="icon-xs"
                              variant="ghost"
                              aria-label="Edit custom signal"
                              title="Edit custom signal"
                              onClick={() => {
                                setOpen(false)
                                onEditCustom(item)
                              }}
                            >
                              <PencilIcon className="text-muted-foreground" />
                            </Button>
                            <Button
                              type="button"
                              size="icon-xs"
                              variant="ghost"
                              aria-label="Delete custom signal"
                              title="Delete custom signal"
                              onClick={() => setConfirmDelete(item.signalType)}
                            >
                              <Trash2Icon className="text-muted-foreground" />
                            </Button>
                            <Button
                              type="button"
                              size="xs"
                              variant={item.enabled ? "default" : "secondary"}
                              disabled={toggleRuleMutation.isPending}
                              onClick={() => toggleRuleMutation.mutate(item)}
                            >
                              {item.enabled ? "On" : "Off"}
                            </Button>
                          </>
                        )}
                      </div>
                    </div>
                  )
                })}
              </div>
            )}
          </section>

          {/* Built-in signals grouped by category */}
          {CATEGORY_ORDER.map(({ key, label }) => {
            const items = builtinItems.filter((item) => item.category === key)
            if (items.length === 0) return null
            return (
              <section key={key} className="border-b border-border/70 last:border-b-0">
                <div className="border-b border-border/70 bg-wash-subtle px-5 py-2">
                  <span className="pixel-label text-xs text-muted-foreground">
                    {label} ({items.length})
                  </span>
                </div>
                <div className="divide-y divide-border/70">
                  {items.map((item) => (
                    <BuiltinCheckRow
                      key={`${service}:${item.signalType}:${JSON.stringify(structJson(item.effectiveConfig))}`}
                      item={item}
                      toggling={toggleRuleMutation.isPending}
                      savingConfig={updateConfigMutation.isPending}
                      onToggle={() => toggleRuleMutation.mutate(item)}
                      onSaveConfig={(config) => updateConfigMutation.mutate({ item, config })}
                    />
                  ))}
                </div>
              </section>
            )
          })}
        </div>
      </SheetContent>
    </Sheet>
  )
}

function BuiltinCheckRow({
  item,
  toggling,
  savingConfig,
  onToggle,
  onSaveConfig,
}: {
  item: SignalCatalogItem
  toggling: boolean
  savingConfig: boolean
  onToggle: () => void
  onSaveConfig: (config: JsonObject) => void
}) {
  const effective = structJson(item.effectiveConfig)
  const defaults = structJson(item.defaultParams)
  const paramKeys = Object.keys(defaults).filter((k) => typeof defaults[k] === "number")

  const [drafts, setDrafts] = useState<Record<string, string>>(() => {
    const out: Record<string, string> = {}
    for (const k of paramKeys) {
      const val = effective[k] ?? defaults[k]
      out[k] = val !== undefined ? String(val) : ""
    }
    return out
  })

  const dirty = paramKeys.some((k) => {
    const currentVal = effective[k] ?? defaults[k]
    return drafts[k] !== String(currentVal)
  })

  function handleSave() {
    const nextConfig: JsonObject = { ...effective }
    for (const k of paramKeys) {
      const parsed = Number(drafts[k])
      if (Number.isFinite(parsed)) {
        nextConfig[k] = parsed
      }
    }
    onSaveConfig(nextConfig)
  }

  return (
    <div className="flex items-start justify-between gap-3 px-5 py-4">
      <div className="grid min-w-0 flex-1 gap-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium text-foreground">{item.title}</span>
          <SeverityBadge severity={item.severity} />
        </div>
        <p className="prose-body text-xs text-muted-foreground">{item.description}</p>
        {paramKeys.length > 0 ? (
          <div className="mt-1.5 flex flex-wrap items-center gap-2">
            {paramKeys.map((k) => (
              <label key={k} className="flex items-center gap-1.5 text-xs text-muted-foreground">
                <span className="font-mono">{k}</span>
                <Input
                  type="number"
                  step="any"
                  size="xs"
                  className="w-24 font-mono"
                  value={drafts[k] ?? ""}
                  onChange={(e) => setDrafts((prev) => ({ ...prev, [k]: e.target.value }))}
                />
              </label>
            ))}
            {dirty ? (
              <Button
                type="button"
                size="xs"
                variant="secondary"
                disabled={savingConfig}
                onClick={handleSave}
              >
                Save
              </Button>
            ) : null}
          </div>
        ) : null}
      </div>

      <Button
        type="button"
        size="xs"
        variant={item.enabled ? "default" : "secondary"}
        disabled={toggling}
        onClick={onToggle}
      >
        {item.enabled ? "On" : "Off"}
      </Button>
    </div>
  )
}

function SeverityBadge({ severity }: { severity: string }) {
  if (severity === "high") {
    return <Badge variant="error">High</Badge>
  }
  if (severity === "medium") {
    return <Badge variant="warning">Medium</Badge>
  }
  return <Badge variant="neutral">Low</Badge>
}
