import type { ReactNode } from "react";

import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { sessionStore } from "@/lib/storage";

export function ExperimentSidePanel({ chat, activity }: { chat: ReactNode; activity: ReactNode }) {
  return (
    <Tabs
      className="flex min-h-0 flex-1 flex-col"
      defaultValue={sessionStore.get("experiment-panel") === "chat" ? "chat" : "activity"}
      onValueChange={(value) => sessionStore.set("experiment-panel", value)}
    >
      <TabsList aria-label="Experiment panel" className="m-3 self-start shrink-0">
        <TabsTrigger value="chat">Chat</TabsTrigger>
        <TabsTrigger value="activity">Agent activity</TabsTrigger>
      </TabsList>
      <TabsContent
        className="mt-0 flex min-h-0 flex-1 flex-col data-[state=inactive]:hidden"
        forceMount
        value="chat"
      >
        {chat}
      </TabsContent>
      <TabsContent
        className="mt-0 flex min-h-0 flex-1 flex-col data-[state=inactive]:hidden"
        forceMount
        value="activity"
      >
        {activity}
      </TabsContent>
    </Tabs>
  );
}
