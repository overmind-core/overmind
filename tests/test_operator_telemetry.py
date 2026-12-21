"""What the New Relic agent sends for the platform's own requests, tasks and caught failures.

The agent runs in a child process: initializing it instruments every module it imports.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import textwrap

import pytest
from factories import make_project, make_user
from fakes.newrelic import FakeCollector

from overbae.core import telemetry
from overbae.models import Dataset

pytestmark = pytest.mark.covers("operator-telemetry")

AGENT_RUN = textwrap.dedent(
    """
    import logging

    import newrelic.agent

    newrelic.agent.initialize()
    application = newrelic.agent.register_application(timeout=20.0)

    from overbae.core import telemetry

    logger = logging.getLogger("overbae.tasks.finetuning")
    logger.addHandler(telemetry.NewRelicErrors())
    logger.propagate = False

    with newrelic.agent.BackgroundTask(application, name="reap_stuck_runs"), telemetry.scope():
        telemetry.annotate(task="overbae.tasks.datasets.reap_stuck_runs", queue="control")
        logger.error(
            "Dataset landing %s stopped", "ds-1", extra={"project_id": "proj-1", "user_id": 7}
        )

    with newrelic.agent.BackgroundTask(application, name="poll_provider"), telemetry.scope():
        telemetry.annotate(job_id="job-7")
        logger.error("Provider poll failed for job %s", "job-7")
        try:
            raise TimeoutError("provider did not answer")
        except TimeoutError:
            logger.exception("Fine-tuning submission failed for job %s", "job-7")

    from types import SimpleNamespace

    request = SimpleNamespace(
        resolver_match=SimpleNamespace(
            route="api/^projects/(?P<project_id>[^/.]+)/datasets/$",
            kwargs={"project_id": "proj-9"},
        ),
        user=SimpleNamespace(pk=42, is_authenticated=True),
        GET={},
    )

    def view(request):
        # Django runs process_view after resolving the URL, then the view.
        middleware.process_view(request, None, (), {})
        logging.getLogger("overbae.api.datasets").error("Dataset view failed for %s", "x")
        return SimpleNamespace(status_code=500)

    logging.getLogger("overbae.api.datasets").addHandler(telemetry.NewRelicErrors())
    middleware = telemetry.RequestTelemetry(view)
    with newrelic.agent.WebTransaction(application, {"REQUEST_METHOD": "GET", "PATH_INFO": "/"}):
        middleware(request)

    with newrelic.agent.BackgroundTask(application, name="health_check"):
        telemetry.ignore_transaction()

    # A thread of its own: no transaction is open.
    logger.error("Heartbeat of %s stopped", "compute-0")

    newrelic.agent.shutdown_agent(timeout=20.0)
    """
)


@pytest.fixture(scope="module")
def sent(tmp_path_factory):
    collector = FakeCollector(tmp_path_factory.mktemp("newrelic"))
    environment = {
        **os.environ,
        **collector.agent_environment(),
        "OVERMIND_RELEASE": "sha-test123",
        "DJANGO_SETTINGS_MODULE": "tests.settings",
    }
    run = subprocess.run(
        [sys.executable, "-c", AGENT_RUN],
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    collector.close()
    assert run.returncode == 0, run.stderr[-2000:]
    return collector


def _errors(sent, message):
    return [
        custom
        for intrinsics, custom in sent.error_events()
        if intrinsics["error.message"] == message
    ]


def test_an_error_log_carries_the_job_its_release_and_whom_it_affects(sent):
    (custom,) = _errors(sent, "Dataset landing %s stopped")
    assert custom["log_message"] == "Dataset landing ds-1 stopped"
    assert custom["task"] == "overbae.tasks.datasets.reap_stuck_runs"
    assert custom["release"] == "sha-test123"
    # No database is reachable here, so the IDs stand alone.
    assert custom["affected"] == "project unnamed (proj-1), user unnamed (7)"


def test_error_logs_group_by_their_unformatted_message_and_carry_the_filled_one(sent):
    (plain,) = _errors(sent, "Provider poll failed for job %s")
    assert plain["job_id"] == "job-7"
    assert plain["log_message"] == "Provider poll failed for job job-7"
    (with_exception,) = _errors(sent, "provider did not answer")
    assert (
        with_exception["log_message"]
        == "Fine-tuning submission failed for job job-7: provider did not answer"
    )
    assert with_exception["job_id"] == "job-7"


def test_an_error_logged_inside_a_view_names_its_route_and_project(sent):
    (custom,) = _errors(sent, "Dataset view failed for %s")
    assert custom["route"] == "/api/projects/(?P<project_id>[^/.]+)/datasets/"
    assert custom["project_id"] == "proj-9"
    assert custom["release"] == "sha-test123"
    assert custom["affected"] == "project unnamed (proj-9), user unnamed (42)"


def test_the_request_names_its_user_once_the_view_has_run(sent):
    ((_, custom),) = [
        event for event in sent.transaction_events() if event[1].get("project_id") == "proj-9"
    ]
    assert custom["user_id"] == 42
    assert custom["release"] == "sha-test123"
    assert custom["affected"] == "project unnamed (proj-9), user unnamed (42)"


def test_a_failure_outside_any_transaction_still_reaches_new_relic(sent):
    (custom,) = _errors(sent, "Heartbeat of %s stopped")
    assert custom["log_message"] == "Heartbeat of compute-0 stopped"
    assert custom["affected"] == "no project or user"


def test_health_checks_send_no_transaction(sent):
    names = {intrinsics["name"] for intrinsics, _ in sent.transaction_events()}
    assert "OtherTransaction/Function/reap_stuck_runs" in names
    assert not any(name.endswith("health_check") for name in names)


def test_the_project_a_log_call_names_wins_over_the_one_in_its_request():
    record = logging.makeLogRecord({"project_id": "named"})
    with telemetry.scope():
        telemetry.annotate(project_id="from-the-query", route="/x")
        telemetry.LogContext().filter(record)
    assert (record.project_id, record.route) == ("named", "/x")


@pytest.mark.django_db
def test_an_alert_names_the_project_and_the_person():
    owner = make_user(first_name="Ada", last_name="Lovelace")
    other = make_user(first_name="Grace", last_name="Hopper")
    project = make_project("Support Copilot", member=owner)
    dataset = Dataset.objects.create(project=project, name="d")
    owned = f"project Support Copilot ({project.pk}), user Ada Lovelace ({owner.pk})"

    assert telemetry.affected(project.pk, other.pk) == (
        f"project Support Copilot ({project.pk}), user Grace Hopper ({other.pk})"
    )
    assert telemetry.affected(project.pk) == owned
    long = telemetry.affected(project.pk, 123, project_name="\u754c" * 90, user_name="\u754c" * 90)
    assert len(long.encode()) <= 255 and long.endswith("(123)")
    with telemetry.job("land", queue="q", arguments={}, subject=("Dataset.project", dataset.pk)):
        assert telemetry.affected() == owned
    assert telemetry.affected() == "no project or user"
