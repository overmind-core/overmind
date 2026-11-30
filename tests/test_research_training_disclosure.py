import gzip
import json
from copy import copy, deepcopy
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import modal
import pytest
from conftest import frozen_dataset
from test_execution_settlement import in_worker
from test_experiment_training import authored_flow
from test_training_campaigns import campaign_setup, decision, proposal
from test_training_diagnostics import diagnostic
from test_training_live_campaign import hypothesis

from modal_shared.stacks import train_function_name
from overbae.core.errors import InputValidationError
from overbae.models import Cell, Dataset, TrainingCampaignDecision
from overbae.services import (
    context_graph,
    execution_mandates,
    experiment_training,
    native_training,
    research,
    research_agent,
    research_evidence,
    research_experiments,
    research_tools,
    training_agent,
    training_campaign_agent,
    training_campaigns,
    training_diagnostics,
    training_execution,
    training_preparation,
    training_provider,
)
from overbae.services.datasets import land, partition_plans
from overbae.services.sft_assets.preprocess import preprocess_rows
from overbae.services.training_campaign_contract import CampaignDecision, TrainingInspection
from overbae.services.training_sources import InputAccessChangedError
from tests.fakes.llm import tool_call

pytestmark = [pytest.mark.django_db, pytest.mark.covers("privacy")]


def reader(campaign, *, cells=()):
    work = research.create(
        campaign.project,
        user=campaign.created_by,
        request_key=str(uuid4()),
        objective="Inspect retained training evidence",
        task={"deliverable": "Recorded evidence"},
        context_roots=[f"training_campaign:{campaign.pk}", *(f"cell:{cell}" for cell in cells)],
        execution_mandate=execution_mandates.admission(
            roots=[f"cell:{cell}" for cell in cells],
            sources=[{"kind": "campaign", "id": str(campaign.pk), "descendants": False}],
        ),
        budget={},
    )
    return work.agents.get(parent__isnull=True)


def invoke(lead, tool, arguments):
    action = research.claim(lead, str(uuid4()), tool, arguments)
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    action.refresh_from_db()
    return action


def read(lead, reference, **arguments):
    return invoke(
        lead,
        "explore_context",
        {
            "operation": "read",
            "reference": reference,
            "length": 6000,
            **arguments,
        },
    )


def disclosed_strings(value):
    if isinstance(value, dict):
        return set().union(*(disclosed_strings(child) for child in value.values()))
    if isinstance(value, list):
        return set().union(*(disclosed_strings(child) for child in value))
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            return {value}
        return {value} | (disclosed_strings(decoded) if decoded != value else set())
    return set()


def seal(campaign, cell):
    source = Cell.objects.select_related("dataset").get(pk=cell)
    plan = partition_plans.request_plan(
        campaign.project,
        name="Reserve final examples",
        request_key=str(uuid4()),
        source_cell=source,
        recipe={"seed": 7, "fractions": {"train": 0.5, "final": 0.5}},
    )
    partition_plans.build(plan.pk)
    plan.refresh_from_db()
    assert plan.state == "completed", plan.error


def inspect_decision(campaign, fake_llm, *, role="train"):
    reply = CampaignDecision(
        action="inspect",
        proposal=None,
        inspection=TrainingInspection(kind="data", role=role, offset=0, limit=2),
        rationale="Inspect the retained examples",
        evidence=[f"campaign:{campaign.pk}"],
    )
    fake_llm.on(
        lambda request: request.schema_name == "CampaignDecision",
        reply.model_dump_json(exclude_unset=True),
    )
    episode = training_campaign_agent.run(campaign)
    assert episode.state == "completed"
    return episode


def independent_campaign(campaign, values):
    inputs = {}
    for role in ("train", "development"):
        dataset = Dataset.objects.create(
            project=campaign.project, name=f"control-{role}", intent="train"
        )
        land.land_rows(
            dataset,
            [decision(f"control-{role}", index) for index in range(4)],
            user=campaign.created_by,
        )
        dataset.refresh_from_db()
        inputs[f"{role}_cell"] = str(dataset.active_cell.pk)
    return training_campaigns.create(
        campaign.project,
        user=campaign.created_by,
        **{
            **values,
            **inputs,
            "request_key": "independent-control",
        },
    )


def test_training_inspection_rechecks_cell_grants_for_fresh_and_retained_pages(
    settings, tmp_path, fake_llm
):
    campaign, values = campaign_setup(settings, tmp_path)
    episode = inspect_decision(campaign, fake_llm)
    reference = f"training_campaign_decision:{episode.pk}"
    cells = [values["train_cell"], values["development_cell"]]
    allowed = reader(campaign, cells=cells)
    campaign_only = reader(campaign)
    hidden = "train 0"
    retained = read(allowed, reference)
    metadata = read(allowed, reference, path="/result/action")
    assert hidden in retained.result["content"]
    assert json.loads(metadata.result["content"]) == "inspect"
    assert hidden not in context_graph.canonical(read(campaign_only, reference).result)
    assert (
        json.loads(read(campaign_only, reference, path="/state").result["content"]) == "completed"
    )
    assert hidden not in context_graph.canonical(
        invoke(
            campaign_only,
            "training",
            {
                "operation": "inspect",
                "campaign": str(campaign.pk),
                "arguments": {},
            },
        ).result
    )

    original = deepcopy((episode.input, episode.result, retained.result, metadata.result))
    seal(campaign, values["train_cell"])
    with pytest.raises(InputValidationError):
        research_tools.source_cell(allowed.assignment, values["train_cell"])
    fresh = reader(campaign, cells=cells)
    assert hidden not in context_graph.canonical(read(fresh, reference).result)
    assert hidden not in context_graph.canonical(
        research_evidence.action_result(allowed.assignment, retained)
    )
    assert research_evidence.action_result(allowed.assignment, metadata) == metadata.result
    assert research_evidence.action_dependencies(allowed.assignment, metadata) == set()
    episode.refresh_from_db()
    retained.refresh_from_db()
    metadata.refresh_from_db()
    assert (episode.input, episode.result, retained.result, metadata.result) == original


@pytest.mark.django_db(transaction=True)
def test_training_page_sources_follow_actual_later_research_model_delivery(
    settings, tmp_path, fake_llm
):
    campaign, values = campaign_setup(settings, tmp_path)
    episode = inspect_decision(campaign, fake_llm)
    control = independent_campaign(campaign, values)
    control_episode = inspect_decision(control, fake_llm)
    cells = [
        binding["cell"]
        for item in (campaign, control)
        for binding in item.specification["inputs"].values()
    ]
    lead = reader(campaign, cells=cells)
    lead = research_agent.lease(lead.pk)
    first = tool_call(
        "explore_context",
        {"operation": "read", "reference": f"training_campaign_decision:{episode.pk}"},
    )
    second = tool_call(
        "explore_context",
        {"operation": "read", "reference": f"training_campaign_decision:{control_episode.pk}"},
    )
    second["id"] = "control-read"
    fake_llm.on(lambda request: bool(request.body.get("tools")), {"tool_calls": [first, second]})
    research_agent.think(lead, "read-training-receipts")
    lead.refresh_from_db()
    research_agent.run_tools(lead)
    fake_llm.on(
        lambda request: bool(request.body.get("tools")), "Observed train 0 and control-train 0"
    )
    research_agent.think(lead, "interpret-receipts")
    before = disclosed_strings(fake_llm.requests[-1].messages)
    assert "train 0" in before
    assert "control-train 0" in before
    lead.refresh_from_db()
    retained = deepcopy(lead.messages)
    seal(campaign, values["train_cell"])
    fake_llm.on(
        lambda request: bool(request.body.get("tools")), "Continue with the readable receipts"
    )
    research_agent.think(lead, "recheck-training-receipts")
    delivered = disclosed_strings(fake_llm.requests[-1].messages)
    assert "train 0" not in delivered
    assert "Observed train 0 and control-train 0" not in delivered
    assert "control-train 0" in delivered
    assert "train 0" in context_graph.canonical(retained)
    episode.refresh_from_db()
    assert "train 0" in context_graph.canonical(episode.result)


def test_preprocessing_preview_projection_keeps_counts_and_immutable_snapshot(
    settings, tmp_path, fake_modal, sft
):
    campaign, _ = campaign_setup(settings, tmp_path)
    settings.FINETUNING_BACKEND = "modal"
    source = frozen_dataset(
        campaign.project,
        [
            {
                "messages": [
                    {"role": "user", "content": f"question {index}"},
                    {"role": "assistant", "content": f"private answer {index}"},
                ]
            }
            for index in range(4)
        ],
        name="chat preparation",
        user=campaign.created_by,
    ).active_cell
    prep = training_preparation.request_preparation(source, "Qwen/Qwen3-8B", 4096)

    def prepare(_identifier, request):
        body = fake_modal.files[request["rows_path"].removeprefix("/data")]
        rows = [json.loads(line) for line in gzip.decompress(body).splitlines()]
        tokenizer = SimpleNamespace(decode=lambda tokens: "".join(chr(token) for token in tokens))

        def tokenize(_tokenizer, _model, messages, _tools):
            tokens = [0, *(ord(char) for char in messages[-1]["content"])]
            return {"input_ids": tokens, "labels": [-100, *tokens[1:]]}

        _, report = preprocess_rows(
            rows, tokenizer, request["model"], request["context_length"], tokenize
        )
        return report

    fake_modal.deploy(
        prep.config["runtime"]["app"],
        "prepare_" + training_preparation.train_function_name(prep.config["stack"]),
        prepare,
    )
    training_preparation.advance(prep.pk)
    training_preparation.advance(prep.pk)
    prep.refresh_from_db()
    assert prep.state == "ready", prep.error
    assert "private answer 0" in context_graph.canonical(prep.report)
    lead = reader(campaign, cells=[source.pk])
    reference = f"training_preparation:{prep.pk}"
    retained = read(lead, reference)
    counts = read(lead, reference, path="/report/rows")
    assert json.loads(counts.result["content"]) == 4
    context_graph.refresh(campaign.project)
    snapshot = context_graph.capture(
        campaign.project,
        roots=[reference],
        purpose="training",
        request_key="preview-snapshot",
        depth=0,
    )
    before = deepcopy((prep.report, snapshot.manifest, snapshot.fingerprint))
    assert "private answer 0" in context_graph.canonical(training_agent.context_packet(snapshot))
    seal(campaign, source.pk)
    packet = training_agent.context_packet(snapshot)
    facts = next(node["facts"] for node in packet["nodes"] if node["reference"] == reference)
    assert facts["report"]["rows"] == 4 and facts["config"] == prep.config
    assert "private answer 0" not in context_graph.canonical(packet)
    assert "private answer 0" not in context_graph.canonical(
        research_evidence.action_result(lead.assignment, retained)
    )
    assert research_evidence.action_result(lead.assignment, counts) == counts.result
    assert research_evidence.action_dependencies(lead.assignment, counts) == set()
    prep.refresh_from_db()
    snapshot.refresh_from_db()
    assert (prep.report, snapshot.manifest, snapshot.fingerprint) == before


def test_native_diagnostic_rechecks_stdout_observations_and_their_duplicate_packets(
    settings, tmp_path, fake_modal
):
    campaign, episode = diagnostic(settings, tmp_path, fake_modal)
    episode = training_diagnostics.advance(episode)
    submission = episode.result["diagnostic"]["submission"]
    exported = fake_modal.files[f"{submission['evidence_volume']}:evidence/train.jsonl"]
    observed = json.loads(exported.splitlines()[0])
    hidden = observed["input"]["decision"]["state"]
    fake_modal.files[f"{submission['volume']}:output/stdout.txt"] = hidden.encode()
    fake_modal.files[f"{submission['volume']}:output/result.json"] = json.dumps(
        {"observed": observed}
    ).encode()
    modal.Sandbox.from_id(submission["provider_id"]).exit_code = 0
    episode = training_diagnostics.advance(episode)
    assert episode.state == "completed"
    lead = reader(
        campaign, cells=[binding["cell"] for binding in campaign.specification["inputs"].values()]
    )
    before = invoke(
        lead, "training", {"operation": "inspect", "campaign": str(campaign.pk), "arguments": {}}
    )
    assert hidden in context_graph.canonical(before.result)
    original = deepcopy((episode.input, episode.result, before.result))
    seal(campaign, submission["inputs"]["train"]["cell"])
    after = invoke(
        lead, "training", {"operation": "inspect", "campaign": str(campaign.pk), "arguments": {}}
    ).result
    assert hidden not in context_graph.canonical(after)
    assert after["campaign"]["id"] == str(campaign.pk)
    assert after["campaign"]["diagnostics"][0]["outcome"]["state"] == "completed"
    assert after["campaign"]["diagnostics"][0]["outcome"]["exit_code"] == 0
    assert hidden not in context_graph.canonical(
        research_evidence.action_result(lead.assignment, before)
    )
    episode.refresh_from_db()
    before.refresh_from_db()
    assert (episode.input, episode.result, before.result) == original


def test_authored_trial_investigation_job_and_program_use_their_retained_author(
    settings, tmp_path, fake_llm
):
    campaign, values = campaign_setup(settings, tmp_path)
    hidden = "train 0"
    reply = CampaignDecision.model_validate(
        {
            "action": "trial",
            "proposal": proposal(
                name=hidden,
                rationale=hidden,
                procedure="authored",
                implementation=hidden,
                hyperparameters={**proposal()["hyperparameters"], "seed": 713},
            ),
            "hypothesis": {**hypothesis(), "prediction": hidden},
            "rationale": hidden,
            "evidence": [f"campaign:{campaign.pk}"],
        }
    )
    fake_llm.on(
        lambda request: request.schema_name == "CampaignDecision",
        reply.model_dump_json(exclude_unset=True),
    )
    episode = training_campaign_agent.run(campaign)
    assert episode.state == "completed"
    trial = campaign.trials.get()
    investigation = campaign.investigations.get()
    assert native_training.author(trial.job) is None
    author = trial.job.agent_runs.get(reason="setup")
    fake_llm.on(
        lambda request: request.schema_name == "ProgramProposal",
        json.dumps(
            {
                "rationale": hidden,
                "evidence": [f"training_run:{trial.job_id}"],
                "files": [{"path": f"{hidden}.py", "source": "pass\n"}],
                "entrypoint": f"{hidden}.py",
                "controls": ["stop"],
                "checks": [hidden],
                "parameters": {},
            }
        ),
    )
    author = training_agent.run(author)
    assert author.state == "completed"
    program = native_training.author(trial.job)
    execution = training_execution.begin(
        trial.job,
        program=program,
        context=program.context,
        request_key="readable-control",
        configuration=trial.job.hyperparameters,
        limits=trial.job.hyperparameters["execution_limits"],
    )
    control = training_execution.request_control(
        execution,
        request_key="user-stop",
        expected_revision=0,
        operation="stop",
        arguments={},
        origin="user",
        reason="Stop the admitted run",
    )
    control_reference = f"training_control:{control.pk}"
    references = [
        f"training_trial:{trial.pk}",
        f"training_investigation:{investigation.pk}",
        f"training_run:{trial.job_id}",
        f"training_agent_run:{author.pk}",
        f"training_program:{program.pk}",
    ]
    lead = reader(campaign, cells=[values["train_cell"], values["development_cell"]])
    retained = [read(lead, reference) for reference in references]
    assert all(hidden in context_graph.canonical(action.result) for action in retained)
    assert json.loads(read(lead, control_reference).result["content"])["reason"] == control.reason
    context_graph.refresh(campaign.project)
    snapshot = context_graph.capture(
        campaign.project,
        roots=references,
        purpose="training",
        request_key="authored-receipts",
        depth=0,
    )
    before = deepcopy(
        (episode.input, episode.result, author.input, author.result, snapshot.manifest)
    )
    seal(campaign, values["train_cell"])
    assert all(
        hidden not in context_graph.canonical(read(lead, reference).result)
        for reference in references
    )
    assert all(
        hidden
        not in context_graph.canonical(research_evidence.action_result(lead.assignment, action))
        for action in retained
    )
    assert hidden not in context_graph.canonical(training_agent.context_packet(snapshot))
    found = invoke(
        lead, "explore_context", {"operation": "search", "kind": "training_investigation"}
    ).result
    assert hidden not in context_graph.canonical(found)
    assert str(investigation.pk) in context_graph.canonical(found)
    assert json.loads(read(lead, control_reference).result["content"])["reason"] == control.reason
    episode.refresh_from_db()
    author.refresh_from_db()
    snapshot.refresh_from_db()
    assert (episode.input, episode.result, author.input, author.result, snapshot.manifest) == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.covers("work-once")
def test_duplicate_planner_run_keeps_one_provider_call_and_its_original_source_proof(
    settings, tmp_path, fake_llm
):
    campaign, values = campaign_setup(settings, tmp_path)
    episode = training_campaign_agent.claim(campaign)
    assert episode is not None
    entered, release, counter_lock = Event(), Event(), Lock()
    delivered = []

    def reply(request):
        packet = json.loads(request.messages[-1]["content"])
        with counter_lock:
            delivered.append(packet)
            ordinal = len(delivered)
        if ordinal == 1:
            entered.set()
            assert release.wait(20), "The first planner response was not released"
        return CampaignDecision(
            action="inspect",
            proposal=None,
            inspection=TrainingInspection(kind="data", role="train", offset=0, limit=1),
            rationale="First admitted decision" if ordinal == 1 else "Duplicate decision",
            evidence=[f"campaign:{campaign.pk}"],
        ).model_dump_json(exclude_unset=True)

    fake_llm.on(lambda request: request.schema_name == "CampaignDecision", reply)

    def run_once():
        retained = TrainingCampaignDecision.objects.select_related(
            "campaign__context", "campaign__created_by"
        ).get(pk=episode.pk)
        return training_campaign_agent.run(retained.campaign, episode=retained)

    with in_worker(run_once) as running:
        try:
            assert entered.wait(20), "The planner did not reach the provider boundary"
            episode.refresh_from_db()
            original = deepcopy(episode.input["disclosure_sources"])
            assert original["packet"] == context_graph.fingerprint(delivered[0])
            assert {values["train_cell"], values["development_cell"]} <= set(original["cells"])
            assert "unresolved_evidence" not in original["cells"]
            duplicate = run_once()
            episode.refresh_from_db()
            retained_while_first_waited = deepcopy(episode.input["disclosure_sources"])
        finally:
            release.set()
        accepted = running.result(timeout=20)

    requests = [
        request for request in fake_llm.requests if request.schema_name == "CampaignDecision"
    ]
    assert len(requests) == 1
    assert duplicate is None
    assert accepted is not None and accepted.pk == episode.pk and accepted.state == "completed"
    episode.refresh_from_db()
    assert episode.result["rationale"] == "First admitted decision"
    assert campaign.decisions.filter(state="completed").count() == 1
    assert episode.input["disclosure_sources"] == retained_while_first_waited == original
    assert original["packet"] == context_graph.fingerprint(
        json.loads(requests[0].messages[-1]["content"])
    )


@pytest.mark.parametrize("boundary", ["stage", "claim"])
def test_unknown_program_requires_unrestricted_project_scope(
    settings, tmp_path, fake_modal, boundary
):
    campaign, _ = campaign_setup(settings, tmp_path)
    trial = training_campaigns.propose(
        campaign, proposal=proposal(), request_key="standalone-program"
    )
    program = training_execution.retain_program(
        campaign.project,
        context=campaign.context,
        files={"train.py": "print('standalone custom program')\n"},
        manifest={
            "entrypoint": "train.py",
            "runtime": campaign.runtime,
            "objective": trial.job.hyperparameters.get("objective", "sft"),
            "controls": ["stop"],
            "parameters": {},
        },
    )
    original = deepcopy((program.files, program.manifest, program.fingerprint))
    execution = training_execution.begin(
        trial.job,
        program=program,
        context=campaign.context,
        request_key="standalone-program",
        configuration={},
        limits=trial.job.hyperparameters["execution_limits"],
    )
    fake_modal.deploy(campaign.runtime["app"], train_function_name("default"), lambda: None)
    arguments = {
        "run_id": "standalone-program",
        "engine_environment": {
            "UNSLOTH_IMAGE": "default",
            "BASE_MODEL_PATH": "/weights/.base_models/fixture",
            "LEARNING_RATE": "0.0001",
        },
        "gpu_type": "H100",
        "gpu_count": 1,
    }
    package = training_provider.stage(execution, **arguments)
    assert (
        fake_modal.files[f"{package['volume']}:program/train.py"]
        == program.files["train.py"].encode()
    )
    unrelated = frozen_dataset(
        campaign.project,
        [decision("independent holdout", index) for index in range(4)],
        name="Independent final data",
        contract="train",
        user=campaign.created_by,
    )
    seal(campaign, unrelated.active_cell.pk)
    training_campaigns.require_readable_inputs(campaign)
    assert trial.job.cell_id is not None and trial.job.validation_enabled
    fake_modal.files.clear()
    with pytest.raises(InputAccessChangedError):
        if boundary == "stage":
            training_provider.stage(execution, **arguments)
        else:
            training_provider.claim(execution, package)
    execution.refresh_from_db()
    program.refresh_from_db()
    assert execution.state == "qualifying" and execution.submission == {}
    assert not fake_modal.files and not fake_modal.sandboxes
    assert (program.files, program.manifest, program.fingerprint) == original


@pytest.mark.django_db(transaction=True)
def test_experiment_training_source_rechecks_grants_and_seals_for_fresh_and_retained_pages(
    settings, tmp_path, fake_llm
):
    experiment, revision, run, receipt = authored_flow(
        settings, tmp_path, fake_llm, explicit_program=False
    )
    campaign = run.campaigns.get(pk=receipt.action.result["id"])
    stage = next(node for node in receipt.scope.document["nodes"] if node["id"] == "train")
    with patch("overbae.tasks.training_campaigns.advance.delay"):
        experiment_training.advance(receipt.action, stage)
    job = campaign.trials.get().job
    assert native_training.author(job) is None
    author = job.agent_runs.get(reason="setup")
    hidden = "train 0"
    filename = f"{hidden}.py"
    source = f"# {hidden}\nfrom training_runtime.engine import train\ntrain()\n"

    def authored(request):
        assert hidden in request.text
        return json.dumps(
            {
                "rationale": "Use the admitted training recipe",
                "evidence": [f"training_run:{job.pk}"],
                "files": [{"path": filename, "source": source}],
                "entrypoint": filename,
                "controls": ["stop", "checkpoint", "evaluate"],
                "checks": ["Run isolated optimizer qualification"],
                "parameters": {},
            }
        )

    fake_llm.on(lambda request: request.schema_name == "ProgramProposal", authored)
    author = training_agent.run(author)
    assert author.state == "completed", author.result
    program = native_training.author(job)
    execution = training_execution.begin(
        job,
        program=program,
        context=program.context,
        request_key="inspect-retained-flow-source",
        configuration=job.hyperparameters,
        limits=job.hyperparameters["execution_limits"],
    )
    experiment.refresh_from_db()
    empty = research_experiments.revise(
        experiment,
        expected_version=experiment.version,
        document={"nodes": [], "edges": []},
        request_key="inspect-historical-source",
    )

    def source_reader(cells):
        assignment = research_experiments.start(
            experiment,
            campaign.created_by,
            revision=empty.number,
            request_key=str(uuid4()),
            instructions="Inspect the retained source of the earlier training stage",
            budget={},
            execution_mandate=execution_mandates.admission(
                experiment=experiment.pk,
                authority="observe",
                sources=[
                    {
                        "kind": "cell",
                        "id": str(cell.pk),
                        "fingerprint": cell.fingerprint,
                        "descendants": False,
                    }
                    for cell in Cell.objects.filter(pk__in=cells)
                ],
            ),
        )
        return assignment.agents.get(parent__isnull=True)

    arguments = {"operation": "source", "id": "train", "revision": revision.number}
    restricted = source_reader([])
    for request in (arguments, {**arguments, "file": filename}):
        projected = invoke(restricted, "experiment", request).result
        assert hidden not in context_graph.canonical(projected)
        assert projected["access"] == "sealed_data"
        assert projected["training_program"] == str(program.pk)
        assert projected["training_execution"] == str(execution.pk)
    research.stop(restricted.assignment)
    assert research_agent.settle_stop(restricted.assignment_id)

    cells = [binding["cell"] for binding in campaign.specification["inputs"].values()]
    lead = research_agent.lease(source_reader(cells).pk)
    inventory_call = tool_call("experiment", arguments)
    file_call = tool_call("experiment", {**arguments, "file": filename})
    inventory_call["id"], file_call["id"] = "source-inventory", "source-file"
    fake_llm.on(
        lambda request: bool(request.body.get("tools")),
        {"tool_calls": [inventory_call, file_call]},
    )
    research_agent.think(lead, "read-retained-source")
    lead.refresh_from_db()
    research_agent.run_tools(lead)
    retained = list(lead.actions.filter(tool="experiment").order_by("created_at", "pk"))
    assert len(retained) == 2
    for action in retained:
        assert action.state == "completed", action.result
        assert action.result["training_program"] == str(program.pk)
        assert action.result["training_execution"] == str(execution.pk)
        assert action.result["manifest"] == program.manifest
        assert action.result["inventory"][0]["path"] == filename
        assert hidden in context_graph.canonical(action.result)
    assert (
        next(action for action in retained if action.arguments.get("file")).result["file"][
            "content"
        ]
        == source
    )
    fake_llm.on(lambda request: bool(request.body.get("tools")), "Source inspected")
    research_agent.think(lead, "observe-retained-source")
    assert hidden in fake_llm.requests[-1].text
    lead.refresh_from_db()
    original = deepcopy(
        (program.files, program.manifest, execution.program_id, [a.result for a in retained])
    )
    seal(campaign, campaign.specification["inputs"]["train"]["cell"])
    for request in (arguments, {**arguments, "file": filename}):
        fresh = invoke(lead, "experiment", request).result
        assert hidden not in context_graph.canonical(fresh)
        assert fresh["access"] == "sealed_data"
        assert fresh["training_program"] == str(program.pk)
        assert fresh["training_execution"] == str(execution.pk)
    for action in retained:
        assert hidden not in context_graph.canonical(
            research_evidence.action_result(lead.assignment, action)
        )
        assert hidden not in context_graph.canonical(research_agent.tool_observation(action))
        historical = copy(action)
        historical.result = {
            key: value
            for key, value in action.result.items()
            if key not in {"training_program", "training_execution"}
        }
        assert hidden not in context_graph.canonical(
            research_evidence.action_result(lead.assignment, historical)
        )
    fake_llm.on(
        lambda request: bool(request.body.get("tools")), "Continue with structural evidence"
    )
    research_agent.think(lead, "recheck-retained-source")
    assert hidden not in fake_llm.requests[-1].text
    program.refresh_from_db()
    execution.refresh_from_db()
    for action in retained:
        action.refresh_from_db()
    assert (
        program.files,
        program.manifest,
        execution.program_id,
        [a.result for a in retained],
    ) == original
