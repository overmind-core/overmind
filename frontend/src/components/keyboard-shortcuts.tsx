import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { Kbd } from "@/components/ui/kbd";
import { isCommand, isTypingTarget, navigationKeys } from "@/lib/keyboard-shortcuts";

export function KeyboardShortcuts({
  pages,
  onNavigate,
}: {
  pages: { to: string; label: string }[];
  onNavigate: (to: string) => void;
}) {
  const [hints, setHints] = useState<{ label: string; x: number; y: number }[]>([]);
  const latest = useRef({ onNavigate, pages });
  latest.current = { onNavigate, pages };
  useEffect(() => {
    const hide = () => {
      setHints([]);
    };
    const show = () => {
      setHints(
        Array.from(document.querySelectorAll<HTMLElement>("[data-shortcut]")).flatMap((el) => {
          const rect = el.getBoundingClientRect();
          if (
            !rect.width ||
            !rect.height ||
            rect.bottom < 0 ||
            rect.top >= innerHeight ||
            el.closest('[hidden], [inert], [aria-hidden="true"]')
          )
            return [];
          return [
            {
              label: el.dataset.shortcut!,
              x: Math.max(4, Math.min(innerWidth - 60, rect.right - 42)),
              y: Math.max(4, rect.top + 4),
            },
          ];
        })
      );
    };
    const keydown = (event: KeyboardEvent) => {
      const modifier = /Mac|iPhone|iPad/.test(navigator.platform) ? "Meta" : "Control";
      if (event.key === modifier && !event.repeat && !event.isComposing) {
        show();
        return;
      }
      if (event.key === "Escape") hide();
      if (isTypingTarget(event.target)) return;
      if (document.querySelector('[role="dialog"], [role="alertdialog"], [role="menu"]')) return;
      const page = latest.current.pages.find((page) => {
        const key = navigationKeys[page.to];
        return key && isCommand(event, key);
      });
      if (page) {
        event.preventDefault();
        hide();
        latest.current.onNavigate(page.to);
      }
    };
    window.addEventListener("keydown", keydown, true);
    const keyup = (event: KeyboardEvent) => {
      if (!event.metaKey && !event.ctrlKey) hide();
    };
    window.addEventListener("keyup", keyup);
    window.addEventListener("scroll", hide, true);
    window.addEventListener("resize", hide);
    document.addEventListener("visibilitychange", hide);
    window.addEventListener("pointerdown", hide);
    window.addEventListener("blur", hide);

    return () => {
      window.removeEventListener("keydown", keydown, true);
      window.removeEventListener("pointerdown", hide);
      window.removeEventListener("blur", hide);
      window.removeEventListener("keyup", keyup);
      window.removeEventListener("scroll", hide, true);
      window.removeEventListener("resize", hide);
      document.removeEventListener("visibilitychange", hide);
    };
  }, []);
  return hints.length
    ? createPortal(
        <div aria-label="Keyboard shortcuts" className="pointer-events-none fixed inset-0 z-[100]">
          {hints.map((hint, index) => (
            <Kbd
              className="fixed animate-in fade-in duration-150 motion-reduce:animate-none"
              key={`${hint.label}:${index}`}
              style={{ left: hint.x, top: hint.y }}
            >
              {hint.label}
            </Kbd>
          ))}
        </div>,
        document.body
      )
    : null;
}
