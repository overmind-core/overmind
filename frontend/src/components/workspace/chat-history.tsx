import { useDeferredValue, useState } from "react";

import { useInfiniteQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import api from "@/client";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";
import type { PaginatedChatSummaryList } from "@/openapi";

export function ChatHistory({
  projectId,
  selected,
  onSelect,
}: {
  projectId: string;
  selected?: string;
  onSelect: () => void;
}) {
  const [search, setSearch] = useState("");
  const term = useDeferredValue(search.trim());
  const query = useInfiniteQuery({
    getNextPageParam: (last: PaginatedChatSummaryList, pages) =>
      last.next ? pages.length + 1 : undefined,
    initialPageParam: 1,
    queryFn: ({ pageParam }) =>
      api.agentChats.agentChatsHistoryList({ page: pageParam, project: projectId, search: term }),
    queryKey: ["agent-chats", projectId, term],
  });
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const week = new Date(today);
  week.setDate(week.getDate() - 7);
  const groups = new Map<string, PaginatedChatSummaryList["results"]>();
  for (const page of query.data?.pages ?? []) {
    for (const chat of page.results) {
      const group =
        chat.createdAt >= today ? "Today" : chat.createdAt >= week ? "Past week" : "Earlier";
      const rows = groups.get(group) ?? [];
      rows.push(chat);
      groups.set(group, rows);
    }
  }
  return (
    <nav aria-label="Chats" className="mt-3 space-y-1 border-t border-border/70 px-1 pt-2">
      <h2 className="px-1 py-1 text-sm font-medium">Chats</h2>
      <Input
        aria-label="Search chats"
        className="border-transparent bg-wash-subtle"
        onChange={(event) => setSearch(event.target.value)}
        placeholder="Search chats"
        size="sm"
        type="search"
        value={search}
      />
      <div className="max-h-48 overflow-y-auto">
        {Array.from(groups, ([group, rows]) => (
          <section aria-label={group} key={group}>
            <h3 className="px-2 pb-1 pt-2 text-xs text-muted-foreground">{group}</h3>
            {rows.map((chat) => (
              <Link
                aria-current={chat.id === selected ? "page" : undefined}
                className={cn(
                  "block truncate rounded-md px-2 py-1.5 text-xs hover:bg-wash-raised",
                  chat.id === selected && "bg-accent"
                )}
                key={chat.id}
                onClick={onSelect}
                search={{ chat: chat.id, projectId }}
                to="/"
              >
                {chat.title}
              </Link>
            ))}
          </section>
        ))}
      </div>
      {query.isError && (
        <Button onClick={() => void query.refetch()} size="xs" variant="secondary">
          Retry history
        </Button>
      )}
      {query.data?.pages[0]?.count === 0 && term && (
        <p className="px-1 py-1 text-sm font-medium">No matching chats</p>
      )}
      {query.hasNextPage && (
        <Button
          disabled={query.isFetchingNextPage}
          onClick={() => void query.fetchNextPage()}
          size="xs"
          variant="secondary"
        >
          More chats
        </Button>
      )}
    </nav>
  );
}
