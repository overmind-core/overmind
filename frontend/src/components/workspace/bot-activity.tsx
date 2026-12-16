import { useRef, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import api from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { AgentTaskActivity } from "@/components/workspace/agent-task-activity";
import { errorMessage } from "@/lib/notify";
import type { SubscriptionCreateSourceEnum } from "@/openapi";

export function BotActivity({ agentId, projectId }: { agentId: string; projectId: string }) {
  const client = useQueryClient();
  const [text, setText] = useState("");
  const [triggerError, setTriggerError] = useState<string>();
  const request = useRef({ key: crypto.randomUUID(), text: "" });
  const [source, setSource] = useState<SubscriptionCreateSourceEnum>("signal");
  const [goal, setGoal] = useState("");
  const [minutes, setMinutes] = useState("60");
  const triggerRequest = useRef({ fingerprint: "", key: crypto.randomUUID() });
  const agent = useQuery({
    queryFn: () => api.managedAgents.managedAgentsRetrieve({ id: agentId }),
    queryKey: ["managed-agent", agentId],
  });
  const tasks = useQuery({
    queryFn: () => api.agentTasks.agentTasksList({ agent: agentId, project: projectId }),
    queryKey: ["bot-tasks", agentId],
    refetchInterval: 1500,
  });
  const triggers = useQuery({
    queryFn: () =>
      api.agentSubscriptions.agentSubscriptionsList({ agent: agentId, project: projectId }),
    queryKey: ["bot-triggers", agentId],
  });
  const send = useMutation({
    mutationFn: async () => {
      if (request.current.text !== text) request.current = { key: crypto.randomUUID(), text };
      await api.managedAgents.managedAgentsTasksCreate({
        agentTaskInputRequest: { requestKey: request.current.key, text },
        id: agentId,
      });
    },
    onSuccess: async () => {
      setText("");
      await tasks.refetch();
    },
  });
  const toggle = useMutation({
    mutationFn: () =>
      api.managedAgents.managedAgentsConfigureCreate({
        agentSettingsRequest: { enabled: !agent.data?.enabled },
        id: agentId,
      }),
    onSuccess: async () => {
      await agent.refetch();
    },
  });
  const create = useMutation({
    mutationFn: () => {
      const fingerprint = JSON.stringify({ agentId, goal, minutes, projectId, source });
      if (triggerRequest.current.fingerprint !== fingerprint) {
        triggerRequest.current = { fingerprint, key: crypto.randomUUID() };
      }
      return api.agentSubscriptions.agentSubscriptionsCreate({
        subscriptionCreateRequest: {
          agent: agentId,
          name: goal.slice(0, 80),
          objective: goal,
          project: projectId,
          requestKey: triggerRequest.current.key,
          source,
          ...(source === "schedule" ? { everySeconds: Number(minutes) * 60 } : {}),
        },
      });
    },
    onSuccess: async () => {
      setGoal("");
      triggerRequest.current = { fingerprint: "", key: crypto.randomUUID() };
      await triggers.refetch();
    },
  });
  const error = tasks.error ?? triggers.error ?? send.error ?? toggle.error ?? create.error;
  return (
    <div className="mx-auto w-full max-w-3xl space-y-6 p-6">
      <div className="flex items-center justify-between gap-3">
        <span>{agent.data?.name}</span>
        <Button
          disabled={!agent.data || toggle.isPending}
          onClick={() => toggle.mutate()}
          variant="secondary"
        >
          {agent.data?.enabled ? "Pause bot" : "Enable bot"}
        </Button>
      </div>
      <form
        className="space-y-2"
        onSubmit={(event) => {
          event.preventDefault();
          send.mutate();
        }}
      >
        <Label htmlFor="bot-task">Give this bot a task</Label>
        <Textarea id="bot-task" onChange={(event) => setText(event.target.value)} value={text} />
        <Button disabled={!text.trim() || send.isPending} type="submit">
          Send task
        </Button>
      </form>
      <section aria-label="Triggers" className="space-y-3">
        <h2 className="text-sm">Triggers</h2>
        {triggers.data?.results.map((trigger) => (
          <div
            className="flex items-center justify-between gap-3 rounded-md border border-border p-3"
            key={trigger.id}
          >
            <span className="text-sm">
              {trigger.name} · {trigger.source}
            </span>
            <Button
              onClick={async () => {
                try {
                  await api.agentSubscriptions.agentSubscriptionsConfigureCreate({
                    id: trigger.id,
                    subscriptionStateRequest: { enabled: !trigger.enabled },
                  });
                  await client.invalidateQueries({ queryKey: ["bot-triggers", agentId] });
                } catch (failure) {
                  setTriggerError(errorMessage(failure));
                }
              }}
              size="sm"
              variant="secondary"
            >
              {trigger.enabled ? "Pause" : "Enable"}
            </Button>
          </div>
        ))}
        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            create.mutate();
          }}
        >
          <Label htmlFor="trigger-source">Wake this bot when</Label>
          <Select
            onValueChange={(value) => setSource(value as SubscriptionCreateSourceEnum)}
            value={source}
          >
            <SelectTrigger id="trigger-source">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="signal">A signal arrives</SelectItem>
              <SelectItem value="schedule">On a schedule</SelectItem>
              <SelectItem value="webhook">A webhook arrives</SelectItem>
            </SelectContent>
          </Select>
          {source === "schedule" && (
            <div className="space-y-2">
              <Label htmlFor="trigger-minutes">Interval in minutes</Label>
              <Input
                id="trigger-minutes"
                min={1}
                onChange={(event) => setMinutes(event.target.value)}
                type="number"
                value={minutes}
              />
            </div>
          )}
          <Label htmlFor="trigger-goal">Task</Label>
          <Textarea
            id="trigger-goal"
            onChange={(event) => setGoal(event.target.value)}
            value={goal}
          />
          <Button disabled={!goal.trim() || create.isPending} type="submit" variant="secondary">
            Add trigger
          </Button>
        </form>
      </section>
      {(error || triggerError) && (
        <Alert variant="destructive">{triggerError ?? errorMessage(error)}</Alert>
      )}
      <AgentTaskActivity onUpdate={() => tasks.refetch()} tasks={tasks.data?.results ?? []} />
    </div>
  );
}
