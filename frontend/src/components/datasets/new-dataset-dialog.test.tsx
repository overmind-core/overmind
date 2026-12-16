// @vitest-environment jsdom
// covers: console-logic

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { NewDatasetDialog } from "./new-dataset-dialog";

const mocks = vi.hoisted(() => ({
  create: vi.fn(),
  inspect: vi.fn(),
  navigate: vi.fn(),
  split: vi.fn(),
}));

vi.mock("@tanstack/react-router", () => ({ useNavigate: () => mocks.navigate }));
vi.mock("@/hooks/use-guest-gate", () => ({ useGuestGate: () => (action: unknown) => action }));
vi.mock("@/hooks/use-evaluations", () => ({
  useProjectCapabilitiesQuery: () => ({ data: { results: [{ id: "cap", name: "Support" }] } }),
}));
vi.mock("@/hooks/use-datasets", () => ({
  traceSelectionBody: (selection: unknown) => selection,
  useCreateDatasetMutation: () => ({ isPending: false, mutateAsync: mocks.create }),
  useCreateDatasetSplitMutation: () => ({ isPending: false, mutateAsync: mocks.split }),
}));
vi.mock("@/components/traces/trace-bulk-source-picker", () => ({
  TraceBulkSourcePicker: () => <p>Trace filters</p>,
}));
vi.mock("@/client", () => ({
  default: {
    uploads: {
      uploadsChunkUpdate: ({ body, offset }: { body: Blob; offset: number }) =>
        Promise.resolve({ received: offset + body.size }),
      uploadsCreate: ({ beginUploadRequest }: { beginUploadRequest: { filename: string } }) =>
        Promise.resolve({
          chunkBytes: 1024,
          maxBytes: 2048,
          uploadId: beginUploadRequest.filename,
        }),
      uploadsInspectCreate: mocks.inspect,
      uploadsRetrieve: () => Promise.resolve({ received: 0 }),
    },
  },
}));

beforeEach(() => {
  vi.resetAllMocks();
  Element.prototype.scrollIntoView = vi.fn();
  mocks.inspect.mockImplementation(({ id }) =>
    Promise.resolve({ rows: id === "first.csv" ? 7 : 8 })
  );
  mocks.create.mockResolvedValue({ id: "created" });
  mocks.split.mockResolvedValue({ eval: { id: "eval" }, train: { id: "train" } });
});
afterEach(cleanup);

function choose(label: string, option: string) {
  fireEvent.keyDown(screen.getByRole("combobox", { name: label }), { key: "ArrowDown" });
  fireEvent.click(screen.getByRole("option", { name: option }));
}

async function review(filename: string) {
  const card = await screen.findByRole("region", { name: `Import ${filename}` });
  const button = within(card).getByRole("button", { name: "Continue" }) as HTMLButtonElement;
  await waitFor(() => expect(button.disabled).toBe(false));
  fireEvent.click(button);
}

describe("dataset file dialog", () => {
  it("creates without splitting and resets the split when reopened", async () => {
    const props = {
      initialFiles: [new File(["a"], "first.csv")],
      onOpenChange: vi.fn(),
      projectId: "project",
    };
    const view = render(<NewDatasetDialog {...props} open />);
    await review("first.csv");
    const create = screen.getByRole("button", { name: "Create dataset" }) as HTMLButtonElement;
    expect(create.disabled).toBe(false);
    expect(screen.getByRole("combobox", { name: "Split rows" }).textContent).toBe("Keep together");
    fireEvent.keyDown(screen.getByRole("combobox", { name: "Split rows" }), { key: "ArrowDown" });
    fireEvent.click(screen.getByRole("option", { name: "Train + eval" }));
    expect(create.disabled).toBe(false);
    view.rerender(<NewDatasetDialog {...props} open={false} />);
    view.rerender(<NewDatasetDialog {...props} open />);
    expect(screen.queryByRole("button", { name: "Create dataset" })).toBeNull();
    await review("first.csv");
    expect(screen.getByRole("combobox", { name: "Split rows" }).textContent).toBe("Keep together");
    expect(
      (screen.getByRole("button", { name: "Create dataset" }) as HTMLButtonElement).disabled
    ).toBe(false);
  });

  it.each([
    "Keep together",
    "Train + eval",
  ])("preserves an explicit None capability for %s", async (purpose) => {
    render(
      <NewDatasetDialog
        initialCapabilityId="cap"
        initialFiles={[new File(["a"], "first.csv")]}
        onOpenChange={vi.fn()}
        open
        projectId="project"
      />
    );
    await review("first.csv");
    choose("Capability", "None");
    choose("Split rows", purpose);
    fireEvent.click(
      screen.getByRole("button", {
        name: purpose === "Keep together" ? "Create dataset" : "Create datasets",
      })
    );
    await waitFor(() =>
      expect(purpose === "Keep together" ? mocks.create : mocks.split).toHaveBeenCalledWith(
        expect.objectContaining({ capabilityId: null })
      )
    );
  });

  it("lists file details, appends selections, and excludes removed files when creating", async () => {
    render(<NewDatasetDialog onOpenChange={vi.fn()} open projectId="project" />);
    const input = screen.getByLabelText("Choose dataset files") as HTMLInputElement;
    expect(input.multiple).toBe(true);
    fireEvent.change(input, { target: { files: [new File(["a"], "first.csv")] } });
    await review("first.csv");
    fireEvent.change(screen.getByLabelText("Choose dataset files"), {
      target: { files: [new File(["bb"], "second.jsonl")] },
    });
    await review("second.jsonl");
    expect(screen.getByRole("region", { name: "Import first.csv" })).toBeTruthy();
    expect(screen.getByRole("region", { name: "Import second.jsonl" })).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Dataset name"), { target: { value: "Support data" } });
    fireEvent.click(screen.getByRole("button", { name: "Remove first.csv" }));
    expect(screen.queryByRole("region", { name: "Import first.csv" })).toBeNull();
    expect((screen.getByLabelText("Dataset name") as HTMLInputElement).value).toBe("Support data");
    choose("Capability", "Support");
    fireEvent.click(screen.getByRole("button", { name: "Create dataset" }));
    await waitFor(() =>
      expect(mocks.create).toHaveBeenCalledWith({
        brief: "",
        capabilityId: "cap",
        name: "Support data",
        prepare: false,
        projectId: "project",
        source: { uploads: ["second.jsonl"] },
      })
    );
  });

  it("defaults evaluation to 30 percent and updates both counts before submitting", async () => {
    render(
      <NewDatasetDialog
        initialFiles={[new File(["a"], "first.csv"), new File(["b"], "second.jsonl")]}
        onOpenChange={vi.fn()}
        open
        projectId="project"
      />
    );
    await review("first.csv");
    await review("second.jsonl");
    expect(screen.queryByRole("spinbutton", { name: "Data split" })).toBeNull();
    choose("Split rows", "Train + eval");
    expect(screen.queryByLabelText("Group columns")).toBeNull();
    expect(screen.queryByLabelText("Stratify by")).toBeNull();
    expect(screen.queryByText(/Estimated counts\./)).toBeNull();
    const share = screen.getByRole("spinbutton", { name: "Data split" }) as HTMLInputElement;
    expect(share.value).toBe("30");
    const split = screen.getByRole("region", { name: "Data split" });
    expect(within(split).getByText("10 rows")).toBeTruthy();
    expect(within(split).getByText("5 rows")).toBeTruthy();
    fireEvent.change(share, { target: { value: "40" } });
    expect(within(split).getByText("9 rows")).toBeTruthy();
    expect(within(split).getByText("6 rows")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Create datasets" }));
    await waitFor(() =>
      expect(mocks.split).toHaveBeenCalledWith({
        brief: "",
        capabilityId: undefined,
        deduplicate: true,
        evalPercent: 40,
        name: "first",
        position: "tail",
        prepare: true,
        projectId: "project",
        source: { uploads: ["first.csv", "second.jsonl"] },
      })
    );
  });

  it("blocks splits with too few rows or an invalid percentage", async () => {
    mocks.inspect.mockResolvedValue({ rows: 1 });
    render(
      <NewDatasetDialog
        initialFiles={[new File(["a"], "one.csv")]}
        onOpenChange={vi.fn()}
        open
        projectId="project"
      />
    );
    await review("one.csv");
    choose("Split rows", "Train + eval");
    expect(screen.getByRole("alert").textContent).toContain("At least two rows");
    const create = screen.getByRole("button", { name: "Create datasets" }) as HTMLButtonElement;
    expect(create.disabled).toBe(true);
    fireEvent.change(screen.getByRole("spinbutton", { name: "Data split" }), {
      target: { value: "" },
    });
    expect(screen.getByRole("alert").textContent).toContain("1 to 99");
    expect(create.disabled).toBe(true);
    choose("Split rows", "Keep together");
    expect(screen.queryByRole("spinbutton", { name: "Data split" })).toBeNull();
    expect(
      (screen.getByRole("button", { name: "Create dataset" }) as HTMLButtonElement).disabled
    ).toBe(false);
  });
});
