// covers: console-logic
import { expect, it } from "vitest";

import { sortData } from "@/components/tool-ui/data-table/utilities";

it.each([
  [
    ["10", "2", "1"],
    ["1", "2", "10"],
  ],
  [
    ["€1.234,50", "€100,25", "(€20,50)"],
    ["(€20,50)", "€100,25", "€1.234,50"],
  ],
  [
    ["2 KB", "1K", "900 B"],
    ["900 B", "1K", "2 KB"],
  ],
  [
    ["2M", "10K", "1.5M"],
    ["10K", "1.5M", "2M"],
  ],
  [
    ["2026-02-01", "2025-12-31"],
    ["2025-12-31", "2026-02-01"],
  ],
  [
    [true, false],
    [false, true],
  ],
  [
    [[1, 2], [], [1]],
    [[], [1], [1, 2]],
  ],
])("preserves typed ordering and keeps unknown values last in both directions: %j", (input, ordered) => {
  const rows = [...input, null].map((value) => ({ value }));
  expect(sortData(rows, "value", "asc").map((row) => row.value)).toEqual([...ordered, null]);
  expect(sortData(rows, "value", "desc").map((row) => row.value)).toEqual([
    ...[...ordered].reverse(),
    null,
  ]);
  expect(rows.map((row) => row.value)).toEqual([...input, null]);
});
