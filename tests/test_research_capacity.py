import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, transaction
from django.db.models import Sum
from django.utils import timezone
from factories import make_capability, make_member, make_project, make_span, make_user
from rest_framework.test import APIClient
from temporalio.testing import WorkflowEnvironment
from test_research_experiments import case, setup_experiment, start
from test_research_request_edits import invoke, reviewer
from test_research_runtime import publish
from test_research_triggers import occurrence, payload, settings_for, subscription
from test_training_campaigns import campaign_setup, decision

from overbae.core.errors import InputValidationError
from overbae.models import (
    Cell,
    Dataset,
    ProjectMembership,
    ResearchAssignment,
    ResearchExperiment,
    ResearchExperimentTrigger,
    ResearchTriggerEvent,
    ResearchTriggerFire,
    Span,
    TrainingCampaign,
)
from overbae.services import (
    experiment_checkpoints,
    experiment_conversation,
    experiment_engine,
    research,
    research_agent,
    research_questions,
    research_runtime,
    research_tools,
    research_triggers,
    training_campaigns,
)
from overbae.services.datasets import land, measure, paths, store
from overbae.tasks import training_campaigns as campaign_tasks
from tests.fakes.network_proxy import serve
from tests.journeys.stack import restart_waiting_question

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.covers("capacity"),
    pytest.mark.load,
]


def failure_subscription(experiment, user):
    capability = make_capability(experiment.project, "Measured failures")
    response = research_triggers.create(
        experiment,
        user,
        request_key="failures",
        **{
            **settings_for(experiment, kind="failing_traces"),
            "capability": str(capability.pk),
            "threshold": 1,
        },
    )
    return ResearchExperimentTrigger.objects.get(pk=response["id"]), capability


def scan_to_completion(trigger):
    ResearchExperimentTrigger.objects.filter(pk=trigger.pk).update(
        next_at=timezone.now() - timedelta(seconds=1)
    )
    for _ in range(20):
        research_triggers.match_source(trigger.pk)
        if not trigger.scans.filter(state="building").exists():
            return trigger.fires.order_by("received_at", "pk").last()
    raise AssertionError("The bounded scan did not settle")


def test_large_healthy_source_makes_bounded_progress_without_starving_another_project():
    experiment, user, _ = setup_experiment()
    trigger, capability = failure_subscription(experiment, user)
    for index in range(601):
        make_span(
            experiment.project, trace_id=f"{index:032x}", capability=capability, status_code=0
        )
    other, other_user, _ = setup_experiment()
    cold, _ = subscription(other, other_user, kind="api")
    research_triggers.receive(other, other_user, payload("cold-project"))
    assert research_triggers.match_source(trigger.pk) == 0
    scan = trigger.scans.get()
    assert scan.total == 200 and scan.state == "building"
    assert research_triggers.pending_due()
    research_triggers.match_events()
    research_triggers.reconcile()
    assert cold.fires.get().assignment_id is not None
    for _ in range(4):
        research_triggers.match_events()
    scan.refresh_from_db()
    assert scan.state == "completed" and scan.total == 601 and scan.failing == 0
    assert not trigger.fires.exists()


def test_finite_burst_over_two_pages_drains_and_does_not_starve_a_cold_project():
    experiment, user, _ = setup_experiment()
    run = start(experiment, user)
    settings = {
        **settings_for(experiment, kind="api", target="wake", assignment=run),
        "max_sends": None,
    }
    result = research_triggers.create(experiment, user, request_key="burst", **settings)
    trigger = ResearchExperimentTrigger.objects.get(pk=result["id"])
    for index in range(450):
        research_triggers.receive(experiment, user, payload(f"burst-{index}"))
    other, other_user, _ = setup_experiment()
    cold, _ = subscription(other, other_user, kind="api")
    research_triggers.receive(other, other_user, payload("cold-project"))
    for _ in range(4):
        research_triggers.match_events()
    assert trigger.fires.count() == 450
    research_triggers.reconcile()
    assert cold.fires.get().assignment_id is not None
    for _ in range(450):
        research_triggers.reconcile()
        if not trigger.fires.filter(state="pending").exists():
            break
    assert trigger.fires.filter(state="completed", assignment=run).count() == 450
    assert run.events.filter(kind="trigger_evidence").count() == 450
    trigger.refresh_from_db()
    assert trigger.sends == 450
    assert (
        ResearchAssignment.objects.filter(execution_mandate__experiment=str(experiment.pk)).count()
        == 1
    )


def test_large_retained_manifest_pages_exact_evidence_and_suppresses_a_subset():
    experiment, user, _ = setup_experiment()
    trigger, capability = failure_subscription(experiment, user)
    for index in range(405):
        make_span(
            experiment.project, trace_id=f"{index:032x}", capability=capability, status_code=2
        )
    first = scan_to_completion(trigger)
    assert first.evidence["failing"] == 405 and "manifest" not in first.evidence
    cursor, entries = 0, []
    while cursor is not None:
        result = research_triggers.inspect(
            experiment, evidence_fire=first.pk, evidence_cursor=cursor, limit=73
        )["evidence_page"]
        assert len(result["entries"]) <= 73
        entries.extend(result["entries"])
        cursor = result["next_cursor"]
    assert len({entry["span"] for entry in entries}) == 405
    other, _, _ = setup_experiment()
    with pytest.raises(InputValidationError):
        research_triggers.inspect(other, evidence_fire=first.pk)
    old = [entry["span"] for entry in entries[:205]]
    Span.objects.filter(pk__in=old).update(received_at=timezone.now() - timedelta(hours=7))
    subset = scan_to_completion(trigger)
    assert subset.pk != first.pk and subset.evidence["failing"] == 200
    assert research_triggers.admit(first.pk).state == "admitted"
    assert research_triggers.admit(subset.pk).reason_code == "unchanged_evidence"


def test_corrupt_oldest_manifest_fails_without_blocking_other_projects():
    experiment, user, _ = setup_experiment()
    trigger, capability = failure_subscription(experiment, user)
    make_span(experiment.project, trace_id="a" * 32, capability=capability, status_code=2)
    damaged = occurrence(trigger)
    trigger.scans.get().chunks.update(entries={})
    other, other_user, _ = setup_experiment()
    healthy, _ = subscription(other, other_user)
    occurrence(healthy)
    research_triggers.reconcile()
    damaged.refresh_from_db()
    assert damaged.state == "failed" and damaged.reason_code == "input_unavailable"
    assert not damaged.assignment_id
    assert healthy.fires.get().state == "admitted"
    assert ResearchTriggerFire.objects.filter(state="admitted").count() == 1


def fresh_connection(call, *args):
    close_old_connections()
    try:
        return call(*args)
    finally:
        connection.close()


def finish_source_flow(assignment_id):
    experiment_engine.advance(assignment_id)
    run = ResearchAssignment.objects.get(pk=assignment_id)
    assert run.state == "completed", run.result
    return run


@pytest.mark.load
@pytest.mark.covers("capacity")
def test_run_burst_serializes_distinct_fires_with_a_racing_human():
    experiment, user, _ = setup_experiment()
    with experiment_checkpoints.store() as checkpointer:
        checkpointer.setup()
    settings = settings_for(experiment, kind="api", target="run", authority="act")
    settings["configuration"]["revision"] = experiment.version
    settings["max_sends"] = None
    created = research_triggers.create(experiment, user, request_key="run-burst", **settings)
    trigger = ResearchExperimentTrigger.objects.get(pk=created["id"])
    requests = [payload(f"run-burst-{index}") for index in range(450)]
    deliveries = requests + requests[::100]
    receiving = Barrier(4)

    def receive_batch(batch):
        receiving.wait(timeout=20)
        return [
            research_triggers.receive(experiment, user, request)["event_id"] for request in batch
        ]

    with patch("overbae.tasks.research.fire_triggers.delay"):
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(fresh_connection, receive_batch, deliveries[index::4])
                for index in range(4)
            ]
            event_ids = [identity for future in futures for identity in future.result(timeout=90)]
        assert len(set(event_ids)) == 450
        assert (
            ResearchTriggerEvent.objects.filter(experiment=experiment).aggregate(
                count=Sum("duplicate_deliveries")
            )["count"]
            == len(deliveries) - 450
        )

        other, other_user, _ = setup_experiment()
        cold, _ = subscription(other, other_user, kind="api")
        research_triggers.receive(other, other_user, payload("cold-project"))
        scope = ResearchExperiment.objects.filter(pk__in=[experiment.pk, other.pk])
        for _ in range(4):
            assert research_triggers.match_events(experiments=scope) <= research_triggers.PAGE
            if trigger.fires.count() == 450 and cold.fires.count() == 1:
                break
        assert trigger.fires.count() == 450
        assert cold.fires.count() == 1
        identities = list(trigger.fires.order_by("received_at", "pk").values_list("pk", flat=True))
        waiting = [Event(), Event()]

        def admit_behind_human(identifier, index):
            def observe(execute, sql, params, many, context):
                if "FOR UPDATE" in sql.upper() and ResearchExperiment._meta.db_table in sql:
                    waiting[index].set()
                return execute(sql, params, many, context)

            with connection.execute_wrapper(observe):
                result = research_triggers.admit(identifier)
            return result.state, result.reason_code, result.assignment_id

        with ThreadPoolExecutor(max_workers=2) as pool:
            with transaction.atomic():
                ResearchExperiment.objects.select_for_update().get(pk=experiment.pk)
                futures = [
                    pool.submit(fresh_connection, admit_behind_human, identifier, index)
                    for index, identifier in enumerate(identities[:2])
                ]
                assert all(event.wait(timeout=20) for event in waiting)
                assert all(not future.done() for future in futures)
                human = experiment_engine.start(
                    experiment,
                    user,
                    revision=experiment.version,
                    request_key="human-wins-row-lock",
                    budget={},
                )
            results = [future.result(timeout=30) for future in futures]
        assert results == [
            ("pending", "active_work", None),
            ("pending", "earlier_pending_fire", None),
        ]
        trigger.refresh_from_db()
        assert trigger.sends == 0
        assert not trigger.fires.filter(assignment__isnull=False).exists()
        finish_source_flow(human.pk)

        due = list(
            trigger.fires.filter(state="pending", next_attempt_at__lte=timezone.now())
            .order_by("received_at", "pk")
            .values_list("pk", flat=True)[:2]
        )
        assert len(due) == 2
        admission = Barrier(2)

        def admit_distinct(identifier):
            admission.wait(timeout=20)
            result = research_triggers.admit(identifier)
            return result.pk, result.state, result.assignment_id

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(fresh_connection, admit_distinct, key) for key in due]
            outcomes = [future.result(timeout=30) for future in futures]
        admitted = [item for item in outcomes if item[1] == "admitted"]
        assert len(admitted) == 1
        assert sum(item[1] == "pending" and item[2] is None for item in outcomes) == 1
        winner, _, assignment_id = admitted[0]
        assert research_triggers.admit(winner).assignment_id == assignment_id
        trigger.refresh_from_db()
        assert trigger.sends == 1
        assert (
            ResearchAssignment.objects.get(pk=assignment_id)
            .events.filter(kind="trigger_evidence", payload__fire=str(winner))
            .count()
            == 1
        )

        research_triggers.reconcile(experiments=scope)
        assert cold.fires.get().assignment_id is not None
        for _ in range(451):
            active = list(
                trigger.fires.filter(state="admitted")
                .exclude(assignment__state__in=research.TERMINAL)
                .values_list("assignment_id", flat=True)
            )
            assert len(active) <= 1
            for identifier in active:
                finish_source_flow(identifier)
            research_triggers.reconcile(experiments=scope)
            if not trigger.fires.filter(state__in=["pending", "admitted"]).exists():
                break
        assert trigger.fires.filter(state="completed").count() == 450
        assert trigger.fires.values("assignment_id").distinct().count() == 450
        assert set(trigger.fires.values_list("pk", flat=True)) == set(identities)
        trigger.refresh_from_db()
        assert trigger.sends == 450
        assert (
            ResearchAssignment.objects.filter(
                trigger_fires__trigger=trigger,
                experiment_revision__number=experiment.version,
                state="completed",
            ).count()
            == 450
        )


@pytest.mark.covers("work-once")
def test_publication_burst_waits_for_human_answer_and_fences_revoked_creator(fake_llm, tmp_path):
    experiment, user, _ = setup_experiment()
    human = experiment_conversation.send(
        experiment, user, text="Identify the target column for this schema.", request_key="schema"
    )
    lead = human.agents.get(parent__isnull=True)
    lead = research_agent.lease(lead.pk)
    lead.sdk_conversation_id = uuid4()
    lead.execution_epoch = 1
    lead.save(update_fields=["sdk_conversation_id", "execution_epoch"])
    research_runtime.initialize_contract(lead)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {research_runtime.token(lead)}")
    message = human.user_messages.get()
    event = publish(
        client, lead, kind="message", role="user", sender=str(message.pk), text=message.text
    )
    acknowledged = client.post(
        "/api/internal/research/messages/",
        {"message_id": str(message.pk), "event_id": event["id"]},
        format="json",
    )
    assert acknowledged.status_code == 204, acknowledged.data
    assert not research_runtime.pending_messages(lead)
    question, _ = invoke(
        lead,
        "ask_user",
        {
            "questions": [
                {
                    "id": "target",
                    "question": "Which column is the target?",
                    "options": ["outcome", "label"],
                }
            ]
        },
    )
    original = experiment.revisions.get(number=experiment.version).document["nodes"][0]
    dataset = Dataset.objects.get(pk=original["config"]["dataset"])
    settings = settings_for(experiment, kind="dataset", dataset=dataset)
    settings["max_sends"] = None
    healthy = ResearchExperimentTrigger.objects.get(
        pk=research_triggers.create(experiment, user, request_key="publications", **settings)["id"]
    )
    revoked_user = make_user()
    make_member(revoked_user, experiment.project)
    revoked = ResearchExperimentTrigger.objects.get(
        pk=research_triggers.create(
            experiment, revoked_user, request_key="revoked-publications", **settings
        )["id"]
    )
    published = []
    for index in range(12):
        cell = Cell.objects.create(dataset=dataset, position=index + 1)
        path = paths.cell_path(dataset.pk, cell.pk)
        store.write_rows(path, [case(index, answer=f"published-{index}")])
        measure.frame(dataset, cell, path)
        assert cell.state == "ok" and cell.published_at
        published.append(cell)
    matching = Barrier(2)

    def match_both():
        matching.wait(timeout=20)
        return sum(research_triggers.match_source(item.pk) for item in (healthy, revoked))

    with patch("overbae.tasks.research.fire_triggers.delay"):
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(fresh_connection, match_both) for _ in range(2)]
            assert sum(future.result(timeout=30) for future in futures) == 24
        for cell in published[:4]:
            measure.frame(dataset, cell, paths.cell_path(dataset.pk, cell.pk))
        assert research_triggers.match_source(healthy.pk) == 0
        assert research_triggers.match_source(revoked.pk) == 0
        assert (
            ResearchTriggerEvent.objects.filter(
                project=experiment.project, source_kind="dataset"
            ).count()
            == 12
        )
        assert healthy.fires.count() == revoked.fires.count() == 12
        ordered = list(healthy.fires.order_by("received_at", "pk").values_list("pk", flat=True))
        assert research_triggers.admit(ordered[0]).reason_code == "awaiting_answer"
        assert not human.events.filter(kind="question_answered").exists()
        assert research_questions.pending(human).payload["question"] == str(question.pk)

        async def restart(provider_url):
            async with await WorkflowEnvironment.start_local() as env:
                await restart_waiting_question(env, provider_url, tmp_path, human, lead, question)

        with serve(fake_llm.network) as provider_url:
            asyncio.run(restart(provider_url))

        ProjectMembership.objects.filter(project=experiment.project, user=revoked_user).delete()
        revoked_ids = list(revoked.fires.values_list("pk", flat=True))

        def revoke_from_retained_rows():
            return [research_triggers.admit(key).state for key in revoked_ids]

        with ThreadPoolExecutor(max_workers=1) as pool:
            assert (
                pool.submit(fresh_connection, revoke_from_retained_rows).result(timeout=30)
                == ["revoked"] * 12
            )
        assert not revoked.fires.filter(assignment__isnull=False).exists()
        lead.refresh_from_db()
        assert not research_agent.prepare(lead)
        assert not human.events.filter(kind="question_answered").exists()
        for _ in range(2):
            experiment_conversation.send(
                experiment,
                user,
                question=question.pk,
                text="Use outcome",
                request_key="human-schema-answer",
            )
        assert human.events.filter(kind="question_answered").count() == 1
        assert research_questions.pending(human) is None
        assert research_agent.prepare(lead)
        reviewer(fake_llm)
        _, response = invoke(
            lead,
            "finish",
            {
                "delivery": "answer",
                "outcome": "completed",
                "summary": "The selected target column is outcome.",
            },
        )
        human.refresh_from_db()
        assert human.state == "completed", response
        other, _, _ = setup_experiment()
        with pytest.raises(InputValidationError):
            research_triggers.inspect(other, evidence_fire=ordered[0])
        scope = ResearchExperiment.objects.filter(pk=experiment.pk)
        admitted = []
        for expected in ordered:
            research_triggers.reconcile(experiments=scope)
            fire = healthy.fires.get(state="admitted")
            assert fire.pk == expected
            admitted.append(fire.pk)
            binding = fire.evidence["bindings"]["cell"]
            cell = next(item for item in published if str(item.pk) == binding["id"])
            assert binding == {"kind": "cell", "id": str(cell.pk), "fingerprint": cell.fingerprint}
            run = fire.assignment
            assert run.specification["task"]["event_sources"] == [binding]
            assert research_tools.source_cell(run, cell.pk).pk == cell.pk
            assert run.events.filter(kind="trigger_evidence").count() == 1
            assert not run.events.filter(kind="question_answered").exists()
            _, result = invoke(
                run.agents.get(parent__isnull=True),
                "finish",
                {
                    "delivery": "answer",
                    "outcome": "completed",
                    "summary": f"Publication {cell.pk} contains {cell.rows} row.",
                },
            )
            run.refresh_from_db()
            assert run.state == "completed", result
        research_triggers.reconcile(experiments=scope)
        assert admitted == ordered
        assert healthy.fires.filter(state="completed").count() == 12
        assert healthy.fires.values("assignment_id").distinct().count() == 12
        assert revoked.fires.filter(state="revoked").count() == 12
        healthy.refresh_from_db()
        revoked.refresh_from_db()
        assert healthy.sends == 12 and revoked.sends == 0
        assert not ResearchTriggerFire.objects.filter(
            trigger__in=[healthy, revoked], state__in=["pending", "admitted"]
        ).exists()
        assert human.events.filter(kind="question_answered").count() == 1


@pytest.mark.load
@pytest.mark.covers("capacity")
def test_healthy_page_boundaries_do_not_create_another_failure_occurrence():
    experiment, user, _ = setup_experiment()
    trigger, capability = failure_subscription(experiment, user)
    failing_ids = {f"{index:016x}" for index in (1, 402)}
    Span.objects.bulk_create(
        [
            Span(
                span_id=f"{index:016x}",
                trace_id=f"{index:032x}",
                project=experiment.project,
                capability=capability,
                status_code=2 if f"{index:016x}" in failing_ids else 0,
            )
            for index in range(1, 404)
        ]
    )
    first_fire = scan_to_completion(trigger)
    first = trigger.scans.get()
    assert first.total == 403 and first.failing == 2 and first.pages == 3
    assert set(first.chunks.get(ordinal=0).entries) == {f"{1:016x}"}
    assert set(first.chunks.get(ordinal=2).entries) == {f"{402:016x}"}
    Span.objects.filter(project=experiment.project).exclude(pk__in=failing_ids).update(
        received_at=timezone.now() - timedelta(hours=7)
    )
    assert scan_to_completion(trigger).pk == first_fire.pk
    second = trigger.scans.exclude(pk=first.pk).get()
    assert second.total == 2 and second.failing == 2 and second.pages == 1
    assert set(second.chunks.get().entries) == failing_ids
    assert second.fingerprint != first.fingerprint
    assert second.measurement_fingerprint == first.measurement_fingerprint
    assert trigger.fires.count() == 1
    assert research_triggers.admit(first_fire.pk).state == "admitted"
    assert research_triggers.admit(first_fire.pk).assignment_id == trigger.fires.get().assignment_id
    trigger.refresh_from_db()
    assert trigger.sends == 1
    Span.objects.filter(pk=f"{402:016x}").update(eval_attributes={"score": 0.1})
    changed = scan_to_completion(trigger)
    assert changed.pk != first_fire.pk and trigger.fires.count() == 2
    assert changed.evidence["failing"] == 2
    assert trigger.scans.exclude(pk__in=[first.pk, second.pk]).get().measurement_fingerprint != (
        first.measurement_fingerprint
    )


@pytest.mark.covers("capacity")
def test_campaign_reconciliation_reaches_a_cold_project_after_more_than_one_hundred_owners(
    settings, tmp_path, fake_llm, monkeypatch
):
    advanced, decisions = [], []
    monkeypatch.setattr(campaign_tasks.advance, "delay", lambda key: advanced.append(key))
    monkeypatch.setattr(
        campaign_tasks.decide, "apply_async", lambda args, **kwargs: decisions.append(args)
    )
    source, values = campaign_setup(settings, tmp_path)
    hot = [source]
    for index in range(103):
        hot.append(
            training_campaigns.create(
                source.project, user=source.created_by, **{**values, "request_key": f"hot-{index}"}
            )
        )
    project = make_project(member=source.created_by)
    cold_values = {**values, "request_key": "cold"}
    for role in ("train", "development"):
        dataset = Dataset.objects.create(project=project, name=role, intent="train")
        land.land_rows(
            dataset, [decision(f"cold-{role}", index) for index in range(4)], user=source.created_by
        )
        dataset.refresh_from_db()
        cold_values[f"{role}_cell"] = str(dataset.active_cell.pk)
    cold = training_campaigns.create(project, user=source.created_by, **cold_values)
    expected = {str(item.pk) for item in [*hot, cold]}
    advanced.clear()
    campaign_tasks.reconcile()
    assert set(advanced) == expected and len(advanced) == len(expected)
    for key in list(advanced):
        campaign_tasks.advance(key)
    assert {args[0] for args in decisions} == expected
    assert len(decisions) == len(expected)
    assert not fake_llm.requests
    assert not TrainingCampaign.objects.filter(trials__isnull=False).exists()

    advanced.clear()
    campaign_tasks.reconcile()
    for key in list(advanced):
        campaign_tasks.advance(key)
    assert len(decisions) == len(expected)
    fake_llm.on(
        lambda request: request.schema_name == "CampaignDecision",
        json.dumps(
            {
                "action": "inspect",
                "proposal": None,
                "inspection": {"kind": "data", "role": "development", "offset": 0, "limit": 2},
                "rationale": "Inspect the cold project development source",
                "evidence": [f"campaign:{cold.pk}"],
            }
        ),
    )
    identifier, token = next(args for args in decisions if args[0] == str(cold.pk))
    campaign_tasks.decide(identifier, token)
    episode = cold.decisions.get()
    assert episode.state == "completed"
    assert len(episode.result["inspection"]["result"]["rows"]) == 2
    assert len(fake_llm.requests) == 1
    assert not hot[0].decisions.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.load
@pytest.mark.covers("capacity")
def test_sustained_trigger_arrivals_keep_bounded_sweeps_truthful_backlog_and_cold_progress(
    time_machine, fake_llm
):
    time_machine.move_to(timezone.now(), tick=False)
    hot, hot_user, _ = setup_experiment()
    cold, cold_user, _ = setup_experiment()
    with experiment_checkpoints.store() as checkpointer:
        checkpointer.setup()

    def subscribe(experiment, user):
        values = settings_for(experiment, kind="api", target="run", authority="act")
        values["max_sends"] = None
        values["configuration"]["revision"] = experiment.version
        response = research_triggers.create(
            experiment, user, request_key="continual-publications", **values
        )
        return ResearchExperimentTrigger.objects.get(pk=response["id"])

    hot_trigger, cold_trigger = subscribe(hot, hot_user), subscribe(cold, cold_user)
    scope = ResearchExperiment.objects.filter(pk__in=[hot.pk, cold.pk])
    hot_events, cold_events, admitted_hot = set(), set(), []
    previous_age = None

    with patch("overbae.tasks.research.fire_triggers.delay"):
        for wave in range(6):
            if wave:
                time_machine.shift(30)
            for index in range(8):
                receipt = research_triggers.receive(
                    hot, hot_user, payload(f"continual-hot-{wave}-{index}")
                )
                hot_events.add(receipt["event_id"])
            cold_receipt = research_triggers.receive(
                cold, cold_user, payload(f"continual-cold-{wave}")
            )
            cold_events.add(cold_receipt["event_id"])

            # Arrival is eight hot runs per wave, while admission permits one per project.
            # Two bounded matching pages suffice for both sources without an unbounded scan.
            for _ in range(2):
                before = hot_trigger.fires.count() + cold_trigger.fires.count()
                matched = research_triggers.match_events(limit=5, experiments=scope)
                after = hot_trigger.fires.count() + cold_trigger.fires.count()
                assert after - before == matched
                assert 0 <= matched <= 5
            assert hot_trigger.fires.count() == 8 * (wave + 1)
            assert cold_trigger.fires.count() == wave + 1
            next_hot = (
                hot_trigger.fires.filter(state="pending").order_by("received_at", "pk").first()
            )

            assert research_triggers.reconcile(limit=2, experiments=scope) == 2
            hot_active = hot_trigger.fires.get(state="admitted")
            cold_active = cold_trigger.fires.get(state="admitted")
            assert hot_active.pk == next_hot.pk
            assert str(cold_active.event_id) == cold_receipt["event_id"]
            assert hot_active.assignment_id != cold_active.assignment_id
            admitted_hot.append(hot_active.pk)
            hot_trigger.refresh_from_db()
            cold_trigger.refresh_from_db()
            assert hot_trigger.sends == cold_trigger.sends == wave + 1

            metrics = research_triggers.inspect(hot)["metrics"]
            pending = hot_trigger.fires.filter(state="pending")
            oldest = pending.order_by("received_at", "pk").first()
            assert metrics["pending_fires"] == pending.count() == 7 * (wave + 1)
            assert metrics["oldest_pending_fire_seconds"] == pytest.approx(
                (timezone.now() - oldest.received_at).total_seconds()
            )
            if previous_age is not None:
                assert metrics["oldest_pending_fire_seconds"] > previous_age
            previous_age = metrics["oldest_pending_fire_seconds"]
            assert research_triggers.inspect(cold)["metrics"]["pending_fires"] == 0
            assert not fake_llm.requests

            for fire in (hot_active, cold_active):
                completed = finish_source_flow(fire.assignment_id)
                assert completed.project_id == fire.trigger.experiment.project_id
                assert (
                    completed.events.filter(
                        kind="trigger_evidence", payload__fire=str(fire.pk)
                    ).count()
                    == 1
                )
            assert not fake_llm.requests

        assert len(set(admitted_hot)) == 6
        assert hot_trigger.fires.filter(state="pending").count() == 42
        assert previous_age == pytest.approx(150)
        assert {
            str(value) for value in hot_trigger.fires.values_list("event_id", flat=True)
        } == hot_events
        assert {
            str(value) for value in cold_trigger.fires.values_list("event_id", flat=True)
        } == cold_events

        # Stop the producer. The finite admitted backlog must now drain without new identities.
        for _ in range(len(hot_events) + len(cold_events) + 2):
            assert research_triggers.reconcile(limit=2, experiments=scope) <= 2
            for trigger in (hot_trigger, cold_trigger):
                active = list(trigger.fires.filter(state="admitted"))
                assert len(active) <= 1
                for fire in active:
                    finish_source_flow(fire.assignment_id)
            if (
                not hot_trigger.fires.filter(state__in=["pending", "admitted"]).exists()
                and not cold_trigger.fires.filter(state__in=["pending", "admitted"]).exists()
            ):
                break
        assert hot_trigger.fires.filter(state="completed").count() == len(hot_events) == 48
        assert cold_trigger.fires.filter(state="completed").count() == len(cold_events) == 6
        assert hot_trigger.fires.values("assignment_id").distinct().count() == 48
        assert cold_trigger.fires.values("assignment_id").distinct().count() == 6
        hot_trigger.refresh_from_db()
        cold_trigger.refresh_from_db()
        assert hot_trigger.sends == 48 and cold_trigger.sends == 6
        assert ResearchTriggerEvent.objects.filter(experiment__in=scope).count() == 54
        assert research_triggers.inspect(hot)["metrics"]["pending_fires"] == 0
        assert research_triggers.inspect(hot)["metrics"]["oldest_pending_fire_seconds"] is None
        assert not fake_llm.requests
