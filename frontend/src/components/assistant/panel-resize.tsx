import { useRef } from "react";

import { ResizeHandle } from "@/components/ui/resize-handle";

export const PANEL_WIDTH = { default: 416, max: 800, min: 320 };

export function PanelResize({
  panelId,
  width,
  onDrag,
  onCommit,
}: {
  panelId: string;
  width: number;
  onDrag: (width: number | null) => void;
  onCommit: (width: number) => void;
}) {
  const dragged = useRef<number | null>(null);
  return (
    <ResizeHandle
      className="resize-handle-edge"
      controls={panelId}
      label="Resize conversation"
      max={PANEL_WIDTH.max}
      min={PANEL_WIDTH.min}
      onReset={() => onCommit(PANEL_WIDTH.default)}
      onResize={(next) => {
        if (dragged.current === null) onCommit(next);
        else {
          dragged.current = next;
          onDrag(next);
        }
      }}
      onResizingChange={(resizing) => {
        if (resizing) {
          dragged.current = width;
          onDrag(width);
        } else if (dragged.current !== null) {
          onCommit(dragged.current);
          dragged.current = null;
          onDrag(null);
        }
      }}
      value={width}
    />
  );
}
