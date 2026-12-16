import type { ReactNode } from "react";

import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";

export function ActorByline({
  name,
  icon,
  via,
  activity,
  live = false,
  className,
}: {
  name: string;
  icon?: string;
  via?: string;
  activity?: string;
  live?: boolean;
  className?: string;
}) {
  let mark: ReactNode = <Icon.agent aria-hidden className="size-3.5" />;
  if (live) mark = <Spinner size="sm" />;
  else if (icon) mark = <AgentIdentityIcon className="size-3.5" name={icon} />;

  return (
    <span className={cn("flex min-w-0 items-center gap-2", className)} data-slot="actor-byline">
      <span className="inline-flex size-6 shrink-0 items-center justify-center rounded-sm border border-border/60 bg-muted text-foreground">
        {mark}
      </span>
      <span className="min-w-0 truncate text-sm text-foreground">
        {name}
        {via && <span className="text-muted-foreground"> via {via}</span>}
      </span>
      {activity && (
        <span className="ml-auto min-w-0 truncate text-xs text-muted-foreground">{activity}</span>
      )}
    </span>
  );
}
