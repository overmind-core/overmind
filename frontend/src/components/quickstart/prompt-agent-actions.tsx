import { useSyncExternalStore } from "react";

import { toast } from "sonner";

import { CodingAgentIcon } from "@/components/coding-agent-icon";
import { Button } from "@/components/ui/button";
import { ButtonGroup } from "@/components/ui/button-group";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Icon } from "@/components/ui/icons";
import { writeClipboardText } from "@/lib/clipboard";
import { isMobileBrowser } from "@/lib/platform";
import { localStore } from "@/lib/storage";
import { cn } from "@/lib/utils";

// OpenCode's desktop link needs a local directory, which the Console does not know.
const agents: { id: string; label: string; url?: string }[] = [
  { id: "claude", label: "Claude Code", url: "claude://code/new?q=" },
  { id: "codex", label: "Codex", url: "codex://new?prompt=" },
  { id: "cursor", label: "Cursor", url: "cursor://anysphere.cursor-deeplink/prompt?text=" },
  { id: "opencode", label: "OpenCode" },
];

// Cursor refuses a longer deeplink and Claude Desktop cuts the prompt; copy carries all of it.
const MAX_LINK_LENGTH = 10_000;
const preferenceKey = "preferred-coding-agent";
const preferenceEvent = "coding-agent-preference";

function readPreference() {
  const value = localStore.get(preferenceKey);
  return agents.some((agent) => agent.id === value) ? value : null;
}

function subscribePreference(listener: () => void) {
  const onStorage = (event: StorageEvent) => {
    if (event.key !== null && event.key !== preferenceKey) return;
    listener();
  };
  window.addEventListener("storage", onStorage);
  window.addEventListener(preferenceEvent, listener);
  return () => {
    window.removeEventListener("storage", onStorage);
    window.removeEventListener(preferenceEvent, listener);
  };
}

function chooseAgent(value: string) {
  if (!localStore.set(preferenceKey, value)) {
    toast.error("Couldn't save the coding-agent preference.");
  }
  window.dispatchEvent(new Event(preferenceEvent));
}

export function useCodingAgentPreference(defaultAgent?: string | null) {
  return useSyncExternalStore(subscribePreference, readPreference, () => null) ?? defaultAgent;
}

export function codingAgentLabel(id: string) {
  return agents.find((agent) => agent.id === id)?.label ?? "Coding agent";
}

export function PromptAgentActions({
  prompt,
  defaultAgent,
  inverted = false,
  quiet = false,
  onCopied,
  onCopyFailed,
  onOpenClicked,
}: {
  prompt: string;
  defaultAgent?: string | null;
  inverted?: boolean;
  /** Outlined, for a page where copying the prompt is a secondary action. */
  quiet?: boolean;
  onCopied?: () => void;
  onCopyFailed?: () => void;
  onOpenClicked?: (agent: string) => void;
}) {
  const selectedAgent = useCodingAgentPreference(defaultAgent);
  const agent = agents.find((option) => option.id === selectedAgent);
  // Agent links open desktop apps, so a phone can only copy.
  const mobile = isMobileBrowser();
  const href = !mobile && agent?.url ? agent.url + encodeURIComponent(prompt) : undefined;
  const url = href && href.length <= MAX_LINK_LENGTH ? href : undefined;
  const colors = inverted
    ? "bg-primary-foreground text-primary hover:bg-primary-foreground/90"
    : "";
  const divider = quiet
    ? "border-l-border/70"
    : inverted
      ? "border-l-primary/40"
      : "border-l-primary-foreground/40";
  const variant = quiet ? "ghost" : undefined;
  const Group = quiet ? ButtonGroup : "div";

  async function copyPrompt() {
    try {
      await writeClipboardText(prompt);
      toast.success("Prompt copied");
      onCopied?.();
    } catch {
      toast.error("Couldn't copy the prompt. Try again.");
      onCopyFailed?.();
    }
  }

  return (
    <Group aria-label="Coding agent actions" className="inline-flex shrink-0" role="group">
      {url && agent ? (
        <>
          <Button
            aria-label="Copy prompt"
            className={cn("rounded-r-none", colors)}
            onClick={() => void copyPrompt()}
            size="icon-sm"
            variant={variant}
          >
            <Icon.copy />
          </Button>
          <Button
            asChild
            className={cn("rounded-none", divider, colors)}
            size="sm"
            variant={variant}
          >
            <a
              aria-label={`Open in ${agent.label}`}
              href={url}
              onClick={() => onOpenClicked?.(agent.id)}
            >
              <CodingAgentIcon kind={agent.id} />
              Open in {agent.label}
            </a>
          </Button>
        </>
      ) : (
        <Button
          className={cn(!mobile && "rounded-r-none", colors)}
          onClick={() => void copyPrompt()}
          size="sm"
          variant={variant}
        >
          <Icon.copy />
          Copy prompt
        </Button>
      )}
      {!mobile && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              aria-label="Choose coding agent"
              className={cn("rounded-l-none", divider, colors)}
              size="icon-sm"
              variant={variant}
            >
              <Icon.chevronDown />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            {agents.map((option) => (
              <DropdownMenuItem
                aria-label={option.label}
                key={option.id}
                onSelect={() => chooseAgent(option.id)}
              >
                <CodingAgentIcon kind={option.id} />
                {option.label}
                {agent?.id === option.id && <Icon.success className="ml-auto" />}
              </DropdownMenuItem>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </Group>
  );
}
