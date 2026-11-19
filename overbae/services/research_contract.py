from typing import Any, Literal
from uuid import UUID

from pydantic import Field, model_validator

from agent_runtime.contracts import Contract
from agent_runtime.tool_contract import Operation, ToolDefinition
from overbae.services.evaluation_contract import InferenceSettings, PromptParticipant
from overbae.services.experiment_asset_contract import (
    AssetRequest,
    CandidateDefinition,
    ComponentDefinition,
    ComponentRequest,
    PredictionRequest,
    ScoreRequest,
    SuiteDefinition,
)
from overbae.services.experiment_contract import Block, Connection, Document, Output
from overbae.services.training_campaign_contract import (
    CampaignDecision,
    CampaignRequest,
    GenerationQualification,
    TrialProposal,
)


class ResearchBudget(Contract):
    max_seconds: int = Field(default=14400, ge=60, le=2592000)
    max_agents: int = Field(default=6, ge=2, le=16)
    max_concurrent_agents: int = Field(default=3, ge=1, le=8)
    max_depth: int = Field(default=1, ge=1, le=1)
    max_model_calls: int = Field(default=120, ge=1, le=1000)
    workspace_seconds: int = Field(default=3600, ge=60, le=14400)


class ResearchRequest(Contract):
    request_key: str = Field(min_length=1, max_length=100)
    objective: str = Field(min_length=1, max_length=16000)
    capability: UUID | None = None
    task: dict = Field(default_factory=dict)
    acceptance: dict = Field(default_factory=dict)
    context_roots: list[str] = Field(default_factory=list, max_length=30)
    sealed_cells: list[UUID] = Field(default_factory=list, max_length=30)
    constraints: dict = Field(default_factory=dict)
    budget: ResearchBudget = Field(default_factory=ResearchBudget)

    @model_validator(mode="after")
    def task_semantics(self):
        if self.capability is None and not self.task:
            raise ValueError("Select a capability or supply a task specification")
        examples = self.acceptance.get("serving_examples", [])
        parsed = [ServingExample.model_validate(example) for example in examples]
        if len(parsed) > 20 or len({example.id for example in parsed}) != len(parsed):
            raise ValueError("Supply at most twenty uniquely named serving examples")
        return self


class ServingExample(Contract):
    id: str = Field(min_length=1, max_length=100)
    cell: UUID
    cell_fingerprint: str = Field(pattern="^[a-f0-9]{64}$")
    input_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    row: int = Field(ge=0)
    input_path: list[str] = Field(default_factory=list, max_length=10)
    requirements: list[str] = Field(min_length=1, max_length=20)


class Explore(Contract):
    model_config = {
        "json_schema_extra": {
            "allOf": [
                {
                    "if": {"properties": {"operation": {"enum": ["read", "contracts"]}}},
                    "then": {"properties": {"cursor": {"type": "null"}}},
                },
                {
                    "if": {"properties": {"offset": {"minimum": 1}}, "required": ["offset"]},
                    "then": {
                        "required": ["fingerprint"],
                        "properties": {"fingerprint": {"type": "string"}},
                    },
                },
            ]
        }
    }
    operation: Literal["catalog", "contracts", "search", "traverse", "read", "partitions"]
    kind: str | None = None
    reference: str | None = Field(default=None, max_length=400)
    query: str = Field(default="", max_length=200)
    direction: Literal["incoming", "outgoing", "both"] = "both"
    relationship: str | None = Field(default=None, max_length=64)
    cursor: str | None = Field(
        default=None,
        max_length=4000,
        description="Opaque next_cursor from search/traverse only. For read/contracts use the returned continuation, never a cursor.",
    )
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)
    length: int = Field(default=4000, ge=100, le=6000)
    fingerprint: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    path: str = Field(
        default="",
        max_length=500,
        description="Optional JSON Pointer selecting one field or schema within a read/contracts result.",
    )

    @model_validator(mode="after")
    def exact_reads(self):
        if self.operation in {"read", "traverse"} and not self.reference:
            raise ValueError("Supply an exact graph reference")
        if self.operation in {"read", "contracts"} and self.offset and not self.fingerprint:
            raise ValueError("Continue reading with the returned fingerprint")
        if self.operation in {"read", "contracts"} and self.cursor:
            raise ValueError(
                "read/contracts use offset and fingerprint, not cursor; use the returned continuation"
            )
        return self


class Source(Contract):
    cell: UUID
    offset: int = Field(default=0, ge=0)
    limit: int = Field(
        default=20,
        ge=1,
        le=100,
        description="Maximum records. Large records shorten the page; follow next_offset without guessing the next position.",
    )
    export: bool = Field(
        default=False,
        description="Export this exact cell into the workspace; leave original null for cell rows.",
    )
    original: str | None = Field(
        default=None,
        pattern="^[a-f0-9]{64}$",
        description=(
            "Optional original-file ID from a prior inspect_source response's originals list. "
            "This is not the cell fingerprint. Leave null to inspect or export the cell."
        ),
    )


class Workspace(Contract):
    operation: Literal["python", "read", "write", "status", "interrupt", "reset"]
    code: str = Field(default="", max_length=64000)
    path: str = Field(default="", max_length=512)
    text: str = Field(default="", max_length=200000)
    execution: UUID | None = None
    timeout: int = Field(default=120, ge=1, le=900)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=12000, ge=1, le=32000)


class EvidenceReference(Contract):
    kind: Literal["action", "artifact"]
    id: UUID


class Finding(Contract):
    kind: Literal["observation", "hypothesis", "decision", "question"]
    statement: str = Field(min_length=1, max_length=4000)
    evidence: list[EvidenceReference] = Field(default_factory=list, max_length=20)
    limitations: list[str] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def grounded(self):
        if self.kind in {"observation", "decision"} and not self.evidence:
            raise ValueError("Observations and decisions require retained evidence")
        return self


class Deliverable(Contract):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal[
        "code", "report", "benchmark", "model", "training_plan", "evaluation", "data", "finding"
    ]
    acceptance: str = Field(min_length=1, max_length=2000)


class DeliverableResult(Contract):
    name: str = Field(min_length=1, max_length=100)
    artifacts: list[UUID] = Field(
        default_factory=list,
        max_length=20,
        description="Your own retained deliverables only, also listed in finish.artifacts. Leave empty for a finding-only deliverable; reviewed candidates belong in reviewed_artifacts.",
    )
    findings: list[Finding] = Field(
        default_factory=list,
        max_length=20,
        description="Structured observations with exact action/artifact evidence. Required for finding deliverables and independent verification; top-level prose evidence does not replace these.",
    )


class Delegate(Contract):
    request_key: str = Field(min_length=1, max_length=100)
    role: Literal["data", "training", "evaluation", "runtime", "research"]
    responsibility: str = Field(min_length=1, max_length=100, pattern="^[a-z0-9][a-z0-9_-]*$")
    task: str = Field(min_length=1, max_length=12000)
    artifacts: list[UUID] = Field(default_factory=list, max_length=10)
    depends_on: list[UUID] = Field(default_factory=list, max_length=10)
    deliverables: list[Deliverable] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def unique_deliverables(self):
        if len({item.name for item in self.deliverables}) != len(self.deliverables):
            raise ValueError("Deliverable names must be unique")
        return self


class HandoffReview(Contract):
    agent: UUID
    handoff: UUID
    decision: Literal["accepted", "needs_revision", "rejected"]
    rationale: str = Field(min_length=1, max_length=4000)
    evidence: list[EvidenceReference] = Field(min_length=1, max_length=20)


class Inbox(Contract):
    operation: Literal["read", "acknowledge"]
    after: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)
    events: list[int] = Field(default_factory=list, max_length=50)


class InspectAgent(Contract):
    agent: UUID
    after: int = Field(default=0, ge=0)


class MessageAgent(Contract):
    agent: UUID
    message: str = Field(min_length=1, max_length=4000)
    artifacts: list[UUID] = Field(default_factory=list, max_length=10)


class ManageAgent(Contract):
    agent: UUID
    operation: Literal["stop", "resume"]
    reason: str = Field(min_length=1, max_length=2000)


class Note(Contract):
    text: str = Field(min_length=1, max_length=16000)


class Artifact(Contract):
    path: str = Field(min_length=1, max_length=512)
    title: str = Field(min_length=1, max_length=255)
    kind: Literal["code", "report", "benchmark", "model", "training_plan", "evaluation", "data"]
    metadata: dict = Field(default_factory=dict)


class FetchArtifact(Contract):
    artifact: UUID


class Platform(Contract):
    name: str = Field(min_length=1, max_length=80)
    arguments: dict = Field(default_factory=dict)
    describe: bool = False


class Workshop(Contract):
    operation: Literal["prepare", "inspect"]
    source_cell: UUID | None = None
    objective: str = Field(default="", max_length=8000)
    downstream_context: str = Field(default="", max_length=4000)
    task: UUID | None = None


class Package(Contract):
    path: str = Field(default="", max_length=512)
    describe: bool = False


class InspectAction(Contract):
    action: UUID
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=12000, ge=1, le=32000)


class History(Contract):
    query: str = Field(default="", max_length=300)
    tool: str = Field(default="", max_length=80)
    state: Literal["", "pending", "running", "completed", "failed", "unknown", "denied"] = ""
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=20)


class Campaign(Contract):
    operation: Literal[
        "create",
        "runtime",
        "program",
        "propose",
        "retry_preparation",
        "inspect",
        "experiment",
        "select",
        "qualify",
        "stop",
    ]
    campaign: UUID | None = None
    arguments: dict = Field(default_factory=dict)
    describe: bool = False


class Benchmark(Contract):
    operation: Literal["catalog", "run", "inspect", "stop"]
    evaluation: UUID | None = None
    detail: bool = Field(
        default=False,
        description="Inspect full retained results and rate cards; default returns per-model metrics, coverage, hashes and cost estimates.",
    )
    phase: Literal["development", "final"] = "development"
    cell: UUID | None = None
    name: str = Field(default="Model comparison", max_length=255)
    participants: list[PromptParticipant] = Field(default_factory=list, max_length=4)
    baseline: str = Field(
        default="",
        max_length=48,
        description="The key of one supplied participant. Required when participants are explicit.",
    )
    max_seconds: int = Field(default=1800, ge=180, le=14400)
    inference: InferenceSettings = Field(default_factory=InferenceSettings)
    generation: GenerationQualification | None = None

    @model_validator(mode="after")
    def baseline_participant(self):
        if (
            self.operation == "run"
            and self.participants
            and self.baseline not in {participant.key for participant in self.participants}
        ):
            raise ValueError("Choose one of the participants as the baseline")
        return self


class Serving(Contract):
    execution_seconds: int = Field(
        default=600, ge=30, le=600, description="Maximum execution time for a deployment request."
    )
    ttl_seconds: int = Field(
        default=3600,
        ge=180,
        le=3600,
        description="Serving lease duration, bounded by the flow deadline.",
    )
    max_requests: int = Field(
        default=1,
        ge=1,
        le=100,
        description="Initial serving request allocation; additional requests retain their own receipts.",
    )
    operation: Literal["deploy", "retry", "inspect", "infer", "stop"]
    campaign: UUID | None = None
    deployment: UUID | None = None
    messages: list[dict] = Field(default_factory=list, max_length=20)
    decisions: list[dict] = Field(default_factory=list, max_length=16)
    max_tokens: int = Field(default=512, ge=1, le=4096)
    enable_thinking: bool = False
    example: str | None = Field(default=None, max_length=100)


class Review(Contract):
    operation: Literal["facts", "data", "definition", "report", "inference"]
    artifact: UUID | None = None
    inference: UUID | None = None
    retry: bool = False


class UserQuestion(Contract):
    id: str = Field(min_length=1, max_length=80)
    question: str = Field(min_length=1, max_length=500)
    options: list[str] = Field(default_factory=list, max_length=6)
    multi_select: bool = False

    @model_validator(mode="after")
    def valid_options(self):
        if any(not value.strip() or len(value) > 200 for value in self.options) or len(
            set(self.options)
        ) != len(self.options):
            raise ValueError("Options must be unique, nonempty and at most 200 characters")
        return self


class AskUser(Contract):
    questions: list[UserQuestion] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def unique_questions(self):
        if len({item.id for item in self.questions}) != len(self.questions):
            raise ValueError("Question IDs must be unique")
        return self


class Wait(Contract):
    reason: str = Field(min_length=1, max_length=2000)
    seconds: int = Field(default=30, ge=5, le=600)


class RequestScope(Contract):
    mode: Literal["edit", "continue"] = Field(
        description="edit changes saved configuration only. continue performs analysis, data preparation/transformation or execution within the latest user request. Preparing data for training does not authorize a training run."
    )


class NodeChange(Contract):
    node: str = Field(min_length=1, max_length=100)
    path: list[str] = Field(
        min_length=1,
        max_length=12,
        description="Field path within the node, e.g. [config, model, model]. Existing parent objects are required.",
    )
    value: Any


class Experiment(Contract):
    delivery: Literal["outputs", "definition"] = Field(
        default="outputs",
        description="For plan/revise: definition retains the exact edited flow as the deliverable for an edit-only request. Outputs means the request requires execution. This choice does not change user acceptance.",
    )
    reuse_run: UUID | None = Field(
        default=None,
        description="Optional settled flow run whose unchanged immutable data, verified model checkpoints and development measurements may be reused. Changed dependencies and rerun_from invalidate reuse. Serving and final qualification are never cached.",
    )
    rerun_from: list[str] = Field(
        default_factory=list,
        max_length=100,
        description="With reuse_run: force these nodes and their dependents to execute again. Changes to upstream semantics also invalidate reuse.",
    )
    operation: Literal["inspect", "plan", "revise", "patch", "run"]
    changes: list[NodeChange] = Field(
        default_factory=list,
        max_length=30,
        description="For patch only: exact node field changes. Preserves all other fields and wiring; saves a definition without executing it.",
    )
    parameters: dict = Field(default_factory=dict)
    max_seconds: int = Field(default=3600, ge=60, le=86400)
    revision: int | None = Field(
        default=None,
        ge=1,
        description="Current experiment revision from the task packet or inspect; required for plan, revise and execution.",
    )
    document: Document | None = None
    nodes: list[Block] | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="For revise: add or replace only these nodes by ID, preserving all other nodes. Prefer this to resending the complete document.",
    )
    remove_nodes: list[str] = Field(
        default_factory=list,
        max_length=100,
        description="For revise: remove obsolete node IDs and their connections. Preserve the IDs of stages you are updating; adding a new ID does not replace an old draft.",
    )
    edges: list[Connection] | None = Field(
        default=None,
        max_length=250,
        description="For revise: replace connections when supplied; omit to preserve existing wiring. Validated with the complete merged graph.",
    )
    outputs: dict[str, Output] | None = Field(
        default=None,
        max_length=30,
        description="For revise: replace declared output bindings alongside changed nodes/edges; omit to preserve existing outputs.",
    )
    note: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def complete_plan(self):
        if self.operation == "patch":
            if (
                not self.changes
                or self.document is not None
                or self.nodes is not None
                or self.edges is not None
                or self.outputs is not None
                or self.remove_nodes
            ):
                raise ValueError("Patch requires changes only, with the expected revision")
        elif self.changes:
            raise ValueError("Use changes only with patch")
        if (
            self.nodes is not None
            or self.edges is not None
            or self.outputs is not None
            or self.remove_nodes
        ):
            if self.operation != "revise" or self.document is not None:
                raise ValueError(
                    "Use nodes/edges/remove_nodes only for revise, without a complete document"
                )
            if self.nodes and len({node.id for node in self.nodes}) != len(self.nodes):
                raise ValueError("Updated node identities must be unique")
            if set(self.remove_nodes) & {node.id for node in self.nodes or []}:
                raise ValueError("Do not update and remove the same node")
        if self.operation != "inspect" and self.revision is None:
            raise ValueError(
                "Supply the current experiment revision from the task packet or experiment.inspect"
            )
        if self.operation != "plan":
            return self
        if self.document is None or not self.document.outputs:
            raise ValueError("Supply the complete connected draft with its typed output bindings")
        nodes = {node.id: node for node in self.document.nodes}
        covered = {output.node for output in self.document.outputs.values()}
        invalid = sorted(
            identifier
            for identifier in covered
            if identifier not in nodes or nodes[identifier].kind in {"data", "model"}
        )
        if invalid:
            raise ValueError(
                f"Plan outputs must reference output-producing stages: {', '.join(invalid)} "
                "are missing or are source inputs. Bind outputs to processing or publication ports."
            )
        while True:
            ancestors = covered | {
                edge.source for edge in self.document.edges if edge.target in covered
            }
            if ancestors == covered:
                break
            covered = ancestors
        if covered != set(nodes):
            raise ValueError(
                "Every draft node must contribute to a declared output. "
                f"Connect or remove unused stages: {', '.join(sorted(set(nodes) - covered))}. "
                "Connect source inputs to the stages that consume them; do not declare sources as outputs."
            )
        if not self.document.edges:
            raise ValueError("Connect the source inputs through to the declared outputs")
        return self


class Finish(Contract):
    delivery: Literal["outputs", "definition"] = Field(
        default="outputs",
        description="Use definition for editing/planning without execution. Scoped field edits complete from their verified patch receipts; broader authored definitions require the current native artifact and independent verification.",
    )
    outcome: Literal["completed", "unmet", "blocked"]
    summary: str = Field(min_length=1, max_length=8000)
    artifacts: list[UUID] = Field(default_factory=list, max_length=50)
    evidence: list[str] = Field(default_factory=list, max_length=50)
    limitations: list[str] = Field(default_factory=list, max_length=30)
    retry: bool = False
    deliverables: list[DeliverableResult] = Field(default_factory=list, max_length=10)
    reviewed_artifacts: list[UUID] = Field(
        default_factory=list,
        max_length=50,
        description="For independent evaluators: exact candidate artifacts authored by another agent. Exclude your own verification report. Cite each candidate in deliverables[].findings[].evidence.",
    )
    reviewed_campaigns: list[UUID] = Field(
        default_factory=list,
        max_length=20,
        description="For independent evaluators: settled campaigns you assessed, with structured observations in deliverables[].findings and verification_verdict. Failed, stopped or exhausted campaigns accept only failed/insufficient verdicts; passed requires completed campaigns.",
    )
    verification_verdict: Literal["passed", "failed", "insufficient"] | None = None


class NoArguments(Contract):
    pass


class ProgramArguments(Contract):
    path: str = Field(min_length=1, max_length=512)


class TrialArguments(Contract):
    trial: UUID


class QualificationArguments(Contract):
    retry: bool = False


def platform_schema(operation=None):
    # Platform services import request contracts from this module.
    from overbae.services import research_services

    return research_services.tool_schema([operation] if operation else research_services.OPERATIONS)


def platform_effect(arguments):
    # Platform services import the request contracts declared here.
    from overbae.services import research_services

    return "read" if arguments.get("name") in research_services.READS else "mutation"


TOOLS = {
    "request_scope": ToolDefinition(
        request=RequestScope,
        description="Resolve the current request's scope before acting. Use edit only to change saved configuration. Use continue to inspect/analyse data, author and execute transformations, run work or repair execution. Missing transformation details require investigation or a user question, not edit-only scope. Historical goals do not authorize work beyond the current request.",
        returns="Request scope and permitted native operations.",
    ),
    "asset": ToolDefinition(
        request=AssetRequest,
        description="Publish and discover immutable candidate, component and benchmark-suite assets. Use list to find an existing asset, inspect for its exact definition, and publish to retain a new revision.",
        returns="Immutable asset identity, kind, fingerprint and definition, or available asset records. Publishing creates a revision; listing and inspection do not execute it.",
        operations={
            "list": Operation(required=(), effect="read"),
            "inspect": Operation(required=("asset",), effect="read"),
            "publish": Operation(required=("kind", "name", "definition")),
        },
        definition_types={
            "candidate": CandidateDefinition,
            "component": ComponentDefinition,
            "suite": SuiteDefinition,
        },
    ),
    "component": ToolDefinition(
        request=ComponentRequest,
        description="Execute a retained component in the isolated runtime, or validate retained JSON inputs against a schema. Outputs remain authored artifacts and do not grant native model or evaluation authority.",
        returns="Validation evidence or execution identity with retained outputs. An admitted execution may still be running.",
        operations={
            "run": Operation(required=("component",), effect="submission"),
            "validate": Operation(required=("schema", "inputs"), effect="read"),
        },
    ),
    "prediction": ToolDefinition(
        request=PredictionRequest,
        description="Run an immutable candidate on exact development inputs without a scorer. Inspect/resume retains completed rows; unknown provider outcomes are never replayed. Catalogue, recorded-tool agent and isolated component adapters are supported. Selected checkpoints use native benchmark.run.",
        returns="Prediction-set identity, execution state, source coverage and retained outputs. Resume continues the same set; it does not regenerate completed rows.",
        operations={
            "run": Operation(required=("candidate", "cell"), effect="submission"),
            "inspect": Operation(required=("prediction_set",), effect="read"),
            "resume": Operation(required=("prediction_set",)),
            "cancel": Operation(required=("prediction_set",)),
        },
    ),
    "score": ToolDefinition(
        request=ScoreRequest,
        description="Score retained predictions against an immutable benchmark suite without running the candidate again. Exact source coverage, errors and acceptance remain visible.",
        returns="Evaluation identity, state and measured scores linked to the prediction set and suite. No new candidate inference.",
        operations={
            "run": Operation(required=("prediction_set", "suite"), effect="submission"),
            "inspect": Operation(required=("evaluation",), effect="read"),
            "cancel": Operation(required=("evaluation",)),
        },
    ),
    "benchmark": ToolDefinition(
        request=Benchmark,
        description="Use catalog before selecting native Modal participants; it returns supported foundations ordered by size, independently of the training catalogue. Run a bounded native Modal comparison without fitting a model. Supply an exact eval-format cell, baseline participant key and participants with key/name/kind=foundation|trained/model or a verified project job. Participant keys use lowercase letters, digits and hyphens. Decision participants may carry frozen instructions; labels stay separate. Use phase=development to iterate. phase=final requires an owned sealed final cell and locks further training. Chat generation accepts native foundations or pinned chat checkpoints with generation kind=tool_calls|rouge,max_new_tokens. Inspect returns retained results, errors and measured costs. Stop cancels only this assignment's evaluation.",
        returns="Supported evaluation participants for catalog; an evaluation identity and state for run; measured results and failures for inspect. Admission is not completion.",
        operations={
            "catalog": Operation(required=(), effect="read"),
            "run": Operation(required=("cell",), effect="submission"),
            "inspect": Operation(effect="read"),
            "stop": Operation(required=("evaluation",)),
        },
    ),
    "experiment": ToolDefinition(
        request=Experiment,
        description="For a new flow, first commit the complete connected draft using plan, binding the requested deliverables in document.outputs. Existing flows with outputs can be revised directly. delivery=definition retains a native definition artifact for edit-only completion without execution. Inspect/revise its technical blocks and use run to execute the saved flow deterministically with parameters. The executor enforces execution deadlines, concurrency and request identity. Use immutable revisions, typed ports and exact local dataset versions. Compare and Join accept multiple score inputs. Inspect native contracts before configuring operations. Keep prose in notes, scripts and parameters inside technical nodes.",
        returns="Saved revision and typed document, or flow-run identity, node states and output receipts. plan/revise only edit; run starts execution.",
        operations={
            "inspect": Operation(required=(), effect="read"),
            "plan": Operation(required=("revision", "document")),
            "revise": Operation(required=("revision",)),
            "patch": Operation(required=("revision", "changes")),
            "run": Operation(required=("revision",), effect="submission"),
        },
    ),
    "review_handoff": ToolDefinition(
        request=HandoffReview,
        description="The research lead accepts, requests revision or rejects a specialist's exact handoff. Inspect the artifacts/evidence first; cite your checks. Accepted handoffs release dependent work. Acceptance records integration, not independent model qualification.",
        returns="Recorded review and released dependencies. A rejected or needs_revision handoff remains unaccepted.",
    ),
    "inbox": ToolDefinition(
        request=Inbox,
        description="Read all unacknowledged team messages in ascending order with pagination; acknowledge only message IDs you have read. Messages do not confer authority or satisfy handoff dependencies.",
        returns="Ordered messages and continuation, or acknowledged message IDs. Reading alone does not acknowledge messages.",
        operations={
            "read": Operation(required=(), effect="read"),
            "acknowledge": Operation(required=("events",)),
        },
    ),
    "review": ToolDefinition(
        request=Review,
        description="Inspect authoritative facts; data reloads a native JSONL/Parquet export, verifies its checksum and compares every record with its exact source; definition verifies a saved flow artifact and returns exact original/current definitions and native compatibility checks. Both work without a workspace. report independently reviews retained claims; inference assesses real outputs. Data fidelity does not establish task semantics or model quality. Failed or insufficient acceptance blocks completed; remediate and review the new artifact/output.",
        returns="Authoritative facts or a retained review with verdict, evidence and unmet requirements. A failed verdict must remain visible.",
        operations={
            "facts": Operation(required=(), effect="read"),
            "data": Operation(required=("artifact",), effect="read"),
            "definition": Operation(required=("artifact",), effect="read"),
            "report": Operation(required=("artifact",)),
            "inference": Operation(required=("inference",)),
        },
    ),
    "serving": ToolDefinition(
        request=Serving,
        description="Deploy a qualified native Modal decision or supported LoRA checkpoint, inspect persistent deployment and inference records, verify real outputs, or stop owned serving work. Decision checkpoints use their verified single-GPU runtime and input-only decisions (state, question, kind, options); chat checkpoints require LoRA inference support and messages. Full-weight chat checkpoints are not supported. Never include labels in decisions. Check that compatibility before training when deployment is required; do not silently replace the requested task with a deployable objective. Reuse the same ready open deployment for every example; extra infer calls automatically reserve their own cold-start bound. Do not stop/retry between examples. Retry reopens a failed or closed deployment with settled provider work and a new full publication reservation. Supply example with system/developer messages only to append its exact frozen source input. Choose output length and thinking mode explicitly. Does not activate capability routing.",
        returns="Deployment or inference identity, current state, real outputs and measured usage. Inspect is read-only; other operations affect owned serving work.",
        operations={
            "deploy": Operation(required=("campaign",), effect="submission"),
            "retry": Operation(required=("campaign",)),
            "inspect": Operation(required=(), effect="read"),
            "infer": Operation(required=("deployment",), effect="submission"),
            "stop": Operation(required=("deployment",)),
        },
    ),
    "manage_agent": ToolDefinition(
        request=ManageAgent,
        description="Stop an unnecessary descendant helper, or resume a stopped helper after resolving its blocker when its deadline and call allowance still have room. Existing costs, calls, notes and limits are preserved; completed helpers cannot be rewritten.",
        returns="Current helper state and coordination options. Resume preserves prior evidence and execution limits.",
        operations={
            "stop": Operation(required=("agent",)),
            "resume": Operation(required=("agent",)),
        },
    ),
    "inspect_action": ToolDefinition(
        request=InspectAction,
        effect="read",
        description="Read a retained action's full result by identifier, with pagination after context compaction.",
        returns="Exact retained result text and next_offset. Continue with the same action ID until next_offset is null.",
    ),
    "history": ToolDefinition(
        request=History,
        effect="read",
        description="Search this assignment's retained tool results and failures after compaction or restart. Model-call transcripts and search requests are excluded unless tool=model is explicitly selected. Filter by query, tool or state and paginate. Use inspect_action on a returned receipt for full detail. Does not rerun work.",
        returns="Matching action receipts and next_offset. Read a receipt with inspect_action rather than repeating the original work.",
    ),
    "explore_context": ToolDefinition(
        request=Explore,
        description="Query durable project knowledge without loading it into the prompt. catalog lists indexed kinds; search returns identities; traverse follows typed relationships in either direction; read pages exact facts with fingerprint-checked continuation. contracts with kind=tools searches native tools; kind=tool:<name> returns operation schemas, return contracts and current availability. Other kinds return compact component interfaces and exact read requests for configuration/argument schemas, objective-specific monitoring, binding formats and dataset consumers (select kind); partitions returns permitted retained input partitions. Follow returned continuation payloads for read/contracts; only search/traverse use opaque cursors. Reads refresh native records; final data remains sealed. Available before planning.",
        returns="Project identities, relationships or facts with exact continuation instructions. Graph references are not interchangeable with cell or job UUIDs.",
        operations={
            "catalog": Operation(required=(), effect="read"),
            "contracts": Operation(required=(), effect="read"),
            "search": Operation(required=()),
            "traverse": Operation(required=("reference",)),
            "read": Operation(required=("reference",), effect="read"),
            "partitions": Operation(required=()),
        },
    ),
    "inspect_source": ToolDefinition(
        request=Source,
        description="Read the actual schema and exact rows of an approved dataset; do not infer native fields from its title. Export approved cells into the workspace to investigate and author transformations before planning. Exports retain the source fingerprint and row identities.",
        effect_factory=lambda args: (
            "workspace" if args.get("export") or args.get("original") else "read"
        ),
        returns="Cell identity, fingerprint, schema, requested rows and next_offset; exports additionally return an immutable workspace path.",
    ),
    "workspace": ToolDefinition(
        request=Workspace,
        description="Persistent Python kernel, files and shell via subprocess. Submit code; poll execution receipts. Read/write are bounded. Network and provider credentials are unavailable; use platform tools for external effects.",
        returns="Execution receipt and state for python/status; file text and continuation for read; write confirmation for write. Running Python is not a completed result.",
        operations={
            "python": Operation(required=("code",), effect="workspace"),
            "read": Operation(required=("path",)),
            "write": Operation(required=("path", "text"), effect="workspace"),
            "status": Operation(required=("execution",)),
            "interrupt": Operation(required=("execution",)),
            "reset": Operation(required=()),
        },
    ),
    "delegate": ToolDefinition(
        request=Delegate,
        description="The research lead assigns a bounded specialist task with a unique responsibility, exact deliverables and optional predecessor agents. Independent tasks run in parallel; dependencies wait for accepted handoffs. Each specialist has its own workspace and shares this assignment's execution limits. Specialists propose work; the lead admits platform mutations.",
        returns="Helper identity, responsibility and state. The helper runs asynchronously and returns a reviewable handoff.",
    ),
    "inspect_agent": ToolDefinition(
        request=InspectAgent,
        effect="read",
        description="Inspect a helper's status, new actions, findings and artifact references.",
        returns="Helper state, actions, findings and artifact identities. This is not a native training-job status.",
    ),
    "message_agent": ToolDefinition(
        request=MessageAgent,
        description="Queue a durable finding or question for an active teammate. Does not change their task or authority. If the recipient finishes concurrently, returns delivery=not_delivered with their current coordination action. Review submitted handoffs first; the independent evaluator can resume after review, while completed specialist tasks require a new bounded delegation.",
        returns="Durable delivery receipt or not_delivered with current recipient state. Does not restart a finished teammate.",
    ),
    "remember": ToolDefinition(
        request=Note,
        description="Replace your concise working notebook: evidence, hypotheses, decisions, failed approaches, open questions and next actions. Full receipts remain retained.",
        returns="Saved notebook confirmation. Notes do not count as verified evidence.",
    ),
    "retain_artifact": ToolDefinition(
        request=Artifact,
        description="Retain a workspace file as an immutable deliverable. Authored metrics remain authored observations, not independent qualification.",
        returns="Immutable artifact identity, fingerprint and metadata. Retaining a file does not verify its claims.",
    ),
    "fetch_artifact": ToolDefinition(
        request=FetchArtifact,
        description="Copy an assignment artifact into your workspace without overwriting working files; use to integrate a helper's output.",
        returns="Workspace path and retained artifact identity. Does not overwrite existing working files.",
    ),
    "platform": ToolDefinition(
        request=Platform,
        effect_factory=platform_effect,
        description="Invoke a named native operation using its attached argument schema, or inspect it with describe=true. get_model_catalog discovers all training model families; get_job reads a known job; inspect_training_progress reads measured checks; dataset operations inspect, prepare or update approved data. No launch occurs during discovery.",
        returns="Native operation result with exact identities, availability, state or continuation. describe returns its schema without execution.",
        schema_factory=platform_schema,
    ),
    "workshop": ToolDefinition(
        request=Workshop,
        description="Delegate data interpretation, transformation, clean replay and publication to the native Data Workshop agent. Use prepare with an approved source_cell, objective and downstream_context describing the intended consumer, target meaning and constraints. The platform adds the request context. Available before flow planning. Inspect the returned task and wait for verified outputs before downstream work; do not reimplement its transformation in the research workspace.",
        returns="Durable Workshop task identity, state, preparation and published output identities. Completion requires verified publication, not merely a successful delegation.",
        operations={
            "prepare": Operation(required=("source_cell", "objective"), effect="submission"),
            "inspect": Operation(required=("task",), effect="read"),
        },
    ),
    "retain_pipeline": ToolDefinition(
        request=Package,
        description="Retain an authored dataset transformation ZIP from the workspace using the platform package contract. Then save and run it through platform tools.",
        returns="Retained executable package identity and validated manifest; describe returns the package contract. Retention does not launch a transformation.",
    ),
    "training": ToolDefinition(
        request=Campaign,
        description="Inspect or operate a training campaign. For a saved experiment, configure the Train node with experiment.revise; experiment.run owns launch. Outside a saved flow, create records the campaign and propose launches its first trial. get_model_catalog discovers supported models; inspect reads existing campaign evidence.",
        returns="Campaign, trial, job or decision identities and measured evidence. describe is read-only; propose/experiment may admit asynchronous training.",
        operations={
            "create": Operation(payload=CampaignRequest, injected=("request_key",)),
            "propose": Operation(
                required=("campaign",), payload=TrialProposal, effect="submission"
            ),
            "experiment": Operation(required=("campaign",), payload=CampaignDecision),
            "program": Operation(required=("campaign",), payload=ProgramArguments),
            "select": Operation(required=("campaign",), payload=TrialArguments),
            "retry_preparation": Operation(required=("campaign",), payload=TrialArguments),
            "qualify": Operation(
                required=("campaign",), payload=QualificationArguments, effect="submission"
            ),
            "runtime": Operation(required=("campaign",), payload=NoArguments),
            "inspect": Operation(required=("campaign",), payload=NoArguments),
            "stop": Operation(required=("campaign",), payload=NoArguments),
        },
    ),
    "ask_user": ToolDefinition(
        request=AskUser,
        description="Ask one to three concise questions when a user decision or missing fact blocks progress. Offer short options where useful; free text is always available. This pauses the lead until the user replies. Do not use for routine implementation decisions or facts available in the project. Call alone, after completing any independent work.",
        returns="Retained questions and awaiting_answer state. The reply arrives as a user message.",
    ),
    "wait": ToolDefinition(
        request=Wait,
        description="Yield while asynchronous work continues. New observations wake the assignment; no model call is charged merely to poll unchanged work.",
        returns="Waiting state and wake conditions. The harness resumes on new evidence rather than repeated model polling.",
    ),
    "finish": ToolDefinition(
        request=Finish,
        description="Deliver retained artifacts and evidence. A completed process alone does not establish task success. Finish refuses pending work; helpers finish only their own task. retry=true can retry an insufficient acceptance review with a separate reserved attempt; a valid failed verdict requires remediation.",
        returns="Recorded task outcome and acceptance evidence, or a rejection explaining unmet requirements. Completed tool execution does not imply accepted task completion.",
    ),
}
