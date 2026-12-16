from datetime import timedelta

import pytest
from django.utils import timezone
from test_research_team import assignment

from overbae.models import Dataset, ResearchAssignment
from overbae.services import research_memory
from overbae.services.datasets import land

pytestmark = [pytest.mark.django_db, pytest.mark.covers("privacy")]


@pytest.mark.parametrize("infrastructure_failure", [False, True])
def test_recall_retains_failed_attempts_without_crossing_projects(infrastructure_failure):
    source_owner, _ = assignment()
    dataset = Dataset.objects.create(project=source_owner.project, name="Shared source")
    land.land_rows(dataset, [{"input": "retained evidence"}])
    dataset.refresh_from_db()
    work, _ = assignment(
        project=source_owner.project,
        user=source_owner.created_by,
        request_key="current",
        context_roots=[f"cell:{dataset.active_cell.pk}"],
    )
    user = work.created_by
    other, _ = assignment()
    # A matching resource string cannot grant access to another project's history.
    other.context.roots = work.context.roots
    other.context.save(update_fields=["roots"])
    other.state = "completed"
    other.completed_at = timezone.now()
    other.result = {"summary": "Private other-project result"}
    other.save(update_fields=["state", "completed_at", "result"])
    previous = ResearchAssignment.objects.create(
        project=work.project,
        created_by=user,
        context=work.context,
        experiment_revision=work.experiment_revision,
        request_key="prior-failure",
        fingerprint="prior",
        specification={"objective": "Earlier objective"},
        state="blocked",
        deadline=work.deadline,
        completed_at=None if infrastructure_failure else timezone.now() - timedelta(minutes=5),
        result={
            "reason": "orchestration_failed",
            "error": "The run stopped after repeated internal errors.",
        }
        if infrastructure_failure
        else {"summary": "The selected runtime was unavailable", "limitations": ["x" * 5000]},
    )
    memory = research_memory.recall(work.agents.get(parent__isnull=True))
    assert [item["assignment"] for item in memory["attempts"]] == [str(previous.pk)]
    assert memory["attempts"][0]["state"] == "blocked"
    assert memory["attempts"][0]["report"]
    assert len(str(memory)) < 8000
    if infrastructure_failure:
        assert memory["attempts"][0]["completed_at"] is None
        assert memory["attempts"][0]["reason"] == "orchestration_failed"
    assert memory["attempts"][0]["revision"] is None
    assert memory["authority"] == "historical_reports"
