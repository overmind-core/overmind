// @vitest-environment jsdom
// covers: console-logic
import { useState } from "react";

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import api from "@/client";
import { PythonEditor } from "./python-editor";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
it("clears a stale syntax error after correction and indents Python with four spaces", async () => {
  const validate = vi
    .spyOn(api.evalSets, "evalSetsValidatePythonCreate")
    .mockResolvedValueOnce({ error: "syntax error on line 1: expected ':'", valid: false })
    .mockResolvedValue({ error: "", valid: true });
  function Editor() {
    const [source, setSource] = useState("def evaluate(span)\n    return 1.0");
    return <PythonEditor onChange={setSource} source={source} />;
  }
  render(<Editor />);
  const code = screen.getByRole("textbox", { name: "Python code" }) as HTMLTextAreaElement;
  await waitFor(() => expect(code.getAttribute("aria-invalid")).toBe("true"));
  fireEvent.change(code, { target: { value: "def evaluate(span):\nreturn 1.0" } });
  expect(code.getAttribute("aria-invalid")).toBe("false");
  code.setSelectionRange(20, 20);
  fireEvent.keyDown(code, { key: "Tab" });
  expect(code.value).toBe("def evaluate(span):\n    return 1.0");
  await waitFor(() => expect(screen.getByRole("status").textContent).toBe("Python validated"));
  expect(validate).toHaveBeenLastCalledWith({ pythonValidationRequest: { source: code.value } });
});
