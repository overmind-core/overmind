from datetime import timedelta
from uuid import UUID

from django.db.models import Count, Max, Q
from django.utils import timezone
from pydantic import Field

from overbae.core.errors import InputValidationError
from overbae.models import DeployedModel, InferenceCall, InferenceRequest
from overbae.services import model_catalog
from overbae.services.platform_operations.contracts import Arguments, Operation, Result


class DeploymentQuery(Arguments):
    deployment: UUID | None = None
    checkpoint: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    offset: int = Field(default=0, ge=0)
    days: int = Field(default=7, ge=1, le=31)
    limit: int = Field(default=10, ge=1, le=50)


class DeploymentInventory(Result):
    deployments: list[dict]
    total: int
    by_status: dict[str, int]
    traffic: dict
    next_offset: int | None
    observed_at: str


def inspect(caller, args):
    rows = DeployedModel.objects.filter(project=caller.project)
    if args.checkpoint:
        rows = rows.filter(checkpoint_hash=args.checkpoint)
    if args.deployment:
        rows = rows.filter(pk=args.deployment)
    counts = dict(rows.order_by().values_list("status").annotate(n=Count("pk")))
    total = sum(counts.values())
    start = caller.as_of - timedelta(days=args.days)
    traffic = (
        InferenceCall.objects.filter(
            project=caller.project,
            deployed_model__in=rows,
            outcome="succeeded",
            created_at__gte=start,
            created_at__lt=caller.as_of,
        )
        .values("deployed_model_id")
        .annotate(requests=Count("pk"), latest=Max("created_at"))
        .order_by("deployed_model_id")
    )
    end = args.offset + args.limit
    confirmed = traffic.count()
    if args.deployment and not total:
        raise InputValidationError("Deployment unavailable in this project")
    page = list(rows.order_by("-created_at", "pk")[args.offset : end])
    exact = Q(pk__in=[])
    for deployment in page:
        release = deployment.serving_runtime or {}
        if (
            deployment.inference_contract == "decision"
            and deployment.checkpoint_hash
            and release.get("app")
            and release.get("environment")
        ):
            exact |= Q(
                deployment=deployment,
                payload__deployment_generation=str(deployment.deployment_generation),
                payload__checkpoint_hash=deployment.checkpoint_hash,
                payload__artifact_identity=deployment.checkpoint_hash,
                payload__serving_app=release["app"],
                payload__environment=release["environment"],
                result__model_identity=deployment.checkpoint_hash,
            )
    verified = {
        deployment: {"request": str(request), "completed_at": ended.isoformat()}
        for deployment, request, ended in InferenceRequest.objects.filter(
            exact, project=caller.project, state="succeeded", completed_at__lte=caller.as_of
        )
        .order_by("deployment_id", "-completed_at", "-pk")
        .distinct("deployment_id")
        .values_list("deployment_id", "pk", "completed_at")
    }
    return {
        "total": total,
        "observed_at": timezone.now().isoformat(),
        "next_offset": end if end < total else None,
        "by_status": counts,
        "traffic": {
            "basis": "Successful completions recorded at the inference gateway. Traffic outside this ledger is unknown.",
            "start": start.isoformat(),
            "end": caller.as_of.isoformat(),
            "confirmed_deployments": confirmed,
            "deployments": [
                {
                    "deployment": str(r["deployed_model_id"]),
                    "requests": r["requests"],
                    "latest": r["latest"].isoformat(),
                }
                for r in traffic[args.offset : end]
            ],
            "next_offset": end if end < confirmed else None,
        },
        "deployments": [
            {
                "id": str(row.pk),
                "reference": f"deployment:{row.pk}",
                "model": row.model_id,
                "status": row.status,
                "checkpoint": row.checkpoint_hash or None,
                "deployment_generation": str(row.deployment_generation),
                "serving_release": {
                    k: row.serving_runtime.get(k) for k in ("app", "release", "environment")
                }
                if row.serving_runtime
                else None,
                "verified_decision_inference": verified.get(row.pk),
                **(
                    {"archive_cancellation": row.serving_runtime["archive_cancellation"]}
                    if row.serving_runtime.get("archive_cancellation")
                    else {}
                ),
                "training_job": str(row.finetuning_job_id) if row.finetuning_job_id else None,
            }
            for row in page
        ],
    }


class ModelSearch(Arguments):
    query: str = Field(default="", max_length=255)
    limit: int = Field(default=10, ge=1, le=50)
    offset: int = Field(default=0, ge=0)


class ModelPage(Result):
    models: list[dict]
    total: int
    next_offset: int | None


def search_models(caller, args):
    entries, available = model_catalog.fetch_model_catalog()
    if not available:
        raise InputValidationError("OpenRouter catalogue unavailable. Retry model discovery.")
    query = args.query.strip().casefold()
    matches = sorted(
        (
            entry
            for entry in entries
            if query in entry["id"].casefold() or query in entry["name"].casefold()
        ),
        key=lambda entry: (
            entry["id"].casefold() != query,
            -(entry.get("created") or 0),
            entry["id"],
        ),
    )
    end = args.offset + args.limit
    return {
        "models": [
            {
                k: entry.get(k)
                for k in (
                    "id",
                    "name",
                    "created",
                    "prompt_price",
                    "completion_price",
                    "context_length",
                    "supported_parameters",
                )
            }
            for entry in matches[args.offset : end]
        ],
        "total": len(matches),
        "next_offset": end if end < len(matches) else None,
    }


OPERATIONS = (
    Operation(
        "search_inference_models",
        "Search the live OpenRouter text-generation catalogue by provider, name or exact ID. Newest listings first. Prices are USD per million tokens and created is Unix seconds.",
        ModelSearch,
        search_models,
        ModelPage,
        receipt_fields=("total", "next_offset"),
        receipt_collection="models",
        remote_read=True,
    ),
    Operation(
        "inspect_deployments",
        "Inventory all saved deployments by status, page their IDs, and verify deployment-bound inference traffic in a rolling window.",
        DeploymentQuery,
        inspect,
        DeploymentInventory,
        evidence_fields=("total", "by_status"),
        receipt_fields=("observed_at", "total", "by_status", "traffic", "next_offset"),
        receipt_collection="deployments",
    ),
)
