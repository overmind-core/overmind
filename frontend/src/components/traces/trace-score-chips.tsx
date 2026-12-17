import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { scoreTone, TONE_CHIP } from "@/lib/colors";
import { cn, scorePct } from "@/lib/utils";

const SCORE_CHIP =
  "chip-label inline-flex h-5 items-center whitespace-nowrap rounded-sm border px-1.5 text-xs font-medium";

type TraceExecutionScoreProps = {
  score: number | null;
  evaluations?: number;
  className?: string;
  tooltip?: string;
};

export function TraceExecutionScore({
  score,
  evaluations,
  className,
  tooltip = "Trace score",
}: TraceExecutionScoreProps) {
  if (score == null) return <span className="text-muted-foreground">—</span>;
  const pct = scorePct(score);
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            className={cn(SCORE_CHIP, TONE_CHIP[scoreTone(pct)], className)}
            onClick={(e) => e.stopPropagation()}
            onKeyDown={(e) => e.stopPropagation()}
          >
            {pct}%
          </span>
        </TooltipTrigger>
        <TooltipContent className="text-xs" side="top">
          {tooltip}
          {evaluations ? ` · ${evaluations} metric${evaluations === 1 ? "" : "s"}` : ""}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}
