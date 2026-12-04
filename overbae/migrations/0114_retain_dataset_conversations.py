from importlib import import_module

from django.db import migrations

original = import_module("overbae.migrations.0073_one_agent").Migration


class Migration(migrations.Migration):
    replaces = [("overbae", "0073_one_agent")]
    dependencies = original.dependencies
    operations = [op for op in original.operations if not isinstance(op, migrations.RunPython)]
