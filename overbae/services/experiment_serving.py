from jsonschema import Draft202012Validator

from overbae.core.errors import InputValidationError
from overbae.models import InferenceRequest
from overbae.services import inference_requests, research, research_serving
from overbae.services.experiment_settings import Publication
from overbae.services.research_contract import Serving


def stopping(assignment, model):
    """Whether the checkpoint a publish stage deploys still has an earlier lease's provider
    work stopping. The stage waits for it: a deployment starts again only once that is gone."""
    job = (model or {}).get("job")
    current = (
        research_serving.observed(assignment).filter(finetuning_job_id=job).first() if job else None
    )
    return current is not None and research_serving.settle(current)


def advance(action, node, observed):
    settings = Publication.model_validate(
        {"checks": node["operation"]["arguments"]["arguments"]["checks"]}
        if node.get("kind") == "verify_deployment"
        else node["config"]
    )
    deployment = observed["outputs"]["deployment"]
    results = []
    for index, check in enumerate(settings.checks):
        request = Serving(
            operation="infer",
            deployment=deployment["deployment"],
            messages=check.messages,
            decisions=check.decisions,
            max_tokens=check.max_tokens,
        )
        receipt = research.claim(
            action.agent,
            f"flow-serving-check:{action.pk}:{index}",
            "serving",
            request.model_dump(mode="json"),
        )
        if receipt.state == "denied":
            raise InputValidationError(receipt.result["error"])
        inference = InferenceRequest.objects.filter(
            project=action.agent.assignment.project, request_key=f"research:{receipt.pk}"
        ).first()
        if inference is None:
            if receipt.state not in {"pending", "running"}:
                raise InputValidationError("The serving check has no reconciled inference receipt")
            receipt.state = "running"
            receipt.save(update_fields=["state"])
            result = research_serving.invoke(receipt, request)
            research.complete(receipt, result, cost=0)
            return {"state": "waiting", "outputs": {}}
        if inference.state in inference_requests.ACTIVE:
            return {"state": "waiting", "outputs": {}}
        if receipt.state != "completed":
            research.complete(receipt, inference_requests.describe(inference), cost=0)
        if inference.state != "succeeded":
            raise InputValidationError(
                f"Deployment check {index + 1} failed: {inference.error_code}"
            )
        failures = list(Draft202012Validator(check.response_schema).iter_errors(inference.result))
        if failures:
            raise InputValidationError(
                f"Deployment check {index + 1} did not meet its response contract"
            )
        results.append({"inference": str(inference.pk), "state": "passed"})
    return {
        "state": "completed",
        "outputs": {"deployment": {**deployment, "checks": results}},
    }
