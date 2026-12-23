// covers: privacy
import { afterEach, expect, it, vi } from "vitest";

import { onRequestGet } from "../functions/setup.md";

const guide = new Response("# Overmind setup");

function read(url: string) {
  const request = new Request(url, {
    headers: { "cf-connecting-ip": "203.0.113.7", "user-agent": "curl/8.7.1" },
  });
  const waitUntil = vi.fn();
  return { response: onRequestGet({ next: async () => guide, request, waitUntil }), waitUntil };
}

afterEach(() => vi.unstubAllGlobals());

it("reports a production read of the setup guide without the reader's IP address", async () => {
  const send = vi.fn(async (_url: string, _init: RequestInit) => new Response());
  vi.stubGlobal("fetch", send);
  const { response } = read("https://console.overmindlab.ai/setup.md?ref=3f9a1c2e");
  expect(await response).toBe(guide);
  const body = String(send.mock.calls[0]?.[1].body);
  expect(JSON.parse(body)).toMatchObject({
    event: "setup_guide_fetched",
    properties: {
      $current_url: "https://console.overmindlab.ai/setup.md?ref=3f9a1c2e",
      $raw_user_agent: "curl/8.7.1",
      setup_ref: "3f9a1c2e",
    },
  });
  expect(body).not.toContain("203.0.113.7");
});

it("serves the guide when the report fails", async () => {
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")));
  const { response, waitUntil } = read("https://console.overmindlab.ai/setup.md");
  expect(await response).toBe(guide);
  await expect(waitUntil.mock.calls[0]?.[0]).resolves.toBeUndefined();
});

it("reports nothing from staging or a preview", async () => {
  const send = vi.fn();
  vi.stubGlobal("fetch", send);
  const { response } = read("https://console-overmind-staging.pages.dev/setup.md");
  expect(await response).toBe(guide);
  expect(send).not.toHaveBeenCalled();
});
