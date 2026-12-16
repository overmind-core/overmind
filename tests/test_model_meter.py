import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from django.db import connection, transaction
from factories import make_member, make_project, make_user
from job_queue import queued

from overbae.core.llms import IncompleteCompletionError, call_llm, stream_llm_tools
from overbae.innermind.evals import throttled
from overbae.models import BillingService, BillingTelemetry
from overbae.services import billing_ledger, model_meter
from overbae.tasks.billing import price_generation

pytestmark = [pytest.mark.django_db, pytest.mark.covers("ledger")]


@pytest.fixture
def owner():
    return make_user()


@pytest.fixture
def project(owner):
    return make_project(member=owner)


def usage_rows():
    return list(BillingTelemetry.objects.filter(amount__lt=0).order_by("timestamp"))


def test_an_answered_call_is_charged_to_the_owner_at_the_provider_cost(fake_llm, owner, project):
    member = make_user()
    make_member(member, project)
    fake_llm.on(lambda r: True, {"content": "ok", "usage": {"cost": 0.002}})
    found = billing_ledger.cause(project.pk, BillingService.SCORING, "span", "s-1", actor=member)
    with model_meter.billed(found):
        call_llm("hi")

    (row,) = usage_rows()
    assert (row.user_id, row.actor_id, row.project_id) == (owner.pk, member.pk, project.pk)
    assert (row.cause_kind, row.cause_id, row.service) == ("span", "s-1", "scoring")
    assert (row.quantity, row.unit, row.unit_usd, row.amount) == (
        Decimal(1),
        "generation",
        Decimal("0.002"),
        Decimal("-0.002"),
    )
    assert row.idempotency_key == f"openrouter:{row.provider_ref}"


def test_an_answer_cut_at_its_token_limit_is_still_charged(fake_llm, project):
    fake_llm.on(
        lambda r: True, {"content": "par", "finish_reason": "length", "usage": {"cost": 0.01}}
    )
    with (
        model_meter.billed(billing_ledger.cause(project.pk, "evaluation", "eval_run", "r")),
        pytest.raises(IncompleteCompletionError),
    ):
        call_llm("hi")
    assert [row.amount for row in usage_rows()] == [Decimal("-0.01")]


def test_an_unpriced_stream_is_charged_once_the_provider_prices_it(fake_llm, owner, project):
    fake_llm.stream_rounds([([], "Hello.")], cost=None)
    found = billing_ledger.cause(project.pk, "assistant", "assistant_thread", str(uuid.uuid4()))
    with model_meter.billed(found):
        stream_llm_tools([{"role": "user", "content": "hi"}], [])
    assert usage_rows() == []
    (later,) = queued(price_generation)
    assert later["cost"] is None

    fake_llm.generations[later["generation"]] = 0.02
    for _ in range(2):
        price_generation(**later)
    (row,) = usage_rows()
    assert (row.amount, row.user_id, row.cause_kind) == (
        Decimal("-0.02"),
        owner.pk,
        "assistant_thread",
    )


def test_a_deleted_projects_generation_keeps_its_project_and_owner(fake_llm, owner, project):
    cause = billing_ledger.cause(
        project.pk, "assistant", "assistant_thread", str(uuid.uuid4())
    ).as_dict()
    project_id = project.pk
    project.delete()
    fake_llm.generations["gen-gone"] = 0.03
    price_generation(cause, "gen-gone", "m", None, {})
    (row,) = usage_rows()
    assert (row.amount, row.user_id, row.project_id) == (Decimal("-0.03"), owner.pk, project_id)


def test_a_call_with_no_cause_is_named_and_charged_to_no_one(fake_llm, caplog):
    fake_llm.on(lambda r: True, {"content": "ok", "usage": {"cost": 0.002}})
    call_llm("hi")
    assert usage_rows() == []
    assert "OpenRouter generation without a billing cause" in caplog.text


def drop_connections():
    """What the database proxy does to a connection that was idle for long."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
            " AND backend_type = 'client backend'"
        )


@pytest.mark.django_db(transaction=True)
def test_a_judge_thread_is_charged_after_its_connection_was_dropped(project, caplog):
    cause = billing_ledger.cause(project.pk, "evaluation", "eval_run", "r")
    with ThreadPoolExecutor(1) as judge:
        for generation in ("gen-1", "gen-2"):
            judge.submit(
                throttled, model_meter.settle, generation, 0.01, model="m", found=cause
            ).result()
            drop_connections()
    assert [row.provider_ref for row in usage_rows()] == ["gen-1", "gen-2"]
    assert "failed" not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_a_charge_that_meets_a_dropped_connection_is_made_later(project):
    cause = billing_ledger.cause(project.pk, "evaluation", "eval_run", "r")
    with ThreadPoolExecutor(1) as caller:
        for generation in ("gen-1", "gen-2"):
            caller.submit(model_meter.settle, generation, 0.01, model="m", found=cause).result()
            drop_connections()
        caller.submit(lambda: connection.close()).result()
    (later,) = queued(price_generation)
    assert later["generation"] == "gen-2"
    price_generation(**later)
    assert [row.provider_ref for row in usage_rows()] == ["gen-1", "gen-2"]


@pytest.mark.django_db(transaction=True)
def test_a_failed_charge_keeps_the_callers_transaction(project):
    cause = billing_ledger.cause(project.pk, "evaluation", "eval_run", "r")
    with transaction.atomic():
        written = make_user()
        model_meter.settle("gen-1", 1e30, model="m", found=cause)  # More than the column holds.
    written.refresh_from_db()
    (later,) = queued(price_generation)
    assert later["generation"] == "gen-1"
