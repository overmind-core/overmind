// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TablePagination } from "./table-pagination";

afterEach(cleanup);
it("navigates to boundary pages using the server total and disables navigation while loading", () => {
  const change = vi.fn();
  const props = {
    count: 203,
    onPageChange: change,
    onPageSizeChange: vi.fn(),
    page: 3,
    pageSize: 25,
  };
  const view = render(<TablePagination {...props} />);
  fireEvent.click(screen.getByRole("button", { name: "Go to first page" }));
  fireEvent.click(screen.getByRole("button", { name: "Go to last page" }));
  expect(change.mock.calls).toEqual([[1], [9]]);
  view.rerender(<TablePagination {...props} loading />);
  fireEvent.click(screen.getByRole("button", { name: "Go to last page" }));
  expect(change).toHaveBeenCalledTimes(2);
});
