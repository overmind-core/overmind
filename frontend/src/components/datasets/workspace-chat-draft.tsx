import { createContext, useContext } from "react";

export const WorkspaceChatDraft = createContext<((text: string) => void) | undefined>(undefined);
export const useWorkspaceChatDraft = () => useContext(WorkspaceChatDraft);

export function appendChatDraft(current: string, addition: string, maxLength: number) {
  const combined = current.trim() ? `${current.trimEnd()}\n\n${addition}` : addition;
  return combined.length <= maxLength ? combined : null;
}
