import { useEffect, useState } from "react";

import { Link } from "@tanstack/react-router";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { Icon } from "@/components/ui/icons";
import styles from "./whats-new-dialog.module.css";

const changes = [
  {
    description: "See the event and the trace behind it.",
    title: "Signals show what needs attention",
    to: "/telemetry/signals",
  },
  {
    description: "Create an agent for work that starts from a signal.",
    title: "Agents investigate and act",
    to: "/bots/new",
  },
] as const;

const previewSteps = [
  {
    agent: "Signal analyst",
    detail: "Collecting signals",
    icon: "observability",
    result: "Signals collected",
  },
  {
    agent: "Failure investigator",
    detail: "Investigating failures",
    icon: "search",
    result: "Failure patterns identified",
  },
  {
    agent: "Model evaluator",
    detail: "Benchmarking model",
    icon: "eval",
    result: "Baseline comparison complete",
  },
] as const;

export function WhatsNewDialog({
  open,
  onOpenChange,
  projectId,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  projectId: string;
}) {
  const reduceMotion = useReducedMotion();
  const [stage, setStage] = useState(0);
  useEffect(() => {
    if (!open) return;
    if (reduceMotion) {
      setStage(3);
      return;
    }
    setStage(0);
    let currentStage = 0;
    let timer: number;
    const advance = () => {
      timer = window.setTimeout(
        () => {
          currentStage = (currentStage + 1) % 4;
          setStage(currentStage);
          advance();
        },
        currentStage === 3 ? 2400 : currentStage === 0 ? 1400 : 1500
      );
    };
    advance();
    return () => {
      window.clearTimeout(timer);
    };
  }, [open, reduceMotion]);

  return (
    <Dialog onOpenChange={onOpenChange} open={open}>
      <DialogContent
        className="gap-0 bg-card p-2"
        overlayClassName={styles.overlay}
        showCloseButton={false}
        style={{
          boxShadow: "0 8px 24px -6px rgba(0, 0, 0, 0.6)",
          maxWidth: "calc(100vw - 2rem)",
          width: 360,
        }}
      >
        <div
          aria-hidden="true"
          className={`flex w-full shrink-0 flex-col justify-center gap-2 overflow-hidden rounded-md border border-border/60 p-4 ${styles.grain}`}
          inert
          style={{ aspectRatio: "16 / 10" }}
        >
          <AnimatePresence initial={false}>
            {previewSteps.slice(0, stage + 1).map((step, index) => {
              const complete = stage > index;
              const active = stage === index;
              return (
                <motion.div
                  animate={{ filter: "blur(0px)", opacity: 1, y: 0 }}
                  className="relative flex min-h-12 items-center gap-2 rounded-md border border-border bg-card/95 px-3 py-2 text-card-foreground"
                  exit={{ filter: "blur(4px)", opacity: 0, y: -8 }}
                  initial={{ filter: "blur(4px)", opacity: 0, y: 8 }}
                  key={step.agent}
                  transition={{ duration: reduceMotion ? 0 : 0.3 }}
                >
                  <span className="flex size-7 shrink-0 items-center justify-center rounded-md bg-muted">
                    <AnimatePresence initial={false} mode="wait">
                      <motion.span
                        animate={{ filter: "blur(0px)", opacity: 1, scale: 1 }}
                        className="flex items-center justify-center"
                        initial={{ filter: "blur(3px)", opacity: 0, scale: 0.6 }}
                        key={complete ? "complete" : "step"}
                        transition={{ duration: reduceMotion ? 0 : 0.25 }}
                      >
                        {complete ? (
                          <Icon.success className="size-4 text-success" />
                        ) : (
                          <AgentIdentityIcon
                            className="size-4 text-muted-foreground"
                            name={step.icon}
                          />
                        )}
                      </motion.span>
                    </AnimatePresence>
                  </span>
                  <span className="flex min-w-0 flex-1 flex-col text-left">
                    <span className="truncate text-xs font-medium">{step.agent}</span>
                    <span className="truncate text-xs text-muted-foreground">
                      {complete ? step.result : step.detail}
                    </span>
                  </span>
                  <span className="flex size-7 shrink-0 items-center justify-center">
                    {active && (
                      <span className="size-1.5 animate-pulse rounded-sm bg-primary motion-reduce:animate-none" />
                    )}
                  </span>
                </motion.div>
              );
            })}
          </AnimatePresence>
        </div>
        <div className="flex flex-col gap-4 p-3">
          <div className="flex flex-col gap-3">
            <div className="flex min-h-8 items-center gap-2">
              <span className="flex size-6 shrink-0 items-center justify-center rounded-md bg-primary/10">
                <img alt="" className="size-4" src="/exclamation-square-filled.svg" />
              </span>
              <span className={`flex-1 font-medium ${styles.eyebrow}`}>What&apos;s new</span>
              <span className="text-xs text-muted-foreground">December 2026</span>
              <Button
                aria-label="Close What’s new"
                onClick={() => onOpenChange(false)}
                size="icon-xs"
                variant="ghost"
              >
                <Icon.close />
              </Button>
            </div>
            <div className="space-y-1">
              <DialogTitle className={styles.title}>Agents and signals</DialogTitle>
              <DialogDescription className={`${styles.description} leading-5`}>
                Signals surface what needs attention. Agents investigate and act on it.
              </DialogDescription>
            </div>
          </div>
          <ul className="-my-1.5 space-y-0">
            {changes.map((change) => (
              <li className="flex" key={change.title}>
                <Link
                  className="-mx-2 flex min-w-0 flex-1 items-start gap-2 rounded-md px-2 py-1.5 text-foreground transition-colors hover:bg-foreground/5 focus-visible:ring-2 focus-visible:ring-ring/60"
                  onClick={() => onOpenChange(false)}
                  search={{ projectId }}
                  to={change.to}
                >
                  <span
                    aria-hidden="true"
                    className="flex h-[18px] w-4 shrink-0 items-center justify-center text-primary"
                  >
                    <span className={`size-1.5 bg-current ${styles.dot}`} />
                  </span>
                  <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span className={`${styles.itemTitle} font-medium`}>{change.title}</span>
                    <span className="text-xs leading-4 text-muted-foreground">
                      {change.description}
                    </span>
                  </span>
                  <Icon.chevronRight
                    aria-hidden="true"
                    className="mt-0.5 size-3.5 shrink-0 text-muted-foreground"
                  />
                </Link>
              </li>
            ))}
          </ul>
        </div>
      </DialogContent>
    </Dialog>
  );
}
