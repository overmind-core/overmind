import { useEffect, useState } from "react";

import { useReducedMotion } from "motion/react";

import { ThinkingEye } from "@/components/ai-components/thinking-state";
import { CodingAgentIcon } from "@/components/coding-agent-icon";
import {
  codingAgentLabel,
  useCodingAgentPreference,
} from "@/components/quickstart/prompt-agent-actions";
import { Icon } from "@/components/ui/icons";
import styles from "./primitives.module.css";

const calls = [
  { name: "list_projects", result: "Found your support-agent project." },
  { name: "get_project_overview", result: "Loaded capabilities, datasets and recent activity." },
];

export function CodingAgentDemo() {
  const agent = useCodingAgentPreference("codex") ?? "codex";
  const reducedMotion = useReducedMotion();
  const [stage, setStage] = useState(0);
  useEffect(() => {
    if (reducedMotion) {
      setStage(5);
      return;
    }
    const timers = [700, 1800, 3000, 4200, 5400].map((delay, index) =>
      window.setTimeout(() => setStage(index + 1), delay)
    );
    return () => timers.forEach(window.clearTimeout);
  }, [reducedMotion]);

  return (
    <div aria-label="Coding agent example preview" className={styles.demo} role="region">
      <div className={styles.demoViewport} inert>
        <div className={`${styles.demoCanvas} ${styles.terminal}`}>
          <header className="flex h-12 shrink-0 items-center gap-2 border-b border-border px-5 text-sm">
            <CodingAgentIcon kind={agent} />
            <span>{codingAgentLabel(agent)}</span>
            <span className="text-muted-foreground">/</span>
            <span className="truncate text-muted-foreground">support-agent</span>
          </header>
          <div className="min-h-0 flex-1 space-y-6 overflow-y-auto p-6">
            <div className="flex gap-3">
              <Icon.chevronRight className="mt-1 size-4 shrink-0 text-muted-foreground" />
              <p>Connect Overmind and show me this project.</p>
            </div>
            {stage >= 1 && (
              <div className={styles.reveal}>
                <p className="mb-4 text-muted-foreground">
                  I’ll check the projects available through Overmind.
                </p>
                <div className="space-y-5">
                  {calls.map(
                    (call, index) =>
                      stage >= index * 2 + 1 && (
                        <details className="group" key={call.name} open>
                          <summary className="flex cursor-pointer list-none items-center gap-2 text-sm">
                            <ThinkingEye blinking={!reducedMotion && stage === index * 2 + 1} />
                            <span className="min-w-0 truncate">overmind.{call.name}</span>
                            <Icon.chevronRight className="size-3 shrink-0 text-muted-foreground group-open:rotate-90" />
                          </summary>
                          <div className="ml-2 mt-2 border-l border-border pl-6 text-xs text-muted-foreground">
                            {stage >= index * 2 + 2 ? call.result : "Reading project context…"}
                          </div>
                        </details>
                      )
                  )}
                </div>
              </div>
            )}
            {stage >= 5 && (
              <div className={`${styles.reveal} space-y-3`}>
                <p>
                  I found your support agent. From here, I can inspect traces, prepare training data
                  and compare evaluations.
                </p>
                <p className="flex items-center gap-2 text-xs text-muted-foreground">
                  <Icon.success className="size-3" /> Project context loaded
                </p>
              </div>
            )}
          </div>
          <div
            aria-hidden="true"
            className="flex h-9 shrink-0 items-center gap-2 border-t border-border px-5 text-xs text-muted-foreground"
          >
            <Icon.folder className="size-3" /> ~/support-agent
            <span className="ml-auto">MCP · Overmind</span>
          </div>
        </div>
      </div>
    </div>
  );
}
