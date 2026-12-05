import { createContext, type ReactNode, useContext } from "react";
import { createPortal } from "react-dom";

export const WorkspaceChatPanelContext = createContext<HTMLDivElement | null>(null);

/** Renders a page's conversation into the shell's chat sidebar. */
export function WorkspaceChatPanel({ children }: { children: ReactNode }) {
  const host = useContext(WorkspaceChatPanelContext);
  return host ? createPortal(children, host) : null;
}
