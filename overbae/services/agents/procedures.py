from dataclasses import dataclass

from overbae.core.utils import fingerprint


@dataclass(frozen=True)
class Procedure:
    id: str
    title: str
    summary: str
    role: str
    operations: tuple[str, ...]
    body: str
    source_kinds: tuple[str, ...]

    def metadata(self):
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "role": self.role,
            "operations": list(self.operations),
            "fingerprint": fingerprint(self.body),
        }


PROCEDURES = (
    Procedure(
        "trace-investigation",
        "Investigate observed behavior",
        "Attribute requests, model decisions and tool outcomes to exact source evidence.",
        "tracing",
        (
            "inspect_workload",
            "inspect_trace_evidence",
            "select_trace_cases",
            "read_project_records",
        ),
        """Measure affected and successful control sessions before diagnosing a behavior. Use a scoped inspect_workload read with include_tool_outcomes to join model decisions to executed tools. Attribute the serving incumbent from nested model spans, keeping requested and served identities distinct. Missing attribution remains unknown. Capture measured outcome groups and model_actions to inspect requests, tool contracts and execution receipts. Distinguish a model mistake from a valid call that failed in its environment.

For current behavior, use registered_diagnostics_only and inspect current parser results for originals and recoveries separately. Historical completions rejected today are not valid targets. Successful controls can be selected by tool, state=completed and current_argument_status=accepted. Verify each action against its original request. A parser pass proves neither authorization nor task correctness. Use check_captured_tool_arguments and check_research_tool_arguments to measure current argument acceptance without executing the tools. If historical rejects now parse, a schema-repair hypothesis requires different source evidence.

Return source receipts, role/service, observed tool, time window, independent sessions, control coverage and unresolved attribution. Tracing can complete an investigation before labels exist; a downstream Data assignment determines whether the evidence supports useful supervision. For a collection, enumerate members from its receipt and inspect batches before sampling individual payloads. Create a retained report with execute_workspace when a saved artifact is required.""",
        source_kinds=("trace", "observed_span", "capability", "signal", "deployment"),
    ),
    Procedure(
        "dataset-preparation",
        "Prepare evidence-backed data",
        "Assemble qualified rows with source ancestry, independent splits and consumer fit.",
        "data",
        (
            "assemble_dataset",
            "prepare_dataset",
            "partition_dataset",
            "inspect_dataset_contract",
            "read_project_records",
            "query_dataset_version",
        ),
        """Inspect full source examples and successful controls from independent sessions as well as failures. Use query_dataset_version with describe_column to inspect fields. A compacted receipt supports value_path for exact page readback. Pin sources and fingerprints; do not infer labels from a failed outcome alone.

Use prepare_dataset when the exact transformation is known. When assembly or suitability requires judgment, delegate to the native Workshop with assemble_dataset, passing the objective, measured workload scope, evidence and controls. Workshop can capture independent cases within inherited read/capture authority, establish defensible reference targets and publish qualified rows. Correct actions may support imitation; observed outcomes may support a predictor. Keep outcome fields out of predictor inputs. A source without labels is a starting point, not a validated training set.

Establish the labeling rule and validate real targets before partition_dataset seals the final rows. Split by independent source/session before augmentation or tuning. Generate synthetic training rows only from training seeds, retain parent identity and generation method, and verify targets independently. Preserve labels and group assignments when changing representation. Size a pilot from independent evidence and report uncertainty.

Inspect the published training member with inspect_dataset_contract. Publication checks and model_context_fit must support the actual consumer. If matching_foundations is zero, revise the input representation before choosing a foundation. A format pass alone does not establish trainability. Deliver version, fingerprint, fit, partitions and measured coverage; return exact source-backed gaps if supervision cannot be established.""",
        source_kinds=("dataset", "cell"),
    ),
    Procedure(
        "model-training",
        "Train a qualified candidate",
        "Select supported foundations and recipes from validated data and measured behavior.",
        "training",
        (
            "train_model",
            "inspect_dataset_contract",
            "read_project_records",
            "search_training_models",
            "estimate_training_plan",
        ),
        """Distinguish the observed product incumbent from the trainable starting model. Select a compatible supported foundation if the serving model cannot be trained. Inspect dataset publication checks and model_context_fit before dispatch. If no foundation fits, request a representation revision from Data; preserve labels and independent source groups.

Choose model size, training volume and recipe from distinct affected/control sessions, failure types, verified target behavior and consumer constraints. Do not substitute row count for independent evidence. Keep held-out real sessions frozen before augmentation or tuning. A failed preparation attempt is evidence for revising the hypothesis, not permission to bypass qualification.

Use the admitted job and retained provider identity for observation and recovery; never resubmit an unknown acknowledgement. Return the exact job, checkpoint, base model, source version and measured training outcome. A checkpoint establishes training completion, not improvement. Comparing it with its own base on the same held-out cases requires evaluation authority; otherwise retain the checkpoint and identify the unmeasured outcome.""",
        source_kinds=("dataset", "cell"),
    ),
    Procedure(
        "model-evaluation",
        "Evaluate comparable behavior",
        "Use paired cases, an evidenced incumbent and measured coverage for model claims.",
        "benchmarking",
        (
            "evaluate",
            "benchmark_checkpoint",
            "propose_evaluation",
            "inspect_evaluation_scores",
            "inspect_dataset_contract",
            "inspect_product_comparisons",
            "inspect_evaluation_set",
            "query_dataset_version",
            "inspect_workload",
            "read_project_records",
            "search_inference_models",
        ),
        """Inspect existing scores before starting work. Reuse the measured grading reference and generation strategy for the same cases. Check the exact cell with inspect_dataset_contract before changing the grading mode. An inspection request uses retained runs. Start evaluation only within the triggering objective's authority. Establish the serving incumbent from workload evidence and distinguish it from a training foundation. Pin identical independent real cases, criteria and participant identities. Freeze held-out cases before model selection or tuning.

When a captured cell has fit.criteria_eval.ok, its evaluate parameters already support a paired rubric comparison; reuse them unless the goal requires another cohort. Data suitability and reference targets must be evidenced. Synthetic training examples do not replace an independent real evaluation set. Compare a checkpoint with its own base on the same cases.

Inspect per-participant rows, failures and scores. One model's score cannot stand in for a missing participant. Report paired coverage, actual provider identities, missing outcomes and uncertainty. A partial or failed run is not a completed comparison. Reconcile retained job receipts rather than dispatching duplicate work. Return exact run and score evidence and a bounded report when requested.""",
        source_kinds=("model", "evaluation_run", "evaluation_set", "training_run", "checkpoint"),
    ),
)


def visible(caller):
    from overbae.services.platform_operations import OPERATIONS  # The registry includes procedures.

    role = caller.task.agent.specialty if caller.task and caller.task.agent_id else None
    return [
        procedure
        for procedure in PROCEDURES
        if (not role or role == procedure.role)
        and any(
            name in OPERATIONS and OPERATIONS[name].allowed(caller) for name in procedure.operations
        )
    ]
