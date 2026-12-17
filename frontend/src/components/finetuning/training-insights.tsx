import { useState } from "react";

import { useReducedMotion } from "motion/react";

import { ThinkingEye } from "@/components/ai-components/thinking-state";
import { Button } from "@/components/ui/button";
import { ButtonGroup } from "@/components/ui/button-group";
import { Card } from "@/components/ui/card";
import { TrainingQuality } from "./training-quality";
import { TrainingSupervision } from "./training-supervision";

export function TrainingInsights(props: {
  jobId: string;
  status: string;
  terminal: boolean;
  objective?: string;
}) {
  const [view, setView] = useState("summary");
  const reduceMotion = useReducedMotion();
  const runActive = [
    "preprocessing",
    "queued",
    "preparing",
    "submission_unknown",
    "running",
  ].includes(props.status);

  return (
    <Card className="flex h-full min-w-0 flex-col p-4">
      <div className="flex min-w-0 items-center justify-between gap-3">
        <h3 className="text-sm">Training performance</h3>
        <ButtonGroup aria-label="Training insights" className="shrink-0">
          <Button
            aria-pressed={view === "summary"}
            className={view === "summary" ? "bg-control-hover" : "text-muted-foreground"}
            onClick={() => setView("summary")}
            size="xs"
            type="button"
            variant="secondary"
          >
            Summary
          </Button>
          <Button
            aria-pressed={view === "activity"}
            className={view === "activity" ? "bg-control-hover" : "text-muted-foreground"}
            onClick={() => setView("activity")}
            size="xs"
            type="button"
            variant="secondary"
          >
            <ThinkingEye blinking={runActive && !reduceMotion} />
            Agent activity
          </Button>
        </ButtonGroup>
      </div>
      <div className="relative mt-3 min-h-0 flex-1">
        <div aria-hidden={view !== "summary"} className={view === "summary" ? "" : "invisible"}>
          <TrainingQuality {...props} />
        </div>
        {view === "activity" && (
          <div className="absolute inset-0 overflow-x-hidden overflow-y-auto bg-card">
            <TrainingSupervision {...props} />
          </div>
        )}
      </div>
    </Card>
  );
}
