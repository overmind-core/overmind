from __future__ import annotations

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from overbae.models import Cell, Dataset
from overbae.services.datasets import (
    analytics,
    imports,
    lifecycle,
    list_activity,
    transformation,
)
from overbae.services.datasets import (
    roles as dataset_role_service,
)
from overbae.services.datasets.land import SPLIT_POSITIONS
from overbae.services.datasets.workspaces import workspace_ids
from overbae.services.experiments import records


class FitSerializer(serializers.Serializer):
    ok = serializers.BooleanField()
    reason = serializers.CharField(allow_blank=True)


class CellFitSerializer(serializers.Serializer):
    sft = FitSerializer()
    decision = FitSerializer()
    eval = FitSerializer()


class CellTransformationSerializer(serializers.Serializer):
    execution = serializers.ChoiceField(
        choices=[
            "source",
            "unrecorded",
            "isolated_container",
            "platform_operations",
            "external_import",
        ]
    )
    run = serializers.UUIDField(allow_null=True)
    pipeline = serializers.UUIDField(allow_null=True)
    revision = serializers.IntegerField(allow_null=True)
    package = serializers.UUIDField(allow_null=True)
    package_sha256 = serializers.CharField(allow_blank=True)
    entrypoint = serializers.CharField(allow_blank=True)
    provenance = serializers.CharField(allow_blank=True)


class DatasetAnalyticsCheckSerializer(serializers.Serializer):
    id = serializers.CharField()
    title = serializers.CharField()
    status = serializers.ChoiceField(
        choices=["pass", "warning", "error", "not_checked", "not_applicable"]
    )
    summary = serializers.CharField()
    metrics = serializers.JSONField()


class DatasetAnalyticsFamilySerializer(serializers.Serializer):
    id = serializers.CharField()
    question = serializers.CharField()
    labels = serializers.ListField(child=serializers.CharField())
    labels_truncated = serializers.BooleanField()
    semantics = serializers.CharField()
    rows = serializers.IntegerField()
    weight_sum = serializers.FloatField(allow_null=True)
    counts = serializers.ListField(child=serializers.IntegerField(), allow_null=True)
    target_mass = serializers.ListField(child=serializers.FloatField(), allow_null=True)
    majority_baseline = serializers.FloatField(allow_null=True)


class DatasetAnalyticsSerializer(serializers.Serializer):
    version = serializers.IntegerField(required=False)
    status = serializers.ChoiceField(choices=["completed", "unmeasured"])
    cell = serializers.UUIDField()
    dataset = serializers.UUIDField()
    fingerprint = serializers.CharField(allow_blank=True)
    measured_at = serializers.DateTimeField(required=False)
    rows_scanned = serializers.IntegerField(required=False)
    population = serializers.CharField(required=False)
    decision_rows = serializers.IntegerField(required=False)
    invalid_decision_rows = serializers.IntegerField(required=False)
    unlisted_family_rows = serializers.IntegerField(required=False)
    families = DatasetAnalyticsFamilySerializer(many=True)
    checks = DatasetAnalyticsCheckSerializer(many=True)


class CellSerializer(serializers.ModelSerializer):
    """A cell with its derived version. The view passes ``versions`` and
    ``frozen_before`` in the context so a chain costs no extra queries."""

    version = serializers.SerializerMethodField()
    frozen = serializers.SerializerMethodField()
    fits = serializers.SerializerMethodField()
    fit = serializers.SerializerMethodField()
    usage = serializers.SerializerMethodField()
    transformation = serializers.SerializerMethodField()
    analytics = serializers.SerializerMethodField()
    review = serializers.SerializerMethodField()

    class Meta:
        model = Cell
        fields = [
            "id",
            "position",
            "version",
            "title",
            "script",
            "transformation",
            "note",
            "state",
            "error",
            "frozen",
            "rows",
            "columns",
            "fingerprint",
            "input_fingerprint",
            "intent_report",
            "capability_report",
            "fits",
            "fit",
            "analytics",
            "review",
            "seconds",
            "used_at",
            "usage",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_version(self, obj) -> str:
        versions = self.context.get("versions")
        if versions is None:
            versions = obj.dataset.versions()
        return versions.get(obj.id, "")

    @extend_schema_field(serializers.DictField())
    def get_review(self, obj):
        """What kind of review a version holds. Its findings are read with the dataset's
        review; a page lists many versions and shows none of them."""
        kind = (obj.review or {}).get("kind")
        return {"kind": kind} if kind else {}

    @extend_schema_field(DatasetAnalyticsSerializer)
    def get_analytics(self, obj):
        return analytics.describe(obj)

    @extend_schema_field(CellTransformationSerializer)
    def get_transformation(self, obj):
        records = self.context.get("transformations")
        if records is None:
            records = transformation.records(obj.dataset, [obj])
        return CellTransformationSerializer(records[obj.pk]).data

    @extend_schema_field(
        serializers.DictField(child=serializers.ListField(child=serializers.DictField()))
    )
    def get_usage(self, obj):
        return lifecycle.usage(obj) if obj.used_at else {}

    def get_frozen(self, obj) -> bool:
        frozen_before = self.context.get("frozen_before")
        if frozen_before is None:
            return obj.frozen
        return obj.used_at is not None or obj.position <= frozen_before

    def get_fits(self, obj) -> dict:
        intent = self.context.get("intent") or obj.dataset.intent
        ok, reason = obj.fits(intent)
        return {"ok": ok, "reason": reason}

    @extend_schema_field(CellFitSerializer)
    def get_fit(self, obj):
        return obj.fit()


class PreparationNodeSerializer(serializers.Serializer):
    cell = CellSerializer()
    dataset = serializers.UUIDField()
    dataset_name = serializers.CharField(allow_blank=True)
    intent = serializers.CharField()
    train_format = serializers.CharField(allow_blank=True)
    role = serializers.CharField(allow_blank=True)


class PreparationEdgeSerializer(serializers.Serializer):
    source = serializers.UUIDField()
    target = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=["step", "condition", "split", "derived", "attachment"])
    value = serializers.CharField(allow_blank=True)


class DatasetPreparationSerializer(serializers.Serializer):
    selected = serializers.UUIDField(allow_null=True)
    nodes = PreparationNodeSerializer(many=True)
    edges = PreparationEdgeSerializer(many=True)


class DatasetWorkSerializer(serializers.Serializer):
    actor_kind = serializers.CharField(allow_null=True)
    label = serializers.CharField()
    status = serializers.CharField()
    completed = serializers.IntegerField(allow_null=True)
    total = serializers.IntegerField(allow_null=True)
    unit = serializers.CharField(allow_blank=True)


class DatasetListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        datasets = list(data.all() if hasattr(data, "all") else data)
        self.context["current_work"] = list_activity.current_work(datasets)
        self.context["dataset_roles"] = dataset_role_service.dataset_roles(datasets)
        self.context["workspace_ids"] = workspace_ids(datasets)
        self.context["experiment_links"] = {}
        for project in {dataset.project_id for dataset in datasets}:
            self.context["experiment_links"] |= records.dataset_links(project)
        return super().to_representation(datasets)


class ExperimentLinkSerializer(serializers.Serializer):
    experiment = serializers.UUIDField()
    name = serializers.CharField()


class DatasetSerializer(serializers.ModelSerializer):
    workspace_id = serializers.SerializerMethodField()
    roles = serializers.SerializerMethodField()
    work = serializers.SerializerMethodField()
    ocr_languages = serializers.ListField(
        child=serializers.CharField(), max_length=4, required=False
    )
    operation = serializers.SerializerMethodField()
    capability_name = serializers.CharField(source="capability.name", read_only=True, default=None)
    cells = serializers.SerializerMethodField()
    active_version = serializers.SerializerMethodField()
    active_cell = serializers.SerializerMethodField()
    rows = serializers.SerializerMethodField()
    made_by = serializers.SerializerMethodField()
    used_in = serializers.SerializerMethodField()

    class Meta:
        model = Dataset
        list_serializer_class = DatasetListSerializer
        fields = [
            "work",
            "roles",
            "workspace_id",
            "id",
            "project",
            "name",
            "brief",
            "source_kind",
            "source_spec",
            "ocr_languages",
            "capability",
            "capability_name",
            "capability_rank",
            "intent",
            "train_format",
            "active",
            "active_version",
            "active_cell",
            "rows",
            "made_by",
            "used_in",
            "operation",
            "state",
            "error",
            "cells",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            f
            for f in fields
            if f not in ("name", "capability", "intent", "train_format", "active", "ocr_languages")
        ]

    @extend_schema_field(serializers.UUIDField())
    def get_workspace_id(self, obj):
        roots = self.context.get("workspace_ids")
        if roots is None:
            roots = workspace_ids([obj])
        return roots[str(obj.pk)]

    @extend_schema_field(
        serializers.ListField(
            child=serializers.ChoiceField(choices=dataset_role_service.ROLE_NAMES)
        )
    )
    def get_roles(self, obj):
        assigned = self.context.get("dataset_roles")
        if assigned is None:
            assigned = dataset_role_service.dataset_roles([obj])
        return assigned.get(str(obj.pk), [])

    @extend_schema_field(DatasetWorkSerializer(allow_null=True))
    def get_work(self, obj):
        work = self.context.get("current_work")
        if work is None:
            work = list_activity.current_work([obj])
        return work.get(str(obj.pk))

    @extend_schema_field(serializers.DictField())
    def get_operation(self, obj):
        if self.context.get("summary"):
            return obj.operation
        from overbae.services.datasets import admission

        return {
            **obj.operation,
            "source_import": imports.status(obj),
            "landing_admission": admission.status(obj),
        }

    @extend_schema_field(CellSerializer(many=True))
    def get_cells(self, obj) -> list[dict]:
        if self.context.get("summary"):
            return []
        chain = obj.prefetched_chain()
        versions = obj.versions(chain=chain)
        frozen = max((c.position for c in chain if c.used_at is not None), default=-1)
        return CellSerializer(
            chain,
            many=True,
            context={
                "versions": versions,
                "frozen_before": frozen,
                "intent": obj.intent,
                "dataset": obj,
                "transformations": transformation.records(obj, chain),
            },
        ).data

    def _active(self, obj) -> Cell | None:
        chain = obj.prefetched_chain()
        ran = [c for c in chain if c.state == Cell.State.OK and c.fingerprint]
        if obj.active_id is not None:
            for cell in ran:
                if cell.id == obj.active_id:
                    return cell
        return ran[-1] if ran else None

    def get_active_version(self, obj) -> str:
        cell = self._active(obj)
        return obj.versions(chain=obj.prefetched_chain()).get(cell.id, "") if cell else ""

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_active_cell(self, obj):
        """The version readers get, also in the list where ``cells`` is left out."""
        cell = self._active(obj)
        return str(cell.pk) if cell else None

    def _links(self, obj) -> dict:
        found = self.context.get("experiment_links")
        if found is None:
            found = self.context["experiment_links"] = records.dataset_links(obj.project_id)
        return found.get(str(obj.pk)) or {"made_by": None, "used_in": []}

    @extend_schema_field(ExperimentLinkSerializer(allow_null=True))
    def get_made_by(self, obj):
        """The experiment whose run made a version of this dataset."""
        return self._links(obj)["made_by"]

    @extend_schema_field(ExperimentLinkSerializer(many=True))
    def get_used_in(self, obj):
        """Live experiments whose newest revision reads this dataset."""
        return self._links(obj)["used_in"]

    def get_rows(self, obj) -> int:
        cell = self._active(obj)
        return int(cell.rows) if cell else 0

    def validate_capability(self, value):
        if value is not None and value.project_id != self.instance.project_id:
            raise serializers.ValidationError("That capability belongs to another project.")
        return value

    def validate_active(self, value):
        if value is not None and value.dataset_id != self.instance.id:
            raise serializers.ValidationError("That version belongs to another dataset.")
        return value


class SourceSerializer(serializers.Serializer):
    """Exactly one of ``uploads``, ``upload_id``, ``text``, ``rows``, ``traces`` or ``llm_calls``.
    ``traces`` is a traces-list selection or ``{"trace_ids": [...]}``.
    ``llm_calls`` is ``{capability_id, since, until?, model?, limit?}``."""

    upload_id = serializers.UUIDField(required=False, allow_null=True)
    uploads = serializers.ListField(
        child=serializers.UUIDField(), required=False, allow_empty=False, max_length=100
    )
    filename = serializers.CharField(required=False, allow_blank=True)
    text = serializers.CharField(required=False, allow_blank=True)
    rows = serializers.ListField(child=serializers.JSONField(), required=False)
    traces = serializers.JSONField(
        required=False,
        help_text=(
            "Trace IDs or trace-list filters. A capability filter selects its unique invocation "
            "and descendants per trace. Otherwise the destination capability is preferred when "
            "present. Repeated invocations fail; unmatched traces retain original evidence."
        ),
    )
    llm_calls = serializers.JSONField(required=False)

    def validate(self, attrs):
        keys = [
            k
            for k in ("uploads", "upload_id", "text", "rows", "traces", "llm_calls")
            if attrs.get(k)
        ]
        if len(keys) != 1:
            raise serializers.ValidationError(
                "Give exactly one source: uploads, upload_id, text, rows, traces or llm_calls."
            )
        if attrs.get("upload_id"):
            attrs["upload_id"] = str(attrs["upload_id"])
        if "uploads" in attrs:
            attrs["uploads"] = [str(upload_id) for upload_id in attrs["uploads"]]
            if len(set(attrs["uploads"])) != len(attrs["uploads"]):
                raise serializers.ValidationError("Each upload may only be included once.")
        return attrs


class DatasetCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255, required=False, default="Untitled dataset")
    brief = serializers.CharField(max_length=8000, required=False, allow_blank=True, default="")
    project = serializers.UUIDField()
    capability = serializers.UUIDField(
        required=False, allow_null=True, help_text="Omit to infer from the rows; null means none."
    )
    intent = serializers.ChoiceField(choices=Dataset.Intent.choices, required=False)
    source = SourceSerializer(required=False)

    def validate(self, attrs):
        if not attrs.get("source") and not attrs.get("brief"):
            raise serializers.ValidationError("Describe what you want to do or add source data.")
        if (attrs.get("source") or {}).get("llm_calls") and attrs.get("intent") not in (
            Dataset.Intent.TRAIN,
            Dataset.Intent.EVAL,
        ):
            raise serializers.ValidationError({"intent": "Choose train or eval."})
        return attrs


class DatasetSplitCreateSerializer(serializers.Serializer):
    """One source landed as ``<name> train`` and ``<name> eval``. The eval slice is
    ``eval_percent`` of the rows taken at ``position``."""

    name = serializers.CharField(max_length=249)
    brief = serializers.CharField(max_length=8000, required=False, allow_blank=True, default="")
    project = serializers.UUIDField()
    capability = serializers.UUIDField(
        required=False, allow_null=True, help_text="Omit to infer from the rows; null means none."
    )
    source = SourceSerializer()
    eval_percent = serializers.IntegerField(min_value=1, max_value=99)
    position = serializers.ChoiceField(choices=[*SPLIT_POSITIONS, "hash"])
    group_by = serializers.ListField(
        child=serializers.CharField(max_length=255), max_length=10, required=False, default=list
    )
    stratify_by = serializers.CharField(
        max_length=255, required=False, allow_null=True, default=None
    )
    deduplicate = serializers.BooleanField(default=True)


class DatasetPairSerializer(serializers.Serializer):
    train = DatasetSerializer()
    eval = DatasetSerializer()


class RowsPageSerializer(serializers.Serializer):
    rows = serializers.ListField(child=serializers.JSONField())
    total = serializers.IntegerField()
    columns = serializers.ListField(child=serializers.JSONField())
    offset = serializers.IntegerField()
    limit = serializers.IntegerField()
    marks = serializers.JSONField(required=False)


class ColumnStatSerializer(serializers.Serializer):
    approximate = serializers.BooleanField()
    sample_rows = serializers.IntegerField()
    total_rows = serializers.IntegerField()
    method = serializers.CharField()
    name = serializers.CharField()
    type = serializers.CharField()
    null_rate = serializers.FloatField()
    distinct = serializers.IntegerField()
    min = serializers.JSONField(required=False, allow_null=True)
    max = serializers.JSONField(required=False, allow_null=True)
    mean = serializers.FloatField(required=False, allow_null=True)
    mean_len = serializers.FloatField(required=False, allow_null=True)
    max_len = serializers.IntegerField(required=False, allow_null=True)
    top = serializers.ListField(child=serializers.JSONField(), required=False)
