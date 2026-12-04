from django.db import migrations
from django.db.migrations.exceptions import IrreversibleError


class RetainField(migrations.AddField):
    # Independent applied histories introduced the same column. Its values belong
    # to both histories; reversing either side must never remove it.
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        field = model._meta.get_field(self.name)
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                "WHERE attrelid = %s::regclass AND attname = %s AND NOT attisdropped",
                [model._meta.db_table, field.column],
            )
            existing = cursor.fetchone()
        if existing is None:
            super().database_forwards(app_label, schema_editor, from_state, to_state)
        elif existing[0] != field.db_type(schema_editor.connection):
            raise RuntimeError(
                f"Incompatible retained column {model._meta.db_table}.{field.column}"
            )

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        raise IrreversibleError("A column shared by applied histories cannot be removed safely.")


class RemoveRetainedConstraint(migrations.RemoveConstraint):
    # Main installed this index; native history never did. Both retain all scores.
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = from_state.apps.get_model(app_label, self.model_name)
        with schema_editor.connection.cursor() as cursor:
            constraints = schema_editor.connection.introspection.get_constraints(
                cursor, model._meta.db_table
            )
        if self.name in constraints:
            super().database_forwards(app_label, schema_editor, from_state, to_state)
