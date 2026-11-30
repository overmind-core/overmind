// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { CONNECTORS, ConnectorDialog } from "./connectors";

afterEach(cleanup);
it("requires both Langfuse credentials before enabling connection", () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConnectorDialog meta={CONNECTORS[0]} onClose={() => {}} open projectId="test-project" />
    </QueryClientProvider>
  );
  const connect = screen.getByRole("button", { name: "Connect" }) as HTMLButtonElement;
  expect(connect.disabled).toBe(true);
  fireEvent.change(screen.getByLabelText("Public key"), { target: { value: "public-test" } });
  expect(connect.disabled).toBe(true);
  fireEvent.change(screen.getByLabelText("Secret key"), { target: { value: "secret-test" } });
  expect(connect.disabled).toBe(false);
  fireEvent.change(screen.getByLabelText("Secret key"), { target: { value: "  " } });
  expect(connect.disabled).toBe(true);
});
