import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";

const labels = {
  disconnected: "Connection lost",
  error: "Response interrupted",
  length: "Reached the length limit",
  stopped: "Response stopped",
};

export function InterruptedReply({
  reason = "stopped",
  text,
  className,
  onContinue,
}: {
  reason?: keyof typeof labels;
  text?: string;
  className?: string;
  onContinue?: () => void | Promise<void>;
}) {
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState<string>();
  const running = useRef(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const resume = async () => {
    if (!onContinue || running.current) return;
    running.current = true;
    setPending(true);
    setFailure(undefined);
    try {
      await onContinue();
    } catch (error) {
      if (mounted.current)
        setFailure(
          (error instanceof Error ? error.message : String(error)) || "Could not continue."
        );
    } finally {
      running.current = false;
      if (mounted.current) setPending(false);
    }
  };
  return (
    <div
      aria-busy={pending || undefined}
      className={cn("min-w-0 space-y-2 text-xs", className)}
      data-reason={reason}
      data-slot="interrupted-reply"
    >
      {text && <p className="whitespace-pre-wrap break-words text-sm">{text}</p>}
      <div className="flex items-center gap-3">
        <output aria-live="polite" className="flex items-center gap-2 text-muted-foreground">
          <Icon.warning aria-hidden className="size-3.5" />
          {failure ? "Could not continue" : labels[reason]}
        </output>
        {onContinue && (
          <Button disabled={pending} onClick={resume} size="xs" variant="secondary">
            {pending && <Spinner size="sm" />}
            {pending ? "Continuing" : "Continue"}
          </Button>
        )}
      </div>
      {failure && (
        <p className="whitespace-pre-wrap break-words text-error" role="alert">
          {failure}
        </p>
      )}
    </div>
  );
}
