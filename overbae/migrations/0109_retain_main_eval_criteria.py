from importlib import import_module

from django.db import migrations

from overbae.migration_operations import RetainField

original = import_module("overbae.migrations.0070_eval_set_criteria")


class Migration(migrations.Migration):
    replaces = [("overbae", "0070_eval_set_criteria")]
    dependencies = original.Migration.dependencies
    operations = [
        RetainField(op.model_name, op.name, op.field, preserve_default=op.preserve_default)
        if isinstance(op, migrations.AddField) and op.name == "criteria"
        else op
        for op in original.Migration.operations
    ]
