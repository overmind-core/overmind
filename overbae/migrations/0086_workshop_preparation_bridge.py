from importlib import import_module

from django.db import migrations


class RetainModel(migrations.CreateModel):
    """Restore a model removed by the other branch without replacing existing rows."""

    def state_forwards(self, app_label, state):
        if (app_label, self.name_lower) not in state.models:
            super().state_forwards(app_label, state)

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.name)
        if model._meta.db_table not in schema_editor.connection.introspection.table_names():
            super().database_forwards(app_label, schema_editor, from_state, to_state)


preparation = next(
    operation
    for operation in import_module(
        "overbae.migrations.0053_dataset_preparation_workflow"
    ).Migration.operations
    if isinstance(operation, migrations.CreateModel)
)
workshop = import_module("overbae.migrations.0057_workshop_agent").Migration


class Migration(migrations.Migration):
    replaces = [("overbae", "0057_workshop_agent")]
    dependencies = workshop.dependencies
    operations = [
        RetainModel(
            name=preparation.name,
            fields=preparation.fields,
            options=preparation.options,
            bases=preparation.bases,
            managers=preparation.managers,
        ),
        *workshop.operations,
    ]
