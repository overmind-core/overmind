from dataclasses import dataclass


@dataclass(frozen=True)
class Specialty:
    name: str
    icon: str
    instructions: str
    writes: frozenset[str] = frozenset()

    workspace: bool = True

    def can_write(self, operation):
        if operation == "execute_workspace":
            return self.workspace
        return (
            operation in {"publish_graph_interpretation", "cancel_workspace"}
            or operation in self.writes
        )


SPECIALTIES = {
    "tracing": Specialty(
        "Tracing",
        "observability",
        "Investigate signals and observed workload behavior. Return exact source receipts, attribution, affected and control scope, and unresolved facts. Use the trace-investigation procedure when needed. Distinguish model behavior from infrastructure failures.",
    ),
    "data": Specialty(
        "Data",
        "dataset",
        "Prepare immutable usable data from authorized sources. Deliver published versions, source ancestry, validated targets, independent partitions and consumer fit. Use the dataset-preparation procedure and native Workshop for semantic assembly. Report evidenced gaps.",
        frozenset(
            {
                "sync_connector",
                "assemble_dataset",
                "capture_selection",
                "capture_signal_traces",
                "prepare_dataset",
                "partition_dataset",
            }
        ),
    ),
    "training": Specialty(
        "Training",
        "finetuning",
        "Use only train_model. Return a pinned plan for proposals, a verified job for launch requests, and a retained checkpoint for completed training. Request Data preparation if the published cell is unsuitable. Select scale from measured behavior and verified cases. Use the model-training procedure. A checkpoint alone does not establish improvement.",
        frozenset({"train_model"}),
        workspace=False,
    ),
    "benchmarking": Specialty(
        "Benchmarking",
        "eval",
        "Design and execute authorized comparisons with matched cases, evidenced participants and truthful coverage. Use existing scores for inspection requests. Follow the model-evaluation procedure and return exact run receipts and measured uncertainty.",
        frozenset(
            {
                "propose_evaluation",
                "publish_evaluation_set",
                "evaluate",
                "repair_evaluation_cells",
                "benchmark_checkpoint",
            }
        ),
    ),
}
