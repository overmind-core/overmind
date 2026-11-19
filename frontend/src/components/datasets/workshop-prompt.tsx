import type { ComponentProps, ReactNode } from "react";

import { ComposerPrimitive, ThreadPrimitive } from "@assistant-ui/react";

import { PromptInput } from "@/components/ai-components/prompt-input";
import { Card } from "@/components/ui/card";
import { cn } from "@/lib/utils";

export function WorkshopPrompt({
  children,
  dragging = false,
  formProps,
  inputProps,
}: {
  children: ReactNode;
  dragging?: boolean;
  formProps: Omit<ComponentProps<typeof ComposerPrimitive.Root>, "children" | "className">;
  inputProps: Omit<
    ComponentProps<typeof ComposerPrimitive.Input>,
    "className" | "submitMode" | "submitOnEnter"
  >;
}) {
  return (
    <ThreadPrimitive.Root asChild>
      <Card
        className={cn(
          "workshop-chat-surface workshop-composer w-full p-1.5",
          dragging && "border-ring"
        )}
      >
        <PromptInput asChild className="workshop-chat-inner">
          <ComposerPrimitive.Root {...formProps}>
            <span aria-hidden="true" className="workshop-prompt-mark">
              &gt;
            </span>
            <ComposerPrimitive.Input
              addAttachmentOnPaste={false}
              cancelOnEscape={false}
              maxLength={16000}
              {...inputProps}
              className="workshop-chat-input block w-full outline-none min-h-28 max-h-56 resize-none border-0 bg-transparent px-4 py-4 text-sm focus-visible:ring-0 md:text-sm"
            />
            {children}
          </ComposerPrimitive.Root>
        </PromptInput>
      </Card>
    </ThreadPrimitive.Root>
  );
}
