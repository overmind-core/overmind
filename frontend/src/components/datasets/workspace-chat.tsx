import {
  type CSSProperties,
  type ReactNode,
  type Ref,
  useEffect,
  useId,
  useImperativeHandle,
  useRef,
  useState,
} from "react";

import {
  type AssistantRuntime,
  AssistantRuntimeProvider,
  ComposerPrimitive,
  ThreadPrimitive,
} from "@assistant-ui/react";

import { PromptInput } from "@/components/ai-components/prompt-input";
import {
  WORKSHOP_PANEL_WIDTH,
  WorkshopPanelResize,
} from "@/components/datasets/workshop-panel-resize";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { errorMessage, notify } from "@/lib/notify";
import { appendChatDraft, WorkspaceChatDraft } from "./workspace-chat-draft";
import { type ChatReference, WorkspaceChatReferences } from "./workspace-chat-references";

export interface WorkspaceChatHandle {
  open: () => void;
  close: () => void;
}
export function WorkspaceChat({
  runtime,
  fullScreen = false,
  conversation,
  queue,
  selection,
  references = [],
  status,
  active,
  queueing,
  stopping,
  sending,
  controlling,
  sendDisabled,
  sendHint,
  failure,
  suggestion,
  initiallyOpen = false,
  label = "Workshop chat",
  inputLabel = "Transformation request",
  placeholder = "Ask about the data or describe a change…",
  maxLength = 16000,
  ref,
}: {
  fullScreen?: boolean;
  runtime: AssistantRuntime;
  conversation: ReactNode;
  queue?: ReactNode;
  selection?: ReactNode;
  references?: ChatReference[];
  status: string;
  active: boolean;
  queueing: boolean;
  stopping: boolean;
  sending: boolean;
  controlling: boolean;
  sendDisabled: boolean;
  sendHint: string;
  failure?: unknown;
  suggestion?: string;
  initiallyOpen?: boolean;
  label?: string;
  inputLabel?: string;
  placeholder?: string;
  maxLength?: number;
  ref?: Ref<WorkspaceChatHandle>;
}) {
  const guard = useGuestGate();
  const [expanded, setExpanded] = useState(initiallyOpen);
  const [panel, setPanel] = useState(initiallyOpen);
  const [panelWidth, setPanelWidth] = useState(WORKSHOP_PANEL_WIDTH);
  const [resizing, setResizing] = useState(false);
  const [referenceOpen, setReferenceOpen] = useState(false);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const bodyId = useId();
  const panelId = useId();
  const focusOnExpansion = useRef(false);
  useEffect(() => {
    if (expanded && focusOnExpansion.current) {
      focusOnExpansion.current = false;
      textarea.current?.focus();
    }
  }, [expanded]);
  const collapse = () => {
    if (fullScreen) return;
    setReferenceOpen(false);
    setPanel(false);
    setResizing(false);
    setExpanded(false);
    textarea.current?.blur();
  };

  useImperativeHandle(ref, () => ({
    close: collapse,
    open: () => {
      setPanel(true);
      setExpanded(true);
    },
  }));

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <WorkspaceChatDraft.Provider
        value={(text) => {
          const next = appendChatDraft(runtime.thread.composer.getState().text, text, maxLength);
          if (next === null) {
            notify.info("Draft is too long to add this selection");
            return;
          }
          runtime.thread.composer.setText(next);
          setExpanded(true);
          setPanel(true);
          requestAnimationFrame(() => textarea.current?.focus());
        }}
      >
        <ThreadPrimitive.Root asChild>
          <Card
            aria-label={label}
            className="workshop-chat-surface workshop-dock absolute bottom-3 z-20 flex min-h-0 flex-col gap-2 overflow-hidden bg-muted p-1.5"
            data-expanded={expanded}
            data-fullscreen={fullScreen}
            data-panel={panel}
            data-resizing={resizing}
            id={panelId}
            onBlurCapture={(event) => {
              if (
                !panel &&
                !referenceOpen &&
                !focusOnExpansion.current &&
                !event.currentTarget.contains(event.relatedTarget) &&
                !(
                  event.relatedTarget instanceof Element &&
                  event.relatedTarget.closest("[data-chat-composer-popover]")
                ) &&
                !event.currentTarget.matches(":hover")
              )
                setExpanded(false);
            }}
            onFocusCapture={(event) => {
              if (event.target.closest("[data-workshop-view-toggle]")) return;
              if (!expanded && event.target.closest(".workshop-dock-footer"))
                focusOnExpansion.current = true;
              setExpanded(true);
            }}
            onKeyDown={(event) => {
              if (event.key === "Escape" && !event.defaultPrevented) {
                event.preventDefault();
                collapse();
              }
            }}
            onMouseEnter={() => setExpanded(true)}
            onMouseLeave={(event) => {
              if (
                !panel &&
                !referenceOpen &&
                !event.currentTarget.contains(document.activeElement) &&
                !document.activeElement?.closest("[data-chat-composer-popover]")
              )
                setExpanded(false);
            }}
            role="region"
            style={{ "--workshop-panel-width": `${panelWidth}px` } as CSSProperties}
          >
            {panel && conversation}
            {panel && !!failure && (
              <Alert className="w-auto text-xs">
                {errorMessage(failure, "Could not load the conversation.")}
              </Alert>
            )}
            <div className="workshop-composer-stack flex min-w-0 shrink-0 flex-col gap-1">
              {expanded && queue}
              <PromptInput asChild className="workshop-chat-inner shrink-0">
                <ComposerPrimitive.Root aria-label={`${inputLabel} composer`} onSubmit={guard()}>
                  <span aria-hidden="true" className="workshop-prompt-mark">
                    &gt;
                  </span>
                  <div className="workshop-dock-body" id={bodyId} inert={!expanded}>
                    <div className="min-h-0 overflow-hidden">
                      <ComposerPrimitive.Input
                        aria-label={inputLabel}
                        cancelOnEscape={false}
                        className="workshop-chat-input block w-full outline-none min-h-10 max-h-24 resize-none border-0 bg-transparent px-2 py-1 text-xs leading-4 focus-visible:ring-0 md:text-xs"
                        disabled={sending}
                        maxLength={maxLength}
                        onKeyDown={(event) => {
                          if (
                            event.key === "Tab" &&
                            !event.shiftKey &&
                            !event.altKey &&
                            !event.ctrlKey &&
                            !event.metaKey &&
                            !event.nativeEvent.isComposing &&
                            suggestion &&
                            !event.currentTarget.value
                          ) {
                            event.preventDefault();
                            runtime.thread.composer.setText(suggestion);
                          }
                          if (event.key === "Enter") guard()(event);
                        }}
                        placeholder={suggestion || (queueing ? "Queue a follow-up…" : placeholder)}
                        ref={textarea}
                      />
                    </div>
                  </div>
                  <div className="workshop-dock-footer flex min-w-0 items-center gap-2">
                    {expanded ? (
                      <>
                        {panel && !fullScreen && (
                          <Tooltip>
                            <TooltipTrigger asChild>
                              <Button
                                aria-label="Close full conversation"
                                onClick={collapse}
                                size="icon-xs"
                                type="button"
                                variant="ghost"
                              >
                                <Icon.collapse />
                              </Button>
                            </TooltipTrigger>
                            <TooltipContent>Minimize conversation</TooltipContent>
                          </Tooltip>
                        )}
                        <WorkspaceChatReferences
                          items={references}
                          onOpenChange={setReferenceOpen}
                        />
                        <div className="min-w-0 flex-1">{selection}</div>
                        {active && (
                          <Tooltip>
                            <TooltipTrigger asChild>
                              <ComposerPrimitive.Cancel asChild>
                                <Button
                                  aria-label={stopping ? "Stopping…" : "Stop"}
                                  disabled={controlling || stopping}
                                  onClick={guard()}
                                  size="icon-xs"
                                  type="button"
                                  variant="ghost"
                                >
                                  {stopping ? <Spinner size="sm" /> : <Icon.stop />}
                                </Button>
                              </ComposerPrimitive.Cancel>
                            </TooltipTrigger>
                            <TooltipContent>Stop run</TooltipContent>
                          </Tooltip>
                        )}
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <span>
                              <ComposerPrimitive.Send asChild>
                                <Button
                                  aria-label={queueing ? "Queue" : "Send"}
                                  className="px-2"
                                  disabled={sendDisabled}
                                  onClick={guard()}
                                  size="xs"
                                  type="button"
                                  variant="ghost"
                                >
                                  {sending ? <Spinner size="sm" /> : <Icon.send />}
                                  {!queueing && "Send"}
                                </Button>
                              </ComposerPrimitive.Send>
                            </span>
                          </TooltipTrigger>
                          <TooltipContent>{sendHint}</TooltipContent>
                        </Tooltip>
                      </>
                    ) : (
                      <Button
                        aria-controls={bodyId}
                        aria-expanded={false}
                        aria-label={`Expand ${label}`}
                        className="min-w-0 flex-1 justify-start border-0 bg-transparent text-muted-foreground"
                        onClick={() => {
                          focusOnExpansion.current = true;
                          setExpanded(true);
                        }}
                        size="xs"
                        type="button"
                        variant="outline"
                      >
                        <span className="min-w-0 flex-1 truncate text-left">{status}</span>
                      </Button>
                    )}
                    {!panel && (
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <Button
                            aria-label="Open full conversation"
                            data-workshop-view-toggle
                            onClick={() => {
                              setPanel(true);
                              setExpanded(true);
                            }}
                            size="icon-xs"
                            type="button"
                            variant="ghost"
                          >
                            <Icon.expand />
                          </Button>
                        </TooltipTrigger>
                        <TooltipContent>Open conversation</TooltipContent>
                      </Tooltip>
                    )}
                  </div>
                </ComposerPrimitive.Root>
              </PromptInput>
            </div>
            {panel && !fullScreen && (
              <WorkshopPanelResize
                onResizingChange={setResizing}
                onWidthChange={setPanelWidth}
                panelId={panelId}
                width={panelWidth}
              />
            )}
          </Card>
        </ThreadPrimitive.Root>
      </WorkspaceChatDraft.Provider>
    </AssistantRuntimeProvider>
  );
}
