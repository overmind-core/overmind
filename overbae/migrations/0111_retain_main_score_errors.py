from importlib import import_module

from django.db import migrations, models

from overbae.migration_operations import RetainField

original = import_module("overbae.migrations.0074_eval_judge_context_and_one_score_per_row")


def pin_without_deleting_scores(apps, schema_editor):
    alias = schema_editor.connection.alias
    Run = apps.get_model("overbae", "EvalRun")
    Row = apps.get_model("overbae", "EvalRunRow")
    for run in Run.objects.using(alias).select_related("dataset__capability").iterator():
        capability = run.dataset.capability if run.dataset_id else None
        chain = (
            [run.judge_model, *original.EXPLANATION_MODELS]
            if run.judge_model
            else original.EXPLANATION_MODELS
        )
        run.judge_context = {
            "decision_model": original.DECISION_MODEL,
            "explanation_models": list(dict.fromkeys(chain)),
            "intent": capability.description if capability else "",
        }
        run.save(using=alias, update_fields=["judge_context"])
    Row.objects.using(alias).filter(error__startswith=original.SCORING_FAILED, score_error="").update(
        score_error=models.F("error"), error=""
    )


class Migration(migrations.Migration):
    replaces = [("overbae", "0074_eval_judge_context_and_one_score_per_row")]
    dependencies = original.Migration.dependencies
    operations = [
        RetainField(op.model_name, op.name, op.field, preserve_default=op.preserve_default)
        if isinstance(op, migrations.AddField) and op.name == "score_error"
        else migrations.RunPython(pin_without_deleting_scores, migrations.RunPython.noop)
        if isinstance(op, migrations.RunPython)
        else migrations.SeparateDatabaseAndState(state_operations=[op])
        if isinstance(op, migrations.AddConstraint)
        else op
        for op in original.Migration.operations
    ]
