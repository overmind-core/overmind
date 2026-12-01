import type { KeyboardEvent, PointerEvent } from "react";

import { cn } from "@/lib/utils";

/** A horizontal grip that sets a height: drag, arrow keys (Shift for 3×), Home/End, double-click resets. */
export function ResizeHandle({
  className,
  controls,
  label,
  max,
  min,
  onChange,
  onReset,
  step = 32,
  value,
}: {
  className?: string;
  controls?: string;
  label: string;
  max: number;
  min: number;
  onChange: (value: number) => void;
  onReset: () => void;
  step?: number;
  value: number;
}) {
  const clamp = (next: number) => Math.min(max, Math.max(min, Math.round(next)));
  const onKeyDown = (event: KeyboardEvent) => {
    const by = event.shiftKey ? step * 3 : step;
    const next = { ArrowDown: value + by, ArrowUp: value - by, End: max, Home: min }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    onChange(clamp(next));
  };
  const onPointerDown = (event: PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    const handle = event.currentTarget;
    const from = event.clientY;
    handle.setPointerCapture(event.pointerId);
    const move = (e: globalThis.PointerEvent) => onChange(clamp(value + e.clientY - from));
    const stop = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", stop);
      handle.removeEventListener("pointercancel", stop);
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", stop);
    handle.addEventListener("pointercancel", stop);
  };
  return (
    // biome-ignore lint/a11y/useSemanticElements: a focusable separator has no native element
    <div
      aria-controls={controls}
      aria-label={label}
      aria-orientation="horizontal"
      aria-valuemax={max}
      aria-valuemin={min}
      aria-valuenow={value}
      className={cn(
        "group flex h-3 cursor-row-resize touch-none items-center justify-center outline-none focus-visible:ring-2 focus-visible:ring-ring",
        className
      )}
      onDoubleClick={onReset}
      onKeyDown={onKeyDown}
      onPointerDown={onPointerDown}
      role="separator"
      tabIndex={0}
    >
      <span className="h-1 w-8 rounded-full bg-border transition-colors group-hover:bg-muted-foreground group-focus-visible:bg-ring" />
    </div>
  );
}
