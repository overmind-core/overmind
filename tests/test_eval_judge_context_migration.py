from datetime import timedelta

import pytest
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


def test_runs_pin_their_judges_and_keep_one_score_per_row(django_db_blocker):
    before = [("overbae", "0073_one_agent")]
    after = [("overbae", "0074_eval_judge_context_and_one_score_per_row")]
    with scratch_database(django_db_blocker, before) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        project = apps.get_model("overbae", "Project").objects.create(name="P", slug="p")
        capability = apps.get_model("overbae", "Capability").objects.create(
            project=project, name="Support", description="Answer billing questions."
        )
        dataset = apps.get_model("overbae", "Dataset").objects.create(
            project=project, name="Tickets", capability=capability
        )
        runs = apps.get_model("overbae", "EvalRun").objects
        judged = runs.create(project=project, name="judged", dataset=dataset, judge_model="m-1")
        plain = runs.create(project=project, name="plain")
        rows = apps.get_model("overbae", "EvalRunRow").objects
        failed = rows.create(run=judged, row_index=0, error="scoring failed: Jev provider_timeout")
        lost = rows.create(run=judged, row_index=1, error="generation failed: timeout")
        scores = apps.get_model("overbae", "EvalScore").objects
        older = scores.create(project=project, run=judged, source_id="c:1", score=0.1)
        newer = scores.create(project=project, run=judged, source_id="c:1", score=0.9)
        scores.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(hours=1))
        live = [scores.create(project=project, source_id="span", score=s) for s in (0.2, 0.3)]

        executor = MigrationExecutor(database)
        executor.migrate(after)
        apps = executor.loader.project_state(after).apps
        runs = apps.get_model("overbae", "EvalRun").objects
        rows = apps.get_model("overbae", "EvalRunRow").objects
        scores = apps.get_model("overbae", "EvalScore").objects

        assert runs.get(pk=judged.pk).judge_context == {
            "decision_model": "typesafe/jev-1.13",
            "explanation_models": ["m-1", "gpt-5-mini", "claude-haiku-4-5", "gemini-3.8-flash"],
            "intent": "Answer billing questions.",
        }
        assert runs.get(pk=plain.pk).judge_context["intent"] == ""
        assert rows.filter(pk=failed.pk).values_list("error", "score_error").get() == (
            "",
            "scoring failed: Jev provider_timeout",
        )
        assert rows.get(pk=lost.pk).error == "generation failed: timeout"
        assert list(scores.filter(run_id=judged.pk).values_list("pk", flat=True)) == [newer.pk]
        assert scores.filter(pk__in=[score.pk for score in live]).count() == 2
