import { Icon as AppIcon } from "@/components/ui/icons";
import { cn } from "@/lib/utils";
import { ComponentIcon } from "./component-icon";

const REASONS = {
  error: { icon: AppIcon.warning, label: "Response interrupted" },
  stopped: { icon: AppIcon.stop, label: "Response stopped" },
};

/** Why a reply ended before it was complete. */
export const InterruptedReply = ({
  reason,
  className,
}: {
  reason: keyof typeof REASONS;
  className?: string;
}) => (
  <output
    aria-live="polite"
    className={cn(
      "flex h-6 min-w-0 items-center gap-1.5 text-xs leading-4 text-muted-foreground",
      className
    )}
  >
    <ComponentIcon
      aria-hidden="true"
      className="size-3.5 flex-none"
      icon={REASONS[reason].icon}
      strokeWidth={2}
    />
    <span className="truncate">{REASONS[reason].label}</span>
  </output>
);
