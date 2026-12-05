import { useState } from "react";

import { Card } from "@/components/ui/card";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import type { WorkshopDatasetActivity } from "@/openapi";

export function WorkshopHandoff({ activity }: { activity: WorkshopDatasetActivity }) {
  const [open, setOpen] = useState(true);
  const done = activity.state === "completed";
  const running = ["queued", "preparing", "running"].includes(activity.state);
  const label = done
    ? "Completed"
    : running
      ? "Working"
      : activity.state === "blocked"
        ? "Blocked"
        : activity.state === "failed"
          ? "Failed"
          : "Stopped";
  return (
    <Collapsible
      aria-label={`Data Workshop, ${label.toLowerCase()}`}
      asChild
      onOpenChange={setOpen}
      open={open}
    >
      <Card className="min-w-0 p-2 text-xs">
        <CollapsibleTrigger className="group flex min-h-7 w-full min-w-0 items-center gap-2 rounded-md py-0 pr-1.5 pl-1 text-left transition-colors hover:bg-accent focus-visible:outline-2 focus-visible:outline-ring">
          {running ? (
            <Spinner size="sm" />
          ) : done ? (
            <Icon.success aria-hidden className="size-3.5 shrink-0 text-success" />
          ) : (
            <Icon.warning aria-hidden className="size-3.5 shrink-0 text-warning" />
          )}
          <span className="shrink-0 font-medium">Data Workshop agent</span>
          <span className="min-w-0 flex-1 truncate text-muted-foreground">{activity.name}</span>
          <span className="sr-only">{label}</span>
          <Icon.chevronDown
            aria-hidden
            className="size-3 shrink-0 -rotate-90 text-muted-foreground transition-transform group-data-[state=open]:rotate-0 motion-reduce:transition-none"
          />
        </CollapsibleTrigger>
        <CollapsibleContent className="pt-1 pb-2 pl-6">
          <ul className="space-y-1.5">
            {(activity.actions ?? []).map((action) => (
              <li className="flex items-start gap-2 leading-5" key={action.id}>
                <span
                  className={cn(
                    "min-w-0 flex-1 break-words",
                    action.status === "failed" ? "text-destructive" : "text-muted-foreground"
                  )}
                >
                  {action.text}
                </span>
                {["running", "preparing"].includes(action.status) && running && (
                  <Spinner className="mt-1 shrink-0" size="sm" />
                )}
              </li>
            ))}
          </ul>
          <p
            aria-live="polite"
            className={cn("mt-1.5 leading-5", done ? "text-success" : "text-muted-foreground")}
          >
            {done
              ? "Results returned to experiment chat"
              : running
                ? "Working in Data Workshop"
                : label}
          </p>
        </CollapsibleContent>
      </Card>
    </Collapsible>
  );
}
