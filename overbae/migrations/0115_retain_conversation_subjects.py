from importlib import import_module

from django.db import migrations

original = import_module("overbae.migrations.0075_drop_assistant_thread_dataset").Migration


class Migration(migrations.Migration):
    replaces = [("overbae", "0075_drop_assistant_thread_dataset")]
    dependencies = original.dependencies
    operations = [op for op in original.operations if isinstance(op, migrations.RemoveConstraint)]
