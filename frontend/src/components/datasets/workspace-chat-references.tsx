import { type ReactNode, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Command,
  CommandEmpty,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import { Icon } from "@/components/ui/icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useWorkspaceChatDraft } from "./workspace-chat-draft";

export interface ChatReference {
  icon?: ReactNode;
  id: string;
  title: string;
  kind: "cell" | "node";
}

export function WorkspaceChatReferences({
  items,
  onOpenChange,
}: {
  items: ChatReference[];
  onOpenChange: (open: boolean) => void;
}) {
  const [open, setOpen] = useState(false);
  const picked = useRef(false);
  const changeOpen = (value: boolean) => {
    setOpen(value);
    onOpenChange(value);
  };
  const draft = useWorkspaceChatDraft();
  if (!items.length || !draft) return null;
  return (
    <Popover onOpenChange={changeOpen} open={open}>
      <Tooltip>
        <TooltipTrigger asChild>
          <PopoverTrigger asChild>
            <Button aria-label="Reference canvas item" size="icon-xs" type="button" variant="ghost">
              <Icon.link />
            </Button>
          </PopoverTrigger>
        </TooltipTrigger>
        <TooltipContent>Reference canvas item</TooltipContent>
      </Tooltip>
      <PopoverContent
        align="start"
        aria-label="Canvas references"
        className="w-72 max-w-[calc(100vw-2rem)] p-0"
        data-chat-composer-popover=""
        onCloseAutoFocus={(event) => {
          if (picked.current) event.preventDefault();
          picked.current = false;
        }}
        onEscapeKeyDown={(event) => event.stopPropagation()}
        side="top"
      >
        <Command label="Search canvas items">
          <CommandInput aria-label="Search canvas items" placeholder="Search canvas items…" />
          <CommandList>
            <CommandEmpty>No matching items</CommandEmpty>
            {items.map((item) => (
              <CommandItem
                key={`${item.kind}:${item.id}`}
                onSelect={() => {
                  const title = item.title.replaceAll(/([\\[\]])/g, "\\$1");
                  picked.current = true;
                  draft(`[${title}](#${item.kind}=${encodeURIComponent(item.id)})`);
                  changeOpen(false);
                }}
                value={`${item.title} ${item.id}`}
              >
                {item.icon ??
                  (item.kind === "cell" ? (
                    <Icon.dataset className="text-cat-2" />
                  ) : (
                    <Icon.gitBranch className="text-cat-4" />
                  ))}
                <span className="min-w-0 flex-1 line-clamp-2 text-xs leading-4">{item.title}</span>
              </CommandItem>
            ))}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}
