// @vitest-environment jsdom
// covers: console-logic
import { create, toJson } from "@bufbuild/protobuf";
import { hashKey, QueryClient } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";

import { ListSignalEventsResponseSchema } from "./gen/v1/signals_pb";
import { signalEventsQuery } from "./queries";

it("keeps event time windows separately cacheable without serializing bigint timestamps", () => {
  const first = signalEventsQuery({ signalType: "errors", sinceMs: 1700000000000n });
  const second = signalEventsQuery({ signalType: "errors", sinceMs: 1700086400000n });
  expect(() => hashKey(first.queryKey)).not.toThrow();
  expect(hashKey(first.queryKey)).not.toBe(hashKey(second.queryKey));
  expect(hashKey(first.queryKey)).toBe(
    hashKey(signalEventsQuery({ signalType: "errors", sinceMs: 1700000000000n }).queryKey)
  );
});

it("skips newer event pages and excludes events after the selected end date", async () => {
  const fetch = vi.fn(async (input: Request | string | URL, init?: RequestInit) => {
    const body =
      input instanceof Request
        ? await input.json()
        : JSON.parse(await new Response(init?.body).text());
    return Response.json(
      toJson(
        ListSignalEventsResponseSchema,
        create(
          ListSignalEventsResponseSchema,
          body.pageToken
            ? {
                events: [
                  { id: "inside", occurredAtMs: 150n },
                  { id: "boundary", occurredAtMs: 200n },
                ],
                totalCount: 3n,
              }
            : {
                events: [{ id: "newer", occurredAtMs: 300n }],
                nextPageToken: "next",
                totalCount: 3n,
              }
        )
      )
    );
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  try {
    const result = await client.fetchInfiniteQuery(
      signalEventsQuery({ sinceMs: 100n, untilMs: 200n })
    );
    expect(result.pages[0]?.events.map((event) => event.id)).toEqual(["inside"]);
    expect(fetch).toHaveBeenCalledTimes(2);
  } finally {
    client.clear();
    vi.unstubAllGlobals();
  }
});
