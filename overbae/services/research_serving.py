from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from modal_shared.decisions import DECISION_OBJECTIVES
from modal_shared.stacks import WORKER_MEMORY_MIB
from overbae.core.errors import InputValidationError
from overbae.modal.gpu_selector import select_gpu
from overbae.modal.model_registry import get_model_config_any_backend
from overbae.models import DeployedModel, InferenceRequest
from overbae.services import (
    deployment,
    inference_requests,
    provider_pricing,
    research,
    research_evidence,
    serving_lease,
)
from overbae.services.serving_context import job_serving_plan


def deployments(assignment):
    return DeployedModel.objects.filter(serving_runtime__lease__assignment=str(assignment.pk))


def requests(model):
    return InferenceRequest.objects.filter(
        deployment=model, payload__serving_allocation=model.serving_runtime["lease"]["allocation"]
    )


def describe(assignment):
    result = []
    for item in deployments(assignment):
        result.append(
            {
                "deployment": str(item.pk),
                "generation": str(item.deployment_generation),
                "job": str(item.finetuning_job_id),
                "state": item.status,
                "model_id": item.model_id,
                "error": item.error_message,
                "progress": deployment.deployment_progress(item),
                "lease": {
                    key: value
                    for key, value in item.serving_runtime["lease"].items()
                    if key not in {"rate_card", "staged_base"}
                },
                "inference_admission": "Reuse this ready open deployment for every example; extra infer calls reserve their own allowance automatically. Stop only after all planned requests finish.",
                "archive_dispatching": item.serving_runtime.get("archive_dispatching", False),
                "requests": [inference_requests.describe(r) for r in requests(item)],
            }
        )
    return result


def inference_ceiling(gpu, card):
    rates = card["rates"]
    gpu_second = provider_pricing.gpu_rate(card, gpu)
    if gpu_second is None or gpu not in WORKER_MEMORY_MIB:
        raise InputValidationError("Serving hardware pricing is unavailable")
    return (
        (2400 + 600 + 30)
        * (
            gpu_second
            + (
                8 * rates["cpu_hour_cost"]
                + WORKER_MEMORY_MIB[gpu] / 1024 * rates["mem_gib_hour_cost"]
            )
            / 3600
        )
        / 0.8
    )


def quote(job):
    native = (job.hyperparameters or {}).get("objective") in DECISION_OBJECTIVES
    if not native and not deployment.serves_as_adapter(job):
        raise InputValidationError(
            "Research serving requires a verified decision or supported LoRA checkpoint"
        )
    if native:
        gpu = job.effective_configuration.get("gpu_type")
        if job.effective_configuration.get("gpu_count") != 1:
            raise InputValidationError("Decision serving requires a recorded single-GPU runtime")
    else:
        cfg = get_model_config_any_backend(job.base_model) or {}
        length = job_serving_plan(job)["max_model_len"]
        gpu, _ = select_gpu({**cfg, "fp8_supported": False}, length)
    card = provider_pricing.current_rates()
    rates = card["rates"]
    cpu_hour, memory_hour = rates["cpu_hour_cost"], rates["mem_gib_hour_cost"]
    # with_options bounds execution; the deployed startup bounds remain in force.
    gpu_bound = 2 * inference_ceiling(gpu, card)
    cpu_bound = 4 * (14400 + 600 + 30) * (2 * cpu_hour + 8 * memory_hour) / 3600
    return {
        "ceiling_usd": gpu_bound + cpu_bound / 0.8,
        "rate_card": card,
        "gpu": gpu,
        "basis": "One publication attempt, archive, verification and one inference; full startup/execution/idle reservations, 20 percent margin",
    }


def invoke(action, request):
    agent, assignment = action.agent, action.agent.assignment
    if agent.parent_id:
        raise InputValidationError("Only the research owner may deploy or invoke a model")
    if request.operation == "inspect":
        return describe(assignment)
    if assignment.specification["constraints"].get("no_serving") and request.operation != "stop":
        raise InputValidationError("This assignment forbids serving work")
    if request.operation in {"deploy", "retry"}:
        campaign = (
            research_evidence.campaigns(assignment)
            .select_related("selected_trial__job")
            .filter(pk=request.campaign)
            .first()
        )
        if campaign is None or campaign.state != "completed" or not campaign.selected_trial_id:
            raise InputValidationError(
                "Select an independently qualified campaign before deployment"
            )
        job = campaign.selected_trial.job
        current = DeployedModel.objects.filter(finetuning_job=job).first()
        if current:
            if current.serving_runtime.get("lease", {}).get("assignment") != str(assignment.pk):
                raise InputValidationError(
                    "This checkpoint already has a deployment with separate authority"
                )
            if request.operation == "deploy":
                return describe(assignment)
            renewable = current.status == "ready" and serving_lease.closed(current)
            if (current.status != "failed" and not renewable) or model_pending(current):
                raise InputValidationError(
                    "Retry requires a failed or closed deployment with settled provider work"
                )
        elif request.operation == "retry":
            raise InputValidationError("There is no failed deployment to retry")
        cost = quote(job)
        base = (
            None
            if (job.hyperparameters or {}).get("objective") in DECISION_OBJECTIVES
            else serving_lease.staged_base(job, deployment.modal_environment())
        )
        remaining = research.allowance(assignment)["remaining_seconds"]
        if remaining < 180:
            raise InputValidationError(
                "At least three minutes must remain for deployment and verification"
            )
        with transaction.atomic():
            allocation = research.claim(
                agent,
                f"serving:{action.pk}" if current else f"serving:{campaign.pk}",
                "serving_allocation",
                {"campaign": str(campaign.pk), **cost},
                cost["ceiling_usd"],
            )
            if allocation.state == "denied":
                raise InputValidationError(allocation.result["error"])
            lease = {
                "assignment": str(assignment.pk),
                "allocation": str(allocation.pk),
                "environment": deployment.modal_environment(),
                "execution_seconds": min(request.execution_seconds, remaining),
                "deadline": min(
                    assignment.deadline, timezone.now() + timedelta(seconds=request.ttl_seconds)
                ).isoformat(),
                "max_requests": request.max_requests,
                "staged_base": base,
                **cost,
            }
            if current:
                research.event(
                    assignment,
                    "serving_retried",
                    {
                        "deployment": str(current.pk),
                        "generation": str(current.deployment_generation),
                        "previous_runtime": current.serving_runtime,
                        "allocation": str(allocation.pk),
                    },
                    agent,
                )
                model = deployment.retry_deployment(current.pk, lease=lease)
            else:
                model = deployment.ensure_training_deployment(str(job.pk), lease=lease)
            if model is None:
                raise InputValidationError("The selected checkpoint is unavailable for deployment")
            research.complete(allocation, {"deployment": str(model.pk)})
        return describe(assignment)
    model = deployments(assignment).filter(pk=request.deployment).first()
    if model is None:
        raise InputValidationError("Select a deployment owned by this assignment")
    if request.operation == "infer":
        if model.inference_contract == "decision" and (request.messages or request.example):
            raise InputValidationError(
                "Decision inference requires input-only decisions, not chat messages"
            )
        if model.inference_contract != "decision" and request.decisions:
            raise InputValidationError("Chat inference requires messages, not decisions")
        if request.example:
            # Acceptance reads this serving service; resolve the frozen input at admission.
            from overbae.services.research_acceptance import example_input

            source, source_receipt = example_input(assignment, request.example)
            if any(
                message.get("role") not in {"system", "developer"} for message in request.messages
            ):
                raise InputValidationError(
                    "For a frozen example supply only system instructions; its exact source input is appended by the platform"
                )
            messages = [*request.messages, {"role": "user", "content": source}]
        else:
            messages = request.messages
        key = f"research:{action.pk}"
        payload = (
            {"decisions": request.decisions}
            if model.inference_contract == "decision"
            else {
                "messages": messages,
                "max_tokens": request.max_tokens,
                "temperature": 0,
                "chat_template_kwargs": {"enable_thinking": request.enable_thinking},
                **({"research_source": source_receipt} if request.example else {}),
            }
        )
        with transaction.atomic():
            model = DeployedModel.objects.select_for_update().get(pk=model.pk)
            prior = inference_requests.recover_existing(model, key, payload)
            if prior:
                return inference_requests.describe(prior)
            serving_lease.require_open(model)
            allocation = None
            if (
                requests(model).exclude(error_code="serving_prerequisite_failed").count()
                >= model.serving_runtime["lease"]["max_requests"]
            ):
                card = provider_pricing.current_rates()
                allocation = research.claim(
                    agent,
                    f"inference:{action.pk}",
                    "inference_allocation",
                    {"deployment": str(model.pk), "rate_card": card},
                    inference_ceiling(model.gpu_type, card),
                )
                if allocation.state == "denied":
                    raise InputValidationError(allocation.result["error"])
                model.serving_runtime["lease"]["max_requests"] += 1
                model.save(update_fields=["serving_runtime"])
            inference = inference_requests.submit(
                model, assignment.created_by, key, payload, source="research"
            )
            if allocation:
                research.complete(allocation, {"inference": str(inference.pk)})
            return inference_requests.describe(inference)
    if request.operation == "stop":
        stop(model)
    return describe(assignment)


def stop(model):
    now = timezone.now()
    with transaction.atomic():
        fresh = DeployedModel.objects.select_for_update().get(pk=model.pk)
        if fresh.deployment_generation != model.deployment_generation:
            return
        model = fresh
        model.serving_runtime["lease"]["closed_at"] = now.isoformat()
        model.save(update_fields=["serving_runtime"])
    if model.status in deployment.ACTIVE_STATUSES:
        DeployedModel.objects.filter(pk=model.pk).update(
            deployment_deadline=now, deployment_next_poll_at=now
        )
    for request in requests(model).filter(state__in=inference_requests.ACTIVE):
        if (
            request.remote_id
            and deployment.cancel_operation(request.remote_id)
            or request.state == "queued"
        ):
            InferenceRequest.objects.filter(pk=request.pk).update(
                state="failed",
                error_code="cancelled",
                completed_at=now,
                claim=None,
                claim_until=None,
            )
    archive = model.serving_runtime.get("archive_call_id")
    if archive and deployment.cancel_operation(archive):
        mark_archive_terminal(model)


@transaction.atomic
def mark_archive_terminal(model):
    fresh = DeployedModel.objects.select_for_update().get(pk=model.pk)
    if fresh.deployment_generation == model.deployment_generation:
        fresh.serving_runtime["archive_terminal"] = True
        fresh.save(update_fields=["serving_runtime"])


def reconcile(assignment, *, cancelling=False):
    for model in deployments(assignment):
        expired = (
            datetime.fromisoformat(model.serving_runtime["lease"]["deadline"]) <= timezone.now()
        )
        if cancelling or expired:
            stop(model)
        deployment.advance_deployment(model.pk)
        for request in requests(model).filter(state__in=inference_requests.ACTIVE):
            inference_requests.advance(request.pk)
        model.refresh_from_db()
        archive = model.serving_runtime.get("archive_call_id")
        if archive and not model.serving_runtime.get("archive_terminal"):
            state, _ = deployment.poll_operation(archive)
            if state in {"complete", "failed"}:
                mark_archive_terminal(model)


def model_pending(m):
    return bool(
        m.status in deployment.ACTIVE_STATUSES
        or m.deployment_cancel_pending
        or m.serving_runtime.get("archive_dispatching", False)
        or (
            m.serving_runtime.get("archive_call_id")
            and not m.serving_runtime.get("archive_terminal")
        )
        or requests(m).filter(state__in=inference_requests.ACTIVE).exists()
    )


def pending(assignment):
    return any(model_pending(m) for m in deployments(assignment))
