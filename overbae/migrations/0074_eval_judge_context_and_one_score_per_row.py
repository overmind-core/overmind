from django.db import migrations, models
from django.db.models import F, OuterRef, Subquery

# The registry's values when runs began pinning them; existing runs scored with these.
DECISION_MODEL = "typesafe/jev-1.13"
EXPLANATION_MODELS = ["gpt-5-mini", "claude-haiku-4-5", "gemini-3.8-flash"]
SCORING_FAILED = "scoring failed: "


def pin_and_split(apps, schema_editor):
    """Pins each run's judges, moves scoring failures off the generation error, and keeps
    the newest score of a row scored more than once."""
    EvalRun = apps.get_model("overbae", "EvalRun")
    EvalRunRow = apps.get_model("overbae", "EvalRunRow")
    EvalScore = apps.get_model("overbae", "EvalScore")
    for run in EvalRun.objects.select_related("dataset__capability").iterator():
        capability = run.dataset.capability if run.dataset_id else None
        chain = [run.judge_model, *EXPLANATION_MODELS] if run.judge_model else EXPLANATION_MODELS
        run.judge_context = {
            "decision_model": DECISION_MODEL,
            "explanation_models": list(dict.fromkeys(chain)),
            "intent": capability.description if capability else "",
        }
        run.save(update_fields=["judge_context"])
    EvalRunRow.objects.filter(error__startswith=SCORING_FAILED).update(
        score_error=F("error"), error=""
    )
    newest = EvalScore.objects.filter(
        run_id=OuterRef("run_id"), source_id=OuterRef("source_id")
    ).order_by("-created_at", "-pk")
    EvalScore.objects.filter(run__isnull=False).exclude(
        pk=Subquery(newest.values("pk")[:1])
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0073_one_agent"),
    ]

    operations = [
        migrations.RemoveIndex(
            model_name="evalscore",
            name="eval_score_run_id_5cea0d_idx",
        ),
        migrations.AddField(
            model_name="evalrun",
            name="judge_context",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="evalrunrow",
            name="score_error",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.RunPython(pin_and_split, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="evalscore",
            constraint=models.UniqueConstraint(
                condition=models.Q(("run__isnull", False)),
                fields=("run", "source_id"),
                name="uniq_eval_score_run_row",
            ),
        ),
    ]
