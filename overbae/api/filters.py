import uuid

from django.db.models import Exists, OuterRef
from django_filters import rest_framework as filters
from rest_framework.exceptions import ValidationError

from overbae.models import (
    Capability,
    DedicatedDeployment,
    DeployedModel,
    EvalMatrix,
    EvalRun,
    EvalRunRow,
    EvalScore,
    FinetuningJob,
    Project,
)


class ProjectFilter(filters.FilterSet):
    name = filters.CharFilter(lookup_expr="icontains")

    class Meta:
        model = Project
        fields = ["name", "slug"]


class CapabilityFilter(filters.FilterSet):
    name = filters.CharFilter(lookup_expr="icontains")

    class Meta:
        model = Capability
        fields = ["project", "name", "slug", "model", "status"]


class FinetuningJobFilter(filters.FilterSet):
    created_after = filters.DateTimeFilter(field_name="created_at", lookup_expr="gte")
    created_before = filters.DateTimeFilter(field_name="created_at", lookup_expr="lte")

    class Meta:
        model = FinetuningJob
        # ``group_id`` + ``?ordering=-created_at`` is covered by the
        # ("group_id", "-created_at") index — keep the pair together.
        fields = [
            "project",
            "capability",
            "dataset",
            "status",
            "base_model",
            "provider",
            "group_id",
        ]


class EvalMatrixFilter(filters.FilterSet):
    """``capability`` includes the project-wide rows that apply to it."""

    capability = filters.UUIDFilter(method="filter_capability")

    class Meta:
        model = EvalMatrix
        fields = ["project", "type", "enabled", "span_type"]

    def filter_capability(self, queryset, name, value):
        from django.db.models import Q  # noqa: PLC0415

        return queryset.filter(Q(capability_id=value) | Q(capability__isnull=True))


class EvalRunFilter(filters.FilterSet):
    created_after = filters.DateTimeFilter(field_name="created_at", lookup_expr="gte")
    created_before = filters.DateTimeFilter(field_name="created_at", lookup_expr="lte")
    capability = filters.UUIDFilter(field_name="dataset__capability")

    class Meta:
        model = EvalRun
        fields = ["project", "status", "mode", "dataset", "group", "is_baseline"]


class EvalRunRowFilter(filters.FilterSet):
    class Meta:
        model = EvalRunRow
        fields = ["run", "state", "degraded", "row_index"]


class EvalScoreFilter(filters.FilterSet):
    source_id__in = filters.BaseInFilter(field_name="source_id")

    class Meta:
        model = EvalScore
        fields = ["project", "source_type", "source_id", "run"]


# Same sentinel the datasets list uses for its unassigned rows.
NO_CAPABILITY = "__none__"


class DeployedModelFilter(filters.FilterSet):
    """``capability`` is reached through the owning fine-tuning job — a deployment has
    no capability FK — and also accepts ``NO_CAPABILITY``."""

    capability = filters.CharFilter(method="filter_capability")
    deployment_type = filters.ChoiceFilter(
        choices=[("serverless", "Serverless"), ("dedicated", "Dedicated")],
        method="filter_deployment_type",
    )

    def filter_deployment_type(self, queryset, name, value):
        rows = DedicatedDeployment.objects.filter(deployed_model_id=OuterRef("pk"))
        return queryset.alias(has_dedicated=Exists(rows)).filter(has_dedicated=value == "dedicated")

    class Meta:
        model = DeployedModel
        fields = ["project", "status"]

    def filter_capability(self, queryset, name, value):
        if value == NO_CAPABILITY:
            return queryset.filter(finetuning_job__capability__isnull=True)
        try:
            capability_id = uuid.UUID(value)
        except ValueError as exc:
            # CharFilter does no UUID validation; without this a malformed id
            # reaches the driver and 500s instead of 400ing.
            raise ValidationError(
                {"capability": f'Enter a valid UUID or "{NO_CAPABILITY}".'},
            ) from exc
        return queryset.filter(finetuning_job__capability=capability_id)
