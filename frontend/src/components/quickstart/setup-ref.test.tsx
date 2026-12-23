// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterAll, afterEach, expect, it, vi } from "vitest";

import { HomeQuickstart } from "./home-quickstart";
import { OnboardWithAiPanel } from "./onboard-with-ai-panel";

const capture = vi.hoisted(() => {
  // Analytics reads both once, on import, and is off in "test" and when self-hosted.
  vi.stubEnv("MODE", "production");
  vi.stubEnv("VITE_SELF_HOSTED", "false");
  return vi.fn();
});
vi.mock("posthog-js", () => ({ default: { capture, init: vi.fn() } }));

const clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
afterEach(() => {
  cleanup();
  capture.mockClear();
});
afterAll(() => {
  if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard);
  else Reflect.deleteProperty(navigator, "clipboard");
  vi.unstubAllEnvs();
});

const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
client.setQueryData(["agent-graph", "p-1"], { capabilities: [], edges: [], project: "p-1" });
client.setQueryData(["onboarding-milestones", "p-1", "agent"], []);

it.each([
  ["the setup panel", <OnboardWithAiPanel key="panel" />],
  ["Home", <HomeQuickstart key="home" projectId="p-1" />],
])("copies a setup link from %s that carries the copy event's ref", async (_, surface) => {
  const writeText = vi.fn(async (_text: string) => undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  render(<QueryClientProvider client={client}>{surface}</QueryClientProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Copy prompt" }));
  await waitFor(() => expect(capture).toHaveBeenCalledOnce());
  const [event, properties] = capture.mock.calls[0] ?? [];
  expect(event).toBe("setup_prompt_copied");
  expect(properties.setup_ref).toMatch(/^[0-9a-f]{8}$/);
  expect(writeText.mock.calls[0]?.[0]).toMatch(
    new RegExp(`/setup\\.md\\?ref=${properties.setup_ref}$`)
  );
});
