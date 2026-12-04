import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from factories import make_project, make_user

from overbae.core.errors import InputValidationError
from overbae.models import DeployedModel, InferenceRequest
from overbae.services import (
    execution_mandates,
    experiment_execution,
    experiment_native,
    experiment_serving,
    inference_requests,
    research,
    research_serving,
)
from overbae.services.experiment_native_contract import DeploymentCheck
from overbae.services.research_contract import Serving

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


@pytest.mark.parametrize("kind", ["publish", "verify_deployment"])
@pytest.mark.parametrize("fault", [None, "provider", "contract"])
def test_publication_waits_for_real_inference_and_checks_the_declared_contract(
    fake_modal, fault, kind
):
    user = make_user()
    project = make_project(member=user)
    run = research.initialize(
        project,
        user=user,
        request_key="publish",
        objective="Verify the deployed model",
        task={"deliverable": "Deployment checks"},
        budget={},
        execution_mandate=execution_mandates.admission(families=["read", "serve"]),
    )
    lead = run.agents.get(parent__isnull=True)
    identity = "a" * 64
    model = DeployedModel.objects.create(
        project=project,
        model_id="flow-publication",
        status="ready",
        inference_contract="decision",
        checkpoint_hash=identity,
        gpu_type="H100",
        max_model_len=512,
        weights_path="/weights/decision",
        serving_runtime={
            "app": "flow-test",
            "environment": "test",
            "lease": {
                "assignment": str(run.pk),
                "allocation": str(uuid.uuid4()),
                "environment": "test",
                "max_requests": 1,
                "execution_seconds": 600,
                "deadline": (timezone.now() + timedelta(hours=1)).isoformat(),
            },
        },
    )
    decision = {
        "state": "An observation",
        "question": "Which class?",
        "kind": "choice",
        "options": ["A", "B"],
    }

    def predict(requests):
        assert requests == [decision]
        return {
            "model_identity": identity,
            "predictions": [
                {
                    "model_identity": identity,
                    "kind": "choice",
                    "options": ["A", "B"],
                    "probabilities": [0.8, 0.8] if fault == "provider" else [0.8, 0.2],
                }
            ],
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 8, "completion_tokens": 0},
        }

    fake_modal.deploy("flow-test", "DecisionEndpoint.predict", predict)
    action = research.claim(lead, "publication", "serving", {"operation": "deploy"})
    node = {
        "kind": kind,
        "config": {
            "checks": [
                {
                    "decisions": [decision],
                    "response_schema": {
                        "type": "object",
                        "required": ["impossible"] if fault == "contract" else ["predictions"],
                    },
                }
            ]
        },
    }
    binding = {
        "kind": "deployment",
        "deployment": str(model.pk),
        "generation": str(model.deployment_generation),
        "allocation": model.serving_runtime["lease"]["allocation"],
        "job": str(model.finetuning_job_id),
    }
    observed = {"state": "completed", "outputs": {"deployment": binding}}
    if kind == "verify_deployment":
        arguments = {"deployment": str(model.pk), "checks": node["config"]["checks"]}
        node["operation"] = {
            "tool": "platform",
            "arguments": {"name": "verify_deployment", "arguments": arguments},
        }
        action.experiment_inputs = {"deployment": binding}
        action.save(update_fields=["experiment_inputs"])
        result = experiment_native.invoke(
            action, "verify_deployment", DeploymentCheck.model_validate(arguments)
        )
        research.complete(action, result, cost=0)
        observed = experiment_native.observe(action)

    assert experiment_serving.advance(action, node, observed)["state"] == "waiting"
    assert experiment_serving.advance(action, node, observed)["state"] == "waiting"
    request = InferenceRequest.objects.get(deployment=model)
    inference_requests.advance(request.pk)
    inference_requests.advance(request.pk)
    if fault:
        with pytest.raises(InputValidationError, match="Deployment check"):
            experiment_serving.advance(action, node, observed)
    else:
        result = experiment_serving.advance(action, node, observed)
        assert result["state"] == "completed"
        assert result["outputs"]["deployment"]["checks"] == [
            {"inference": str(request.pk), "state": "passed"}
        ]
    assert InferenceRequest.objects.filter(deployment=model).count() == 1

    if kind == "verify_deployment" and fault is None:
        infer_node = {
            "operation": {
                "tool": "serving",
                "arguments": {"operation": "infer", "decisions": [decision]},
            }
        }
        arguments = experiment_execution.arguments(infer_node, {"deployment": binding})
        infer = research.claim(lead, "infer-node", "serving", arguments)
        infer.experiment_inputs = {"deployment": binding}
        infer.save(update_fields=["experiment_inputs"])
        research.complete(
            infer, research_serving.invoke(infer, Serving.model_validate(arguments)), cost=0
        )
        request = InferenceRequest.objects.get(request_key=f"research:{infer.pk}")
        inference_requests.advance(request.pk)
        inference_requests.advance(request.pk)
        response = experiment_execution.observe(infer)
        assert response["state"] == "completed"
        assert response["outputs"]["response"]["inference"] == str(request.pk)
        stop = research.claim(
            lead, "stop-node", "serving", {"operation": "stop", "deployment": str(model.pk)}
        )
        stop.experiment_inputs = {"deployment": binding}
        stop.save(update_fields=["experiment_inputs"])
        stopped = research_serving.invoke(stop, Serving.model_validate(stop.arguments))
        research.complete(stop, stopped, cost=0)
        # A stopped deployment reads as closed, not as one still ready to serve.
        assert [item["state"] for item in stopped] == ["closed"]
        assert experiment_execution.observe(stop)["outputs"]["receipt"]["kind"] == "retirement"
        model.deployment_generation = uuid.uuid4()
        model.save(update_fields=["deployment_generation"])
        assert experiment_execution.observe(infer)["state"] == "superseded"
