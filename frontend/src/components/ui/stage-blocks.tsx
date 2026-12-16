import { useEffect, useRef, useState } from "react";

import { cn } from "@/lib/utils";

function BlockTrack({
  completed,
  label,
  valueMax,
  valueNow,
  valueText,
  className,
  complete = false,
}: {
  completed: number;
  label: string;
  valueMax: number;
  valueNow?: number;
  valueText?: string;
  className?: string;
  complete?: boolean;
}) {
  const track = useRef<HTMLDivElement>(null);
  const [blockCount, setBlockCount] = useState(16);
  useEffect(() => {
    const element = track.current;
    if (!element || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) => {
      setBlockCount(Math.max(1, Math.floor((entry.contentRect.width + 3) / 15)));
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const filled = Math.floor(Math.max(0, Math.min(1, completed)) * blockCount);
  return (
    <div
      aria-label={label}
      aria-valuemax={valueMax}
      aria-valuemin={0}
      aria-valuenow={valueNow}
      aria-valuetext={valueText}
      className={cn("flex h-3 min-w-0 w-full gap-[3px]", className)}
      ref={track}
      role="progressbar"
    >
      {Array.from({ length: blockCount }, (_, index) => (
        <span
          aria-hidden="true"
          className={cn(
            "min-w-0 flex-1",
            index < filled
              ? complete
                ? "bg-success"
                : "bg-primary"
              : "border border-muted-foreground/60"
          )}
          key={index}
        />
      ))}
    </div>
  );
}

export function StageBlocks({
  current,
  total,
  label,
  className,
  valueText,
  active = false,
  fraction = null,
}: {
  current: number;
  total: number;
  label: string;
  className?: string;
  valueText?: string;
  active?: boolean;
  fraction?: number | null;
}) {
  const reached = Math.max(0, Math.min(total - 1, current - 1));
  const denominator = active ? total : Math.max(1, total - 1);
  const completed = (reached + (active ? (fraction ?? 0) : 0)) / denominator;
  return (
    <BlockTrack
      className={className}
      completed={completed}
      label={label}
      valueMax={denominator}
      valueNow={active ? reached + (fraction ?? 0) : reached}
      valueText={valueText ?? `Stage ${current} of ${total}`}
    />
  );
}

export function BlockProgress({
  label,
  percent,
  complete = false,
}: {
  label: string;
  percent: number | null;
  complete?: boolean;
}) {
  const value = percent == null ? null : Math.max(0, Math.min(100, percent));
  return (
    <BlockTrack
      complete={complete}
      completed={(value ?? 0) / 100}
      label={label}
      valueMax={100}
      valueNow={value ?? undefined}
    />
  );
}
