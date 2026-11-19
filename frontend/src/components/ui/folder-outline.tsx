import { useEffect, useRef, useState } from "react";

/** One continuous outline keeps the tab seam clean on translucent surfaces. */
export function FolderOutline() {
  const ref = useRef<SVGSVGElement>(null);
  const [size, setSize] = useState({ height: 160, width: 320 });
  useEffect(() => {
    const parent = ref.current?.parentElement;
    if (!parent) return;
    const observer = new ResizeObserver(() => {
      setSize({ height: parent.offsetHeight, width: parent.offsetWidth });
    });
    observer.observe(parent);
    return () => observer.disconnect();
  }, []);
  const w = Math.max(100, size.width) - 1;
  const h = Math.max(60, size.height) - 1;
  const tab = Math.min(w - 40, 300);
  return (
    <svg aria-hidden="true" className="folder-outline" height="100%" ref={ref} width="100%">
      <path
        d={`M 13 1 H ${tab - 12} Q ${tab} 1 ${tab} 13 V 16 Q ${tab} 28 ${tab + 12} 28 H ${w - 12} Q ${w} 28 ${w} 40 V ${h - 12} Q ${w} ${h} ${w - 12} ${h} H 13 Q 1 ${h} 1 ${h - 12} V 13 Q 1 1 13 1 Z`}
      />
    </svg>
  );
}
