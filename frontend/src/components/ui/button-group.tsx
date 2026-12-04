import type * as React from "react";

import { cn } from "@/lib/utils";

export function ButtonGroup({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      className={cn(
        "inline-flex w-fit items-center rounded-sm border border-border bg-card [&>button]:rounded-none [&>button]:border-0 [&>button:first-child]:rounded-l-sm [&>button:last-child]:rounded-r-sm [&>button+button]:border-l [&>button+button]:border-border/70",
        className
      )}
      data-slot="button-group"
      role="group"
      {...props}
    />
  );
}
