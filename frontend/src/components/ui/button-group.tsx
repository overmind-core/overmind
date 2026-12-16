import type * as React from "react";

import { cn } from "@/lib/utils";

export function ButtonGroup({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      className={cn(
        "inline-flex w-fit items-center rounded-sm border border-border bg-card [&>[data-slot=button]]:rounded-none [&>[data-slot=button]]:border-0 [&>[data-slot=button]:first-child]:rounded-l-sm [&>[data-slot=button]:last-child]:rounded-r-sm [&>[data-slot=button]+[data-slot=button]]:border-l [&>[data-slot=button]+[data-slot=button]]:border-border/70",
        className
      )}
      data-slot="button-group"
      role="group"
      {...props}
    />
  );
}
