import { type Ref, useRef, useState } from "react";

import { cn } from "@/lib/utils";

export function ResizeHandle({
  axis = "x",
  reverse = false,
  className,
  controls,
  label,
  getDragSize,
  min,
  max,
  value,
  onResize,
  onResizingChange,
  onReset,
  ref,
  step = 16,
}: {
  axis?: "x" | "y";
  reverse?: boolean;
  className?: string;
  controls?: string;
  label: string;
  getDragSize?: () => number;
  min: number;
  max: number;
  value: number;
  onResize: (value: number) => void;
  onResizingChange?: (resizing: boolean) => void;
  onReset: () => void;
  ref?: Ref<HTMLDivElement>;
  step?: number;
}) {
  const drag = useRef<{ id: number; start: number; value: number } | null>(null);
  const [dragging, setDragging] = useState(false);
  const resize = (next: number) => onResize(Math.min(max, Math.max(min, Math.round(next))));

  return (
    <div
      aria-controls={controls}
      aria-label={label}
      aria-orientation={axis === "x" ? "vertical" : "horizontal"}
      aria-valuemax={max}
      aria-valuemin={min}
      aria-valuenow={value}
      aria-valuetext={`${value} pixels`}
      className={cn("resize-handle", className)}
      data-dragging={dragging}
      onDoubleClick={onReset}
      onKeyDown={(event) => {
        const delta = step * (event.shiftKey ? 3 : 1) * (reverse ? -1 : 1);
        const next =
          event.key === (axis === "x" ? "ArrowRight" : "ArrowDown")
            ? value + delta
            : event.key === (axis === "x" ? "ArrowLeft" : "ArrowUp")
              ? value - delta
              : event.key === "Home"
                ? min
                : event.key === "End"
                  ? max
                  : undefined;
        if (next === undefined) return;
        event.preventDefault();
        event.stopPropagation();
        resize(next);
      }}
      onLostPointerCapture={(event) => {
        if (event.pointerId !== drag.current?.id) return;
        drag.current = null;
        setDragging(false);
        onResizingChange?.(false);
      }}
      onPointerDown={(event) => {
        if (!event.isPrimary || event.button !== 0) return;
        event.preventDefault();
        event.currentTarget.focus();
        event.currentTarget.setPointerCapture(event.pointerId);
        drag.current = {
          id: event.pointerId,
          start: axis === "x" ? event.clientX : event.clientY,
          value: getDragSize?.() ?? value,
        };
        setDragging(true);
        onResizingChange?.(true);
      }}
      onPointerMove={(event) => {
        const start = drag.current;
        if (!start || event.pointerId !== start.id) return;
        resize(
          start.value +
            ((axis === "x" ? event.clientX : event.clientY) - start.start) * (reverse ? -1 : 1)
        );
      }}
      ref={ref}
      role="separator"
      tabIndex={0}
    >
      <span aria-hidden className="resize-handle-grip" />
    </div>
  );
}
