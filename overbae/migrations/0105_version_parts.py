import time

import django.db.models.deletion
from django.db import OperationalError, migrations, models, transaction
from psycopg.errors import LockNotAvailable

LOCK_SECONDS = 5 * 60
PAUSE_SECONDS = 3

FILE = """
INSERT INTO overbae_cellpart (cell_id, position, path, rows, digest, origin)
SELECT id, 0, 'datasets/' || dataset_id || '/cells/' || id || '.parquet', rows, fingerprint, ''
FROM overbae_cell AS cell WHERE fingerprint <> ''
"""

# The release before this one runs until its workers and API are replaced, and lists no parts.
# The trigger waits for the commit: by then a version of this release has listed its own.
TRIGGER = f"""
CREATE FUNCTION list_cell_file() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    {FILE} AND id = NEW.id
        AND NOT EXISTS (SELECT 1 FROM overbae_cellpart WHERE cell_id = NEW.id);
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER list_cell_file AFTER INSERT OR UPDATE OF fingerprint ON overbae_cell
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.fingerprint <> '')
    EXECUTE FUNCTION list_cell_file();
"""


LOCKS = """
LOCK TABLE overbae_cell IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE overbae_datasetpipeline, overbae_datasetpipelinebinding IN ACCESS EXCLUSIVE MODE;
"""


def lock_tables(apps, schema_editor):
    """Take the locks that the trigger and the changed table need. They wait behind every open
    transaction that wrote a version, such as an import, and each later writer waits behind
    them. So this waits for two seconds, lets the writers pass, and tries again."""
    connection = schema_editor.connection
    last_try = time.monotonic() + LOCK_SECONDS
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '2s'")
        while True:
            try:
                with transaction.atomic(using=connection.alias):
                    cursor.execute(LOCKS)
                break
            except OperationalError as error:
                held = isinstance(error.__cause__, LockNotAvailable)
                if not held or time.monotonic() > last_try:
                    raise
            time.sleep(PAUSE_SECONDS)
        cursor.execute("SET LOCAL lock_timeout TO DEFAULT")


class Migration(migrations.Migration):
    """A version lists the files that hold its rows. One from before has a single part: the
    file it has, where it is. The next release drops the trigger and its function."""

    dependencies = [("overbae", "0104_one_telemetry_store")]

    operations = [
        migrations.CreateModel(
            name="CellPart",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("position", models.PositiveIntegerField()),
                ("path", models.CharField(max_length=255)),
                ("rows", models.PositiveIntegerField()),
                ("bytes", models.PositiveBigIntegerField(null=True)),
                ("digest", models.CharField(max_length=64)),
                ("kinds", models.JSONField(null=True)),
                ("origin", models.CharField(blank=True, default="", max_length=64)),
                (
                    "cell",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="parts",
                        to="overbae.cell",
                    ),
                ),
            ],
            options={
                "ordering": ["position"],
                "indexes": [
                    models.Index(
                        condition=models.Q(("origin", ""), _negated=True),
                        fields=["origin"],
                        name="cell_part_origin",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(fields=("cell", "position"), name="unique_cell_part")
                ],
            },
        ),
        migrations.RunPython(lock_tables, migrations.RunPython.noop),
        migrations.RunSQL(
            TRIGGER, "DROP TRIGGER list_cell_file ON overbae_cell; DROP FUNCTION list_cell_file()"
        ),
        migrations.RunSQL(FILE, migrations.RunSQL.noop),
        # A dataset that takes the new traces of its own selection has a binding without a pipeline.
        migrations.AlterField(
            model_name="datasetpipelinebinding",
            name="pipeline",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.RESTRICT,
                to="overbae.datasetpipeline",
            ),
        ),
        migrations.AddField(
            model_name="datasetpipelinebinding",
            name="taken_until",
            field=models.BigIntegerField(db_default=0, default=0),
        ),
    ]
