// Adapted from AI SDK Agents artifact-panel; see NOTICE.md.
import type { ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

const enter =
  "animate-in fade-in-0 slide-in-from-bottom-2 fill-mode-both duration-300 ease-out motion-reduce:animate-none";

export function ArtifactPanel({
  title,
  icon,
  views,
  view,
  onViewChange,
  onClose,
  actions,
  footer,
  children,
}: {
  title: string;
  icon: ReactNode;
  views?: { id: string; label: string }[];
  view?: string;
  onViewChange?: (view: string) => void;
  onClose: () => void;
  actions?: ReactNode;
  footer?: ReactNode;
  children: ReactNode;
}) {
  const hasViews = !!(views && view && onViewChange);
  const content = (
    <section
      aria-label={title}
      className="flex h-full min-h-0 min-w-0 flex-col gap-3 bg-card p-3"
      data-slot="artifact-panel"
    >
      <div
        className={`${enter} flex h-6 min-w-0 shrink-0 items-center gap-2`}
        data-slot="artifact-panel-header"
      >
        <span className="inline-flex size-6 shrink-0 items-center justify-center rounded-md bg-cat-1/10 text-cat-1 [&_svg]:size-3.5">
          {icon}
        </span>
        <h2 className="min-w-0 flex-1 truncate text-sm leading-tight font-medium tracking-tight">
          {title}
        </h2>
        {hasViews && (
          <TabsList
            aria-label={`${title} view`}
            className="h-6 shrink-0 gap-0.5 rounded-md bg-wash p-0.5"
          >
            {views.map((item) => (
              <TabsTrigger
                className="relative h-5 rounded-sm px-2 py-0 text-xs leading-none transition-[background-color,color] duration-150 ease-out after:absolute after:inset-x-0 after:-inset-y-2 data-[state=active]:bg-card data-[state=active]:text-foreground data-[state=active]:hover:text-foreground motion-reduce:transition-none"
                key={item.id}
                value={item.id}
              >
                {item.label}
              </TabsTrigger>
            ))}
          </TabsList>
        )}
        <div className="flex shrink-0 items-center gap-0.5">
          {actions}
          <Button
            aria-label="Close editor"
            className="relative transition-[background-color,color,transform] duration-150 ease-out after:absolute after:-inset-1 active:scale-[0.96] motion-reduce:transition-none"
            onClick={onClose}
            size="icon-xs"
            variant="ghost"
          >
            <Icon.close />
          </Button>
        </div>
      </div>
      {hasViews ? (
        <TabsContent
          className={`${enter} m-0 min-h-0 flex-1 overflow-auto rounded-md bg-background delay-100`}
          value={view}
        >
          {children}
        </TabsContent>
      ) : (
        <div className={`${enter} min-h-0 flex-1 overflow-auto rounded-md bg-background delay-100`}>
          {children}
        </div>
      )}
      {footer && (
        <div
          className={`${enter} flex min-h-6 min-w-0 shrink-0 items-center gap-2 text-xs text-muted-foreground delay-200`}
          data-slot="artifact-panel-footer"
        >
          {footer}
        </div>
      )}
    </section>
  );
  return hasViews ? (
    <Tabs className="h-full min-h-0 min-w-0" onValueChange={onViewChange} value={view}>
      {content}
    </Tabs>
  ) : (
    content
  );
}
