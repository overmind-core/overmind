import { useId, useState } from "react";

import { motion, useReducedMotion } from "motion/react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { CreditsAmount } from "@/components/ui/credits";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { useBillingAccount, useTopUpCredits } from "@/hooks/use-billing-account";
import { cn } from "@/lib/utils";
import { useBillingUsage } from "./spend-breakdown";

export function CreditTopUp() {
  const { data: account } = useBillingAccount();
  const usage = useBillingUsage(30);
  const topUp = useTopUpCredits();
  const [selected, setSelected] = useState("25");
  const [custom, setCustom] = useState("");
  const reduce = useReducedMotion();
  const pill = useId();
  const value = Number(selected === "other" ? custom : selected);
  const valid = Number.isInteger(value) && value >= 1 && value <= 1000;
  const balance = account ? Number(account.creditsUsd) : undefined;
  const perDay = usage.data
    ? usage.data.records.reduce((sum, r) => sum + Number(r.spentUsd), 0) / usage.data.days
    : undefined;
  const scale = Math.max(0, balance ?? 0) + Math.max(100, valid ? value : 0);
  const duration = (amount: number) =>
    perDay && perDay > 0 ? `~${Math.max(1, Math.round(amount / perDay))} days` : undefined;
  return (
    <div aria-label="Credit top-up" className="space-y-4">
      <header className="flex justify-between gap-3">
        <h2 className="text-base">Credits</h2>
        {perDay !== undefined && perDay > 0 && (
          <span className="text-xs text-muted-foreground">
            <CreditsAmount usd={perDay} /> / day
          </span>
        )}
      </header>
      <div className="flex items-baseline gap-2">
        <span className="text-3xl tabular-nums">
          {balance === undefined ? "—" : <CreditsAmount usd={balance} />}
        </span>
        <span className="text-sm text-muted-foreground">available</span>
      </div>
      <div aria-hidden className="flex h-2 overflow-hidden rounded-sm bg-muted">
        <motion.div
          animate={{ width: `${(Math.max(0, balance ?? 0) / scale) * 100}%` }}
          className="h-full bg-info"
          initial={false}
          transition={{ duration: reduce ? 0 : 0.3 }}
        />
        <motion.div
          animate={{ width: `${((valid ? value : 0) / scale) * 100}%` }}
          className="h-full bg-info/30"
          initial={false}
          transition={{ duration: reduce ? 0 : 0.3 }}
        />
      </div>
      <div
        aria-label="Purchase amount"
        className="grid grid-cols-5 gap-1 rounded-md bg-muted p-1"
        role="group"
      >
        {["10", "25", "50", "100", "other"].map((amount) => (
          <button
            aria-pressed={selected === amount}
            className="relative isolate flex min-w-0 flex-col items-center gap-1 rounded-md px-1 py-3 text-sm focus-visible:outline focus-visible:outline-ring"
            key={amount}
            onClick={() => setSelected(amount)}
            type="button"
          >
            {selected === amount && (
              <motion.span
                className="absolute inset-0 -z-10 rounded-md bg-card"
                layoutId={pill}
                transition={{ duration: reduce ? 0 : 0.2 }}
              />
            )}
            <span>{amount === "other" ? "Other" : `$${amount}`}</span>
            {amount !== "other" && (
              <span className="text-xs text-muted-foreground">{Number(amount) * 100}</span>
            )}
          </button>
        ))}
      </div>
      {selected === "other" && (
        <label className="block space-y-2 text-sm">
          Amount in USD
          <Input
            aria-invalid={custom !== "" && !valid}
            inputMode="numeric"
            max={1000}
            min={1}
            onChange={(event) => setCustom(event.target.value)}
            step={1}
            type="number"
            value={custom}
          />
          <span className="text-xs text-muted-foreground">$1–$1,000 in whole dollars.</span>
        </label>
      )}
      {perDay !== undefined && perDay > 0 && balance !== undefined && valid && (
        <p className="text-xs text-muted-foreground">
          {duration(Math.max(0, balance) + value)} at the last 30 days’ recorded pace.
        </p>
      )}
      {topUp.error && <Alert variant="destructive">Could not open checkout. Try again.</Alert>}
      <footer className="flex items-center justify-between gap-3">
        <span className="text-xs text-muted-foreground">
          {valid ? (
            <>
              <CreditsAmount usd={value} /> added · ${value}
            </>
          ) : (
            "Choose an amount"
          )}
        </span>
        <Button
          className={cn("shrink-0")}
          disabled={!valid || topUp.isPending}
          onClick={() =>
            topUp.mutate(value, {
              onSuccess: (result) => {
                window.location.href = result.checkoutUrl;
              },
            })
          }
          size="sm"
        >
          {topUp.isPending && <Spinner />}Continue
        </Button>
      </footer>
      <p className="text-xs text-muted-foreground">
        One-time payment through Stripe. 100 credits = $1.
      </p>
    </div>
  );
}
