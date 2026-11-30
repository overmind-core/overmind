// @vitest-environment jsdom
// covers: live-console
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import api from "@/client";
import { useExperimentConversation } from "./use-experiment-conversation";

vi.mock("@/client", () => ({
  default: { researchExperiments: { researchExperimentsEventsRetrieveRaw: vi.fn() } },
}));

const events = vi.mocked(api.researchExperiments.researchExperimentsEventsRetrieveRaw);

afterEach(() => {
  vi.restoreAllMocks();
  events.mockReset();
});

function stream() {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({
    start(value) {
      controller = value;
    },
  });
  events.mockResolvedValue({ raw: new Response(body) } as never);
  return {
    controller,
    publish(record: string) {
      controller.enqueue(
        new TextEncoder().encode(`data: ${JSON.stringify({ messages: [], record })}\n\n`)
      );
    },
  };
}

describe("experiment conversation continuity", () => {
  it.each([
    "eof",
    "error",
    "hidden",
  ])("releases the stale stream snapshot after %s so polling can render", async (reason) => {
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    const source = stream();
    const { result, unmount } = renderHook(() => useExperimentConversation("experiment"));
    await act(async () => source.publish("before"));
    await waitFor(() => expect(result.current.messages).toEqual([]));
    await act(async () => {
      if (reason === "eof") source.controller.close();
      else if (reason === "error") source.controller.error(new Error("connection lost"));
      else {
        vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
        document.dispatchEvent(new Event("visibilitychange"));
      }
    });
    await waitFor(() => expect(result.current.connected).toBe(false));
    expect(result.current.messages).toBeNull();
    unmount();
  });

  it("ignores a response arriving after switching experiments", async () => {
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    let resolveOld!: (value: Awaited<ReturnType<typeof events>>) => void;
    const old = new Promise<Awaited<ReturnType<typeof events>>>((resolve) => {
      resolveOld = resolve;
    });
    events.mockReturnValueOnce(old);
    const current = stream();
    const { result, rerender, unmount } = renderHook(({ id }) => useExperimentConversation(id), {
      initialProps: { id: "old" },
    });
    rerender({ id: "current" });
    await act(async () => current.publish("current-record"));
    await waitFor(() => expect(result.current.record).toBe("current-record"));
    await act(async () =>
      resolveOld({ raw: new Response('data: {"messages":[],"record":"old-record"}\n\n') } as never)
    );
    expect(result.current.record).toBe("current-record");
    expect(result.current.connected).toBe(true);
    unmount();
  });
});
