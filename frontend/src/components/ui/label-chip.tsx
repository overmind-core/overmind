import type { ComponentProps } from "react";

import { badgeVariants } from "@/components/ui/badge";
import { cn } from "@/lib/utils";

export function LabelChip({
  compact = false,
  className,
  ...props
}: ComponentProps<"span"> & { compact?: boolean }) {
  return (
    <span
      {...props}
      className={cn(
        badgeVariants({ variant: "outline" }),
        "inline-flex min-w-0 max-w-full items-center gap-1.5 overflow-hidden border-border bg-wash-raised px-1.5 py-0.5 text-xs font-medium text-foreground",
        compact ? "h-6" : "h-7",
        className
      )}
    />
  );
}
