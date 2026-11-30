import type { ComponentProps, ReactElement, ReactNode } from "react";

import { ContextMenu as Menu } from "radix-ui";

import { cn } from "@/lib/utils";

export interface RowAction {
  label: string;
  icon?: ReactNode;
  destructive?: boolean;
  disabled?: boolean;
  onSelect: () => void;
}

export function TableRowMenu({
  actions,
  children,
}: {
  actions: readonly RowAction[];
  children: ReactElement;
}) {
  if (!actions.length) return children;

  return (
    <Menu.Root>
      <Menu.Trigger
        aria-haspopup="menu"
        aria-keyshortcuts="Shift+F10"
        asChild
        className="focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring/50"
        onKeyDown={(event) => {
          if (
            event.target !== event.currentTarget ||
            (event.key !== "ContextMenu" && !(event.shiftKey && event.key === "F10"))
          )
            return;
          event.preventDefault();
          event.stopPropagation();
          const bounds = event.currentTarget.getBoundingClientRect();
          event.currentTarget.dispatchEvent(
            new MouseEvent("contextmenu", {
              bubbles: true,
              cancelable: true,
              clientX: bounds.left + 8,
              clientY: bounds.bottom,
            })
          );
        }}
        tabIndex={0}
      >
        {children}
      </Menu.Trigger>
      <ContextMenuContent aria-label="Row actions">
        {actions.map((action) => (
          <ContextMenuItem
            destructive={action.destructive}
            disabled={action.disabled}
            key={action.label}
            onSelect={action.onSelect}
          >
            {action.icon}
            {action.label}
          </ContextMenuItem>
        ))}
      </ContextMenuContent>
    </Menu.Root>
  );
}

export function ContextMenuContent({ className, ...props }: ComponentProps<typeof Menu.Content>) {
  return (
    <Menu.Portal>
      <Menu.Content
        className={cn(
          "z-60 max-h-(--radix-context-menu-content-available-height) min-w-36 overflow-y-auto rounded-md border border-border bg-popover p-1 text-popover-foreground",
          className
        )}
        data-slot="context-menu-content"
        {...props}
      />
    </Menu.Portal>
  );
}

export function ContextMenuItem({
  className,
  destructive,
  ...props
}: ComponentProps<typeof Menu.Item> & { destructive?: boolean }) {
  return (
    <Menu.Item
      className={cn(
        "flex cursor-default select-none items-center gap-2 rounded-sm px-2 py-1.5 text-sm outline-none focus:bg-accent focus:text-accent-foreground data-[disabled]:opacity-50 [&_svg]:size-4 [&_svg]:shrink-0",
        destructive && "text-destructive focus:bg-destructive/20 focus:text-destructive",
        className
      )}
      data-slot="context-menu-item"
      {...props}
    />
  );
}
