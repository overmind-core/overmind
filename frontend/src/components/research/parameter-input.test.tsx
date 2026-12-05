// @vitest-environment jsdom
// covers: console-logic
import { useState } from "react";

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { ParameterInput } from "./parameter-input";

afterEach(cleanup);
it("preserves a numeric parameter when cleared, replaced, or left blank", () => {
  function Form() {
    const [value, setValue] = useState<string | number>(0.01);
    return (
      <>
        <ParameterInput disabled={false} name="learning_rate" onChange={setValue} value={value} />
        <output>{JSON.stringify({ learning_rate: value })}</output>
      </>
    );
  }
  render(<Form />);
  const input = screen.getByRole("spinbutton", { name: "learning_rate" });
  fireEvent.change(input, { target: { value: "" } });
  fireEvent.change(input, { target: { value: "0.0005" } });
  expect(screen.getByRole("status").textContent).toBe('{"learning_rate":0.0005}');
  fireEvent.change(input, { target: { value: "" } });
  fireEvent.blur(input);
  expect(input).toHaveProperty("value", "0.0005");
});
