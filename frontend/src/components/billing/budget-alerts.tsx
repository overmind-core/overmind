import { useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { motion, useReducedMotion } from "motion/react";
import { Slider as SliderPrimitive } from "radix-ui";

import api from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { CreditsAmount } from "@/components/ui/credits";
import { Input } from "@/components/ui/input";
import { LoadingState, Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import type { BillingBudget } from "@/openapi";

export function BudgetAlerts() {
  const query = useQuery({
    queryFn: () => api.billing.billingBudgetRetrieve(),
    queryKey: ["billing-budget"],
    refetchInterval: 30000,
  });
  return (
    <Card className="p-5">
      {query.isLoading ? (
        <LoadingState label="Loading budget" />
      ) : query.data ? (
        <BudgetEditor
          budget={query.data}
          key={`${query.data.amountUsd}:${query.data.thresholds.join(",")}`}
        />
      ) : (
        <Alert variant="destructive">
          Could not load budget.{" "}
          <Button onClick={() => void query.refetch()} variant="secondary">
            Retry
          </Button>
        </Alert>
      )}
    </Card>
  );
}
function BudgetEditor({ budget }: { budget: BillingBudget }) {
  const client = useQueryClient();
  const reduce = useReducedMotion();
  const [amount, setAmount] = useState(
    budget.amountUsd === null ? "" : String(Number(budget.amountUsd) * 100)
  );
  const [thresholds, setThresholds] = useState(budget.thresholds);
  const [editing, setEditing] = useState(budget.amountUsd === null);
  const value = Number(amount) / 100;
  const spent = Number(budget.spentUsd);
  const saved = budget.amountUsd !== null;
  const activeBudget = editing ? value : Number(budget.amountUsd);
  const ratio = activeBudget > 0 ? spent / activeBudget : 0;
  const reached = activeBudget > 0 && ratio >= 1;
  const next = thresholds.find((t) => ratio * 100 < t) ?? 100;
  const save = useMutation({
    mutationFn: (clear: boolean) =>
      api.billing.billingBudgetUpdate({
        billingBudgetRequestRequest: { amountUsd: clear ? null : String(value), thresholds },
      }),
    onSuccess: (data) => {
      client.setQueryData(["billing-budget"], data);
      setEditing(false);
    },
  });
  return (
    <div className="space-y-4">
      <header className="flex items-center justify-between gap-2">
        <h2 className="text-base">Budget alerts</h2>
        <span className="text-xs text-muted-foreground">
          Resets{" "}
          {budget.resetsAt.toLocaleDateString(undefined, {
            day: "numeric",
            month: "short",
            timeZone: "UTC",
          })}
        </span>
      </header>
      <div className="flex items-baseline gap-2">
        <span className="text-2xl">
          <CreditsAmount usd={spent} />
        </span>
        <span className="text-sm text-muted-foreground">
          {saved || (editing && value > 0) ? (
            <>
              / <CreditsAmount usd={activeBudget} /> budget
            </>
          ) : (
            "this month"
          )}
        </span>
        {activeBudget > 0 && (
          <span
            className={cn("ml-auto text-sm", reached ? "text-warning" : "text-muted-foreground")}
          >
            {Math.round(ratio * 100)}%
          </span>
        )}
      </div>
      {editing && (
        <label className="block space-y-2 text-sm">
          Monthly budget (credits)
          <Input
            inputMode="numeric"
            min="100"
            onChange={(event) => setAmount(event.target.value)}
            placeholder="e.g. 10,000"
            step="100"
            type="number"
            value={amount}
          />
        </label>
      )}
      {activeBudget > 0 && (
        <>
          <p className={cn("text-sm", reached ? "text-warning" : "text-muted-foreground")}>
            {reached ? (
              "Monthly budget reached."
            ) : (
              <>
                <CreditsAmount usd={Math.max(0, (activeBudget * next) / 100 - spent)} /> until the{" "}
                {next}% alert.
              </>
            )}
          </p>
          <SliderPrimitive.Root
            aria-label="Budget alert thresholds"
            className="relative flex h-7 w-full touch-none items-center select-none"
            disabled={!editing}
            max={100}
            min={0}
            minStepsBetweenThumbs={1}
            onValueChange={(values) =>
              setThresholds(values.map((value) => Math.min(99, Math.max(1, value))))
            }
            value={thresholds}
          >
            <SliderPrimitive.Track className="relative h-1.5 w-full grow overflow-hidden rounded-sm bg-muted">
              <motion.div
                animate={{ width: `${Math.min(100, ratio * 100)}%` }}
                className={cn("absolute h-full", reached ? "bg-warning" : "bg-info")}
                initial={false}
                transition={{ duration: reduce ? 0 : 0.4 }}
              />
            </SliderPrimitive.Track>
            {thresholds.map((value, index) => (
              <SliderPrimitive.Thumb
                aria-label={`Alert ${index + 1} threshold`}
                aria-valuetext={`${value}%`}
                className="block size-3 rounded-sm border-2 border-card bg-info outline-none focus-visible:ring-2 focus-visible:ring-ring"
                key={index}
              />
            ))}
          </SliderPrimitive.Root>
          {editing && (
            <p className="text-xs text-muted-foreground">
              Drag a marker or use the arrow keys to set an alert.
            </p>
          )}
          <div className="space-y-1 rounded-md bg-muted px-3 py-2">
            {[...thresholds, 100].map((level) => (
              <div className="flex items-center gap-3 py-2 text-xs" key={level}>
                <span className="w-9">{level}%</span>
                <span>
                  <CreditsAmount usd={(activeBudget * level) / 100} />
                </span>
                <span className="ml-auto text-muted-foreground">
                  {ratio * 100 >= level ? "Reached" : "In-app alert"}
                </span>
              </div>
            ))}
          </div>
        </>
      )}
      <p className="text-xs leading-relaxed text-muted-foreground">
        Alerts appear here for your account. Work continues when the budget is reached.
      </p>
      {save.error && <Alert variant="destructive">Could not save budget. Try again.</Alert>}
      <footer className="flex justify-end gap-2">
        {editing ? (
          <>
            <Button
              disabled={save.isPending}
              onClick={() => {
                setAmount(saved ? String(Number(budget.amountUsd) * 100) : "");
                setThresholds(budget.thresholds);
                setEditing(false);
              }}
              size="sm"
              variant="secondary"
            >
              Cancel
            </Button>
            <Button
              disabled={save.isPending || !Number.isFinite(value) || value < 1}
              onClick={() => save.mutate(false)}
              size="sm"
            >
              {save.isPending && <Spinner />}Save alerts
            </Button>
          </>
        ) : (
          <>
            {saved && (
              <Button
                disabled={save.isPending}
                onClick={() => save.mutate(true)}
                size="sm"
                variant="secondary"
              >
                Turn off
              </Button>
            )}
            <Button onClick={() => setEditing(true)} size="sm" variant="secondary">
              {saved ? "Edit alerts" : "Set budget"}
            </Button>
          </>
        )}
      </footer>
    </div>
  );
}
