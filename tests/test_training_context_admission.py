import json
from copy import deepcopy
from threading import Event
from types import SimpleNamespace

import pytest
from django.db import connection
from test_execution_settlement import in_worker
from test_experiment_assets import checkpoint_schema as checkpoint_schema
from test_experiment_assets import failed_component_flow
from test_experiment_preparation import research_source_sandbox as research_source_sandbox
from test_experiment_preparation import seal_preparation_source
from test_training_agent import authoring_response

from modal_shared.training_control import default_limits
from overbae.api.serializers import FinetuningJobSerializer
from overbae.models import Cell
from overbae.services import (
    context_graph,
    training_agent,
    training_campaign_agent,
    training_campaigns,
    training_sources,
)
from overbae.services.training_campaign_contract import CampaignDecision, TrainingInspection

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("privacy")]


def seal_during_model_authorization(
    episode, work, private, inputs, fake_llm, schema_name, *, admission_lock
):
    entered, release, sealed = Event(), Event(), Event()
    locks = 0
    table = type(episode)._meta.db_table

    def authorize():
        def hold(execute, sql, params, many, context):
            nonlocal locks
            if sql.startswith("SELECT") and f'FROM "{table}"' in sql and "FOR UPDATE" in sql:
                locks += 1
            if (
                locks == admission_lock
                and sql.startswith('SELECT "overbae_researchassignment"."specification"')
                and not entered.is_set()
            ):
                # The final authority check has locked its episode but has not read seals yet.
                entered.set()
                assert release.wait(20), "The final admission source check was not released"
                assert sealed.is_set()
            return execute(sql, params, many, context)

        with connection.execute_wrapper(hold):
            return work()

    with in_worker(authorize) as future:
        try:
            assert entered.wait(20), "The final model authorization did not reach its source check"
            assert not [
                request for request in fake_llm.requests if request.schema_name == schema_name
            ]
            seal_preparation_source(private, f"seal-before-model-admission-{schema_name}")
            training_sources.require_readable_inputs(private.project, inputs)
            sealed.set()
        finally:
            release.set()
        return future.result(timeout=20)


def test_campaign_reprojects_secondary_source_after_final_model_authorization(
    settings, tmp_path, fake_llm
):
    initial, values, private, _, _, _, node, hidden = failed_component_flow(settings, tmp_path)
    campaign = training_campaigns.create(
        initial.project,
        user=initial.created_by,
        **{**values, "request_key": "secondary-source-model-admission"},
    )
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    retained_input = deepcopy(episode.input)
    retained_snapshot = deepcopy(campaign.context.manifest)
    assert hidden in context_graph.canonical(retained_input["context"])
    assert f"node_execution:{node.pk}" in {
        item["reference"] for item in retained_input["context"]["nodes"]
    }
    reply = CampaignDecision(
        action="inspect",
        proposal=None,
        inspection=TrainingInspection(kind="data", role="development", offset=0, limit=1),
        rationale="Inspect the independently readable development input",
        evidence=[f"campaign:{campaign.pk}"],
    )

    def answer(request):
        assert not connection.in_atomic_block
        return reply.model_dump_json(exclude_unset=True)

    fake_llm.on(lambda request: request.schema_name == "CampaignDecision", answer)
    completed = seal_during_model_authorization(
        episode,
        lambda: training_campaign_agent.run(campaign, episode=episode),
        private,
        [values["train_cell"], values["development_cell"]],
        fake_llm,
        "CampaignDecision",
        admission_lock=1,
    )
    assert completed.state == "completed"
    requests = [
        request for request in fake_llm.requests if request.schema_name == "CampaignDecision"
    ]
    assert len(requests) == 1
    packet = json.loads(requests[0].messages[-1]["content"])
    assert hidden not in requests[0].text
    assert "train 0" in context_graph.canonical(packet)
    assert packet["evidence_references"] == retained_input["evidence_references"]
    assert [item["reference"] for item in packet["context"]["nodes"]] == [
        item["reference"] for item in retained_input["context"]["nodes"]
    ]
    assert len(training_campaign_agent.decision_prompt(packet).encode()) <= len(
        training_campaign_agent.decision_prompt(retained_input).encode()
    )
    episode.refresh_from_db()
    campaign.refresh_from_db()
    campaign.context.refresh_from_db()
    node.refresh_from_db()
    assert {
        key: value for key, value in episode.input.items() if key != "disclosure_sources"
    } == retained_input
    proof = episode.input["disclosure_sources"]
    assert proof["packet"] == context_graph.fingerprint(packet)
    assert {values["train_cell"], values["development_cell"]} <= set(proof["cells"])
    assert str(private.active_cell.pk) not in proof["cells"]
    assert "disclosure_sources" not in packet
    assert campaign.context.manifest == retained_snapshot
    assert campaign.state == "running" and not campaign.trials.exists()
    assert hidden in node.error


def test_training_reprojects_secondary_source_without_growing_reserved_prompt(
    settings, tmp_path, fake_llm
):
    initial, values, private, _, _, _, node, hidden = failed_component_flow(settings, tmp_path)
    train = Cell.objects.select_related("dataset").get(pk=values["train_cell"])
    development = Cell.objects.select_related("dataset").get(pk=values["development_cell"])
    serializer = FinetuningJobSerializer(
        data={
            "project": str(initial.project_id),
            "dataset": str(train.dataset_id),
            "cell": str(train.pk),
            "validation_dataset": str(development.dataset_id),
            "validation_cell": str(development.pk),
            "validation_enabled": True,
            "base_model": values["allowed_models"][0],
            "hyperparameters": {"execution_limits": default_limits(), "max_steps": 20},
            "eval_model_before": False,
            "eval_model_after": False,
            "request_key": "native-secondary-source-admission",
        },
        context={
            "request": SimpleNamespace(user=initial.created_by),
            "training_runtime": initial.runtime,
        },
    )
    serializer.is_valid(raise_exception=True)
    job = serializer.save(triggered_by=initial.created_by)
    episode = training_agent.enqueue(job, reason="setup", request_key="secondary-source-authoring")
    retained_input = deepcopy(episode.input)
    retained_snapshot = deepcopy(episode.context.manifest)
    selected = training_agent.context_packet(episode.context)
    assert f"node_execution:{node.pk}" in {item["reference"] for item in selected["nodes"]}
    assert hidden in context_graph.canonical(selected)

    def answer(request):
        assert not connection.in_atomic_block
        return authoring_response(episode)

    fake_llm.on(lambda request: request.schema_name == "ProgramProposal", answer)
    completed = seal_during_model_authorization(
        episode,
        lambda: training_agent.run(episode),
        private,
        [train.pk, development.pk],
        fake_llm,
        "ProgramProposal",
        # Native run claims once before preparation, then locks again at final authorization.
        admission_lock=2,
    )
    assert completed.state == "completed"
    requests = [
        request for request in fake_llm.requests if request.schema_name == "ProgramProposal"
    ]
    assert len(requests) == 1
    request = requests[0]
    text = request.messages[-1]["content"]
    packet = json.loads(text)
    assert hidden not in request.text
    assert "train 0" in context_graph.canonical(packet["context"])
    assert [item["reference"] for item in packet["context"]["nodes"]] == [
        item["reference"] for item in selected["nodes"]
    ]
    assert (
        packet["evidence_references"] == request.schema["properties"]["evidence"]["items"]["enum"]
    )
    reserved_text = context_graph.canonical({**packet, "context": selected})
    assert len(text.encode()) <= len(reserved_text.encode())
    episode.refresh_from_db()
    episode.context.refresh_from_db()
    node.refresh_from_db()
    assert {key: episode.input[key] for key in retained_input} == retained_input
    assert episode.context.manifest == retained_snapshot and hidden in node.error
    assert episode.input["cost_reservation_usd"] > 0
    assert episode.input["max_output_tokens"] == request.body["max_tokens"]
    assert not job.executions.exists()
