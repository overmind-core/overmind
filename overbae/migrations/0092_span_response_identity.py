from django.db import migrations


def retain_response_ids(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        after = ""
        while True:
            cursor.execute(
                "SELECT span_id FROM overbae_span WHERE span_id > %s "
                "AND usage IS NOT NULL AND attributes ? 'gen_ai.response.id' "
                "AND NOT usage ? 'gen_ai.response.id' ORDER BY span_id LIMIT 2000",
                [after],
            )
            identifiers = [row[0] for row in cursor.fetchall()]
            if not identifiers:
                return
            cursor.execute(
                "UPDATE overbae_span SET usage = usage || "
                "jsonb_build_object('gen_ai.response.id', attributes -> 'gen_ai.response.id') "
                "WHERE span_id = ANY(%s)",
                [identifiers],
            )
            after = identifiers[-1]


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("overbae", "0091_workshop_dispatch_generation")]
    operations = [migrations.RunPython(retain_response_ids, migrations.RunPython.noop)]
