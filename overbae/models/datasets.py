import uuid

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.db import models

from .leases import Leased


class Dataset(models.Model):
    """A source and a linear chain of cells. Every cell is a version of the
    table; rows live only as Parquet under the media volume. The intent and
    the capability are fixed by the first use."""

    class SourceKind(models.TextChoices):
        PENDING = "pending"
        FILE = "file"
        TRACES = "traces"
        LLM_CALLS = "llm_calls"

    class Intent(models.TextChoices):
        TRAIN = "train"
        EVAL = "eval"
        PENDING = "pending"

    class TrainFormat(models.TextChoices):
        SFT = "sft"
        DECISION = "decision"

    class State(models.TextChoices):
        LANDING = "landing"
        IDLE = "idle"
        RUNNING = "running"
        ERROR = "error"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        "overbae.Project", on_delete=models.CASCADE, related_name="datasets"
    )
    ocr_languages = models.JSONField(default=list, db_default=[], blank=True)
    name = models.CharField(max_length=255)
    brief = models.TextField(blank=True, default="")
    source_kind = models.CharField(
        max_length=16, choices=SourceKind.choices, default=SourceKind.FILE
    )
    # {filename} for a file; {trace_ids} or a traces-list selection for traces.
    source_spec = models.JSONField(default=dict, blank=True)
    capability = models.ForeignKey(
        "overbae.Capability",
        on_delete=models.SET_NULL,
        related_name="datasets",
        null=True,
        blank=True,
    )
    # [{capability_id, name, score, reason}] best first, computed at landing.
    capability_rank = models.JSONField(default=list, blank=True)
    intent = models.CharField(max_length=8, choices=Intent.choices, default=Intent.PENDING)
    # Which training a train dataset is for; blank until a person or a consumer decides.
    train_format = models.CharField(max_length=8, choices=TrainFormat.choices, blank=True)
    preparation_pipeline = models.ForeignKey(
        "overbae.DatasetPipeline",
        on_delete=models.SET_NULL,
        related_name="preparations",
        null=True,
        blank=True,
    )
    # The cell consumers read; null means the last cell that ran.
    active = models.ForeignKey(
        "overbae.Cell", on_delete=models.SET_NULL, related_name="+", null=True, blank=True
    )
    state = models.CharField(max_length=12, choices=State.choices, default=State.LANDING)
    error = models.TextField(blank=True, default="")
    operation = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["project", "-created_at"]),
            models.Index(fields=["capability", "-created_at"]),
        ]

    def __str__(self):
        return self.name or str(self.id)[:8]

    @property
    def chain(self) -> list["Cell"]:
        """Every cell in position order."""
        return list(self.cells.order_by("position"))

    def prefetched_chain(self) -> list["Cell"]:
        """``chain`` from a ``prefetch_related("cells")`` cache when one exists.
        The cache does not see writes made after the prefetch."""
        cached = getattr(self, "_prefetched_objects_cache", {}).get("cells")
        return sorted(cached, key=lambda cell: cell.position) if cached is not None else self.chain

    @property
    def source(self) -> "Cell | None":
        return self.cells.filter(position=0).first()

    @property
    def active_cell(self) -> "Cell | None":
        """The chosen cell when it still stands, else the last cell that ran."""
        if self.active_id is not None:
            cell = self.cells.filter(pk=self.active_id, state=Cell.State.OK).first()
            if cell is not None:
                return cell
        return self.cells.filter(state=Cell.State.OK).order_by("-position").first()

    @property
    def frozen_before(self) -> int:
        """Positions at or below this are frozen: a used cell and everything it reads."""
        used = self.cells.filter(used_at__isnull=False).order_by("-position").first()
        return used.position if used is not None else -1

    def versions(self, *, chain: list["Cell"] | None = None) -> dict[uuid.UUID, str]:
        """Cell id → ``major.minor``. The source is 1.0; a use starts a new major."""
        out: dict[uuid.UUID, str] = {}
        major, minor = 1, 0
        for cell in self.chain if chain is None else chain:
            if cell.position == 0:
                out[cell.id] = "1.0"
                continue
            if cell.used_at is not None:
                major, minor = major + 1, 0
            else:
                minor += 1
            out[cell.id] = f"{major}.{minor}"
        return out


class DataExploration(Leased):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.CASCADE)
    name = models.CharField(max_length=255)
    request_key = models.CharField(max_length=128)
    kind = models.CharField(max_length=16)
    source_cell = models.ForeignKey(
        "overbae.Cell", on_delete=models.PROTECT, related_name="explorations"
    )
    source_fingerprint = models.CharField(max_length=64)
    config = models.JSONField(default=dict)
    report = models.JSONField(default=dict)
    output_dataset = models.ForeignKey(
        "overbae.Dataset", on_delete=models.PROTECT, null=True, related_name="derivations"
    )
    state = models.CharField(max_length=16, default="queued", db_index=True)
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "request_key"], name="unique_exploration_request"
            )
        ]


class DataPartitionPlan(Leased):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("overbae.Project", on_delete=models.CASCADE)
    name = models.CharField(max_length=255)
    request_key = models.CharField(max_length=128)
    source_cell = models.ForeignKey(
        "overbae.Cell", on_delete=models.PROTECT, related_name="partition_plans"
    )
    source_fingerprint = models.CharField(max_length=64)
    recipe = models.JSONField(default=dict)
    report = models.JSONField(default=dict)
    state = models.CharField(max_length=16, default="queued", db_index=True)
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "request_key"], name="unique_partition_request"
            )
        ]


class DataPartitionMember(models.Model):
    plan = models.ForeignKey(DataPartitionPlan, on_delete=models.CASCADE, related_name="members")
    role = models.CharField(max_length=16)
    cell = models.ForeignKey(
        "overbae.Cell", on_delete=models.PROTECT, related_name="partition_memberships"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["plan", "role"], name="unique_partition_role")
        ]


class Cell(models.Model):
    """One transformation and the frame it left. Position 0 is the source. A
    used cell is frozen; consumers PROTECT it."""

    class State(models.TextChoices):
        QUEUED = "queued"
        RUNNING = "running"
        OK = "ok"
        FAILED = "failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="cells")
    position = models.PositiveIntegerField()
    title = models.CharField(max_length=255)
    # Read-only source code retained with historical versions.
    script = models.TextField(blank=True, default="")
    note = models.CharField(max_length=512, blank=True, default="")
    state = models.CharField(max_length=8, choices=State.choices, default=State.QUEUED)
    error = models.TextField(blank=True, default="")
    rows = models.PositiveIntegerField(default=0)
    # [{name, type, null_rate}] of the frame.
    columns = models.JSONField(default=list, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True, default="")
    # When a pipeline run published this version: dataset-publication triggers read it.
    published_at = models.DateTimeField(null=True)
    # Exact input identity, retained even when a later cell selects an earlier parent.
    input_fingerprint = models.CharField(max_length=64, blank=True, default="")
    # {train: {ok, reason}, eval: {ok, reason}}
    intent_report = models.JSONField(default=dict, blank=True)
    # {ok, rows, rows_ok, reason} against the dataset's capability.
    capability_report = models.JSONField(default=dict, blank=True)
    # The numbers training planners read, and decision analytics; see measure.describe_frame.
    stats = models.JSONField(default=dict, blank=True)
    review = models.JSONField(default=dict, blank=True)
    seconds = models.FloatField(default=0.0)
    used_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["dataset", "state", "published_at", "id"], name="cell_trigger_publication"
            )
        ]
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(
                fields=["dataset", "position"], name="uniq_dataset_cell_position"
            ),
        ]

    def __str__(self):
        return f"{self.dataset_id} #{self.position} {self.title}"

    @property
    def frozen(self) -> bool:
        return self.used_at is not None or self.position <= self.dataset.frozen_before

    @property
    def ran(self) -> bool:
        return self.state == self.State.OK and bool(self.fingerprint)

    def fits(self, intent: str) -> tuple[bool, str]:
        """Whether a consumer can read this version; quality findings are advisory."""
        if intent not in (Dataset.Intent.TRAIN, Dataset.Intent.EVAL):
            return False, "The intent is still pending. Choose train or eval."
        if not self.ran:
            return False, "This cell has not run."
        shape = (self.intent_report or {}).get(intent) or {}
        if not shape.get("ok"):
            return False, str(shape.get("reason") or f"the table is not a {intent} table")
        return True, ""

    def fit(self) -> dict[str, dict]:
        """For each use, whether this version's rows fit it and why not."""
        report = self.intent_report or {}
        if not report:
            unmeasured = {"ok": False, "reason": "This version has not been measured."}
            return {use: dict(unmeasured) for use in ("sft", "decision", "eval")}
        train, evaluation = report.get("train") or {}, report.get("eval") or {}
        decision = train.get("format") == "decision"

        def use(ok, reason):
            return {"ok": bool(ok), "reason": "" if ok else str(reason or "")}

        return {
            Dataset.TrainFormat.SFT: use(
                train.get("ok") and not decision,
                train.get("reason") or "The rows are decisions, not conversations.",
            ),
            Dataset.TrainFormat.DECISION: use(
                train.get("ok") and decision,
                train.get("reason") or "The rows have no decision.",
            ),
            Dataset.Intent.EVAL: use(evaluation.get("ok"), evaluation.get("reason")),
        }


class CellPart(models.Model):
    """One immutable file of a version's rows. Versions of a dataset list the same file for
    the rows they share."""

    # No constraint: the release before deletes a version without the parts it does not know.
    cell = models.ForeignKey(
        Cell, on_delete=models.CASCADE, related_name="parts", db_constraint=False
    )
    position = models.PositiveIntegerField()
    # Relative to MEDIA_ROOT.
    path = models.CharField(max_length=255)
    rows = models.PositiveIntegerField()
    # The size of its values as text; null for a file from before parts were counted.
    bytes = models.PositiveBigIntegerField(null=True)
    # SHA-256 of the file.
    digest = models.CharField(max_length=64)
    # [[column, [the kinds its values have]]]; null when only the rows can tell.
    kinds = models.JSONField(null=True)
    # The pipeline step and input part that gave these rows, so a later run can take them again.
    origin = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["cell", "position"], name="unique_cell_part")
        ]
        indexes = [
            models.Index(fields=["origin"], name="cell_part_origin", condition=~models.Q(origin=""))
        ]
        ordering = ["position"]


class DatasetHistory(models.Model):
    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="history")
    kind = models.CharField(max_length=32)
    reference = models.CharField(max_length=128, blank=True)
    payload = models.JSONField(default=dict)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["dataset", "kind", "reference"], name="unique_dataset_history"
            )
        ]


class DatasetImport(models.Model):
    """One source on its way into a dataset, from the request to its rows."""

    class State(models.TextChoices):
        QUEUED = "queued"
        ADMITTED = "admitted"
        RUNNING = "running"
        BLOCKED = "blocked"
        COMPLETE = "complete"
        CANCELLED = "cancelled"

    ACTIVE = (State.ADMITTED, State.RUNNING)
    OPEN = (State.QUEUED, *ACTIVE)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("Project", on_delete=models.CASCADE, related_name="imports")
    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="imports")
    evaluation = models.ForeignKey(
        Dataset, null=True, blank=True, on_delete=models.SET_NULL, related_name="split_imports"
    )
    # Every source after the dataset's first. It keeps no manifest, so it is never retried.
    attachment = models.BooleanField(default=False, db_default=False)
    state = models.CharField(max_length=16, choices=State.choices, default=State.QUEUED)
    inputs = models.JSONField(default=dict)
    source_manifest = models.JSONField(default=list)
    queued_at = models.DateTimeField()
    admitted_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    # Admission sets it, and every write of the attempt it admitted names it.
    owner = models.UUIDField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    failure_code = models.CharField(max_length=64, blank=True, default="")
    error = models.TextField(blank=True, default="")
    result = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["dataset"],
                condition=models.Q(attachment=False),
                name="dataset_import_first",
            )
        ]
        indexes = [
            models.Index(fields=["state", "queued_at"], name="dataset_import_queue"),
            models.Index(fields=["state", "lease_until"], name="dataset_import_lease"),
            models.Index(fields=["state", "finished_at"], name="dataset_import_finished"),
            models.Index(fields=["project", "state", "queued_at"], name="dataset_import_project"),
            models.Index(fields=["project", "-admitted_at"], name="dataset_import_fairness"),
            GinIndex(fields=["source_manifest"], name="dataset_import_sources"),
        ]

    @property
    def progress_state(self):
        """What a caller follows: an import that waits for a process still waits."""
        return self.State.QUEUED if self.state == self.State.ADMITTED else self.state
