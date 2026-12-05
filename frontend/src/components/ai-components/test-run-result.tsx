// Adapted from AI SDK Agents test-run-result; see NOTICE.md.
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { cn } from "@/lib/utils";

export interface CheckResult {
  id: string;
  name: string;
  state: string;
  detail?: string;
  expected?: string;
  received?: string;
}

export function TestRunResult({ title, checks }: { title: string; checks: CheckResult[] }) {
  const failures = checks.filter((check) => check.state === "failed");
  const [open, setOpen] = useState(failures.length > 0);
  const [all, setAll] = useState(false);
  const counts = Object.entries(
    checks.reduce<Record<string, number>>((result, check) => {
      result[check.state] = (result[check.state] ?? 0) + 1;
      return result;
    }, {})
  );
  const details = all ? checks : failures;
  return (
    <section
      aria-label={title}
      className="space-y-2 rounded-md border border-border bg-card p-2 animate-in fade-in-0 slide-in-from-bottom-2 duration-300 motion-reduce:animate-none"
    >
      <button
        aria-expanded={open}
        className="flex min-h-6 w-full items-center gap-1.5 text-left text-xs"
        onClick={() => setOpen(!open)}
        type="button"
      >
        <Icon.chevronDown
          className={cn(
            "size-3 text-muted-foreground transition-transform duration-150 motion-reduce:transition-none",
            !open && "-rotate-90"
          )}
        />
        <span className="min-w-0 flex-1 truncate">{title}</span>
        <span className="flex flex-wrap gap-2 tabular-nums">
          {counts.map(([state, count]) => (
            <span
              className={state === "failed" ? "text-destructive" : "text-muted-foreground"}
              key={state}
            >
              {count} {state.replaceAll("_", " ")}
            </span>
          ))}
        </span>
        {!checks.length && <span className="text-muted-foreground">Not run</span>}
      </button>
      {open && (
        <div className="space-y-2.5">
          <ul className="space-y-2.5">
            {details.map((check) => (
              <li className="space-y-1.5" key={check.id}>
                <div className="flex items-start gap-2 px-1 text-xs">
                  <span className="flex-1">{check.name}</span>
                  <span className="text-muted-foreground">{check.state.replaceAll("_", " ")}</span>
                </div>
                {check.detail && (
                  <pre className="overflow-auto whitespace-pre-wrap break-words rounded-sm bg-background px-2.5 py-1 text-xs leading-4 text-muted-foreground">
                    {check.detail}
                  </pre>
                )}
                {check.expected != null && check.received != null && (
                  <div className="overflow-hidden rounded-sm text-xs">
                    <div className="bg-success/10 px-2.5 py-1">
                      <p className="text-success">Expected</p>
                      <pre className="whitespace-pre-wrap break-words">{check.expected}</pre>
                    </div>
                    <div className="bg-destructive/10 px-2.5 py-1">
                      <p className="text-destructive">Received</p>
                      <pre className="whitespace-pre-wrap break-words">{check.received}</pre>
                    </div>
                  </div>
                )}
              </li>
            ))}
          </ul>
          {checks.length > failures.length && (
            <Button className="w-full" onClick={() => setAll(!all)} size="xs" variant="ghost">
              {all ? "Show failures" : `Show all ${checks.length} checks`}
            </Button>
          )}
        </div>
      )}
    </section>
  );
}
