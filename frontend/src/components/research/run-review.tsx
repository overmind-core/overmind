// Run estimate anatomy and motion adapted from AI SDK Agents; see NOTICE.md.
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { Icon } from "@/components/ui/icons";
import type { ExperimentPlan } from "@/openapi";

export function RunReview({ plan }: { plan: ExperimentPlan }) {
  const reduce = useReducedMotion();
  const executions = plan.entries.filter((entry) => entry.disposition === "execute");
  const reused = plan.entries.filter((entry) => entry.disposition === "reuse");
  return (
    <section aria-label="Run review" className="flex min-w-0 flex-col gap-3 text-xs">
      <div className="flex h-6 items-center gap-2">
        <span className="inline-flex size-6 items-center justify-center rounded-md bg-cat-6/10 text-cat-6">
          <Icon.play className="size-3.5" />
        </span>
        <span className="font-medium">Review run</span>
        <span className="text-muted-foreground">Revision {plan.revision}</span>
      </div>
      <div className="space-y-1">
        <div className="flex items-baseline gap-1.5">
          <AnimatePresence initial={false} mode="popLayout">
            <motion.span
              animate={{ opacity: 1, y: 0 }}
              className="text-2xl leading-none tabular-nums"
              exit={{ opacity: 0, transition: { duration: 0.12 }, y: reduce ? 0 : -6 }}
              initial={{ opacity: 0, y: reduce ? 0 : 6 }}
              key={executions.length}
              transition={{ duration: reduce ? 0 : 0.22, ease: [0.25, 1, 0.5, 1] }}
            >
              {executions.length}
            </motion.span>
          </AnimatePresence>
          <span className="text-muted-foreground">execution requests</span>
        </div>
        <p className="text-muted-foreground">
          {reused.length} reused ·{" "}
          {plan.costUsd == null
            ? "Cost estimate unavailable"
            : `$${plan.costUsd.toFixed(2)} estimated`}
        </p>
      </div>
      <dl className="flex flex-wrap gap-x-4 gap-y-1 text-muted-foreground">
        {Object.entries(plan.resources).map(([name, count]) => (
          <div className="flex gap-1.5" key={name}>
            <dd className="tabular-nums text-foreground">{count}</dd>
            <dt>{name}</dt>
          </div>
        ))}
      </dl>
      <div aria-label="Resolved work" className="max-h-64 space-y-1 overflow-auto">
        {plan.entries
          .filter((entry) => entry.disposition !== "reference")
          .map((entry) => (
            <div
              className="flex items-start gap-2 rounded-sm bg-muted px-2 py-1.5"
              key={[...entry.path, entry.node].join("/")}
            >
              {entry.disposition === "reuse" ? (
                <Icon.success className="mt-0.5 size-3 text-success" />
              ) : (
                <Icon.play className="mt-0.5 size-3 text-muted-foreground" />
              )}
              <div className="min-w-0 flex-1">
                <p className="truncate">{entry.title}</p>
                {entry.path.length > 0 && (
                  <p className="truncate text-muted-foreground">{entry.path.join(" / ")}</p>
                )}
                <p className="text-muted-foreground">{entry.reason}</p>
                {entry.limit_usd != null && (
                  <p className="text-muted-foreground">${entry.limit_usd} allocation limit</p>
                )}
              </div>
              <span className="text-muted-foreground">{entry.disposition}</span>
            </div>
          ))}
      </div>
      <details className="text-muted-foreground">
        <summary className="cursor-pointer">Exact inputs and execution bounds</summary>
        <div className="mt-2 space-y-2">
          {plan.inputs.map((input) => (
            <p className="break-all" key={input.node}>
              {input.node} · {input.cell}
              <br />
              {input.fingerprint}
            </p>
          ))}
          <p>
            {plan.nodeAttempts} node attempts. {plan.jobNote}
          </p>
          <p>{plan.costNote}</p>
        </div>
      </details>
    </section>
  );
}
