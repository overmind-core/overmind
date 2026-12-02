// @vitest-environment jsdom
// covers: console-logic
import { useState } from "react";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { CriteriaCard, type Criterion, NEW_CRITERION } from "./criteria-card";

vi.mock("@/client", () => ({
  default: { evalSets: { evalSetsValidatePythonCreate: () => new Promise(() => {}) } },
}));

afterEach(cleanup);

const tone: Criterion = { ...NEW_CRITERION.llm, name: "Tone", source: "Is it polite?" };
const brief: Criterion = { ...NEW_CRITERION.llm, name: "Brief", source: "Is it short?" };

function Editor() {
  const [criteria, setCriteria] = useState([tone, brief]);
  return (
    <QueryClientProvider client={new QueryClient()}>
      <CriteriaCard criteria={criteria} name="Replies" onChange={setCriteria} />
    </QueryClientProvider>
  );
}

const names = () =>
  [...document.querySelectorAll("[data-row]")].map(
    (row) => row.querySelector("span span")?.textContent
  );

it("undoes a removal in place and hands focus to the next control", () => {
  render(<Editor />);
  fireEvent.click(screen.getByText("Tone"));
  expect(document.activeElement).toBe(screen.getByLabelText("Criterion name"));

  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  expect(screen.getByText(/Yes: 1\s+No: 0/)).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Remove" }));
  expect(names()).toEqual(["Brief"]);
  const undo = screen.getByRole("button", { name: "Undo" });
  expect(document.activeElement).toBe(undo);

  fireEvent.click(undo);
  expect(screen.getByLabelText<HTMLInputElement>("Criterion name").value).toBe("Tone");
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  expect(names()).toEqual(["Tone", "Brief"]);
  expect(document.activeElement?.textContent).toContain("Tone");

  fireEvent.click(screen.getByRole("button", { name: "Python criterion" }));
  expect(document.activeElement).toBe(screen.getByLabelText("Criterion name"));
});
