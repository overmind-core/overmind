import type { ReactNode } from "react";

import { Icon } from "@/components/ui/icons";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { sessionStore } from "@/lib/storage";

export function ExperimentSidePanel({ chat, activity }: { chat: ReactNode; activity: ReactNode }) {
  return (
    <Tabs
      className="flex min-h-0 flex-1 flex-col"
      defaultValue={sessionStore.get("experiment-panel") === "chat" ? "chat" : "activity"}
      onValueChange={(value) => sessionStore.set("experiment-panel", value)}
    >
      <div className="flex min-h-12 shrink-0 items-center gap-2 border-b border-border px-3">
        <span className="flex size-6 shrink-0 items-center justify-center rounded-md bg-cat-3/10 text-cat-3">
          <Icon.algorithm className="size-3.5" />
        </span>
        <h2 className="min-w-0 flex-1 truncate text-sm font-medium">Experiment</h2>
        <TabsList
          aria-label="Experiment panel"
          className="h-6 shrink-0 gap-0.5 rounded-md bg-wash p-0.5"
        >
          <TabsTrigger
            className="relative h-5 rounded-sm px-2 py-0 text-xs leading-none after:absolute after:inset-x-0 after:-inset-y-2 data-[state=active]:bg-card data-[state=active]:text-foreground data-[state=active]:hover:text-foreground"
            value="activity"
          >
            Activity
          </TabsTrigger>
          <TabsTrigger
            className="relative h-5 rounded-sm px-2 py-0 text-xs leading-none after:absolute after:inset-x-0 after:-inset-y-2 data-[state=active]:bg-card data-[state=active]:text-foreground data-[state=active]:hover:text-foreground"
            value="chat"
          >
            Chat
          </TabsTrigger>
        </TabsList>
      </div>
      <TabsContent
        className="mt-0 flex min-h-0 flex-1 flex-col data-[state=inactive]:hidden"
        forceMount
        value="activity"
      >
        {activity}
      </TabsContent>
      <TabsContent
        className="mt-0 flex min-h-0 flex-1 flex-col data-[state=inactive]:hidden"
        forceMount
        value="chat"
      >
        {chat}
      </TabsContent>
    </Tabs>
  );
}
