from importlib import import_module

from django.db import migrations

original = import_module("overbae.migrations.0066_remove_optimizer")


def remove_owned_optimizer_runs(apps, schema_editor):
    alias = schema_editor.connection.alias
    Candidate = apps.get_model("overbae", "OptimizerCandidate")
    Iteration = apps.get_model("overbae", "OptimizerIteration")
    run_ids = {
        *Candidate.objects.using(alias)
        .exclude(eval_run=None)
        .values_list("eval_run_id", flat=True),
        *Iteration.objects.using(alias)
        .exclude(eval_run=None)
        .values_list("eval_run_id", flat=True),
    }
    apps.get_model("overbae", "EvalRun").objects.using(alias).filter(pk__in=run_ids).delete()


class Migration(migrations.Migration):
    replaces = [("overbae", "0066_remove_optimizer")]
    dependencies = original.Migration.dependencies
    operations = [
        migrations.RunPython(remove_owned_optimizer_runs, migrations.RunPython.noop)
        if isinstance(op, migrations.RunPython) and op.code is original.delete_optimizer_eval_runs
        else op
        for op in original.Migration.operations
    ]
