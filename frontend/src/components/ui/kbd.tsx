import type { ComponentProps } from "react";

import { cn } from "@/lib/utils";

export function Kbd({ className, ...props }: ComponentProps<"kbd">) {
  return (
    <kbd
      className={cn(
        "inline-flex h-4 min-w-4 items-center justify-center rounded-sm border border-border/70 bg-muted px-0.5 font-mono text-xs text-muted-foreground",
        className
      )}
      {...props}
    />
  );
}
