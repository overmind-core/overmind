import django.db.models.deletion
from django.db import migrations, models

DETACH = """
-- A row whose foreign key waits for the commit to be checked stops the CREATE INDEX after it.
SET CONSTRAINTS ALL IMMEDIATE;

DO $$
DECLARE held record;
BEGIN
    -- A project or dataset can be deleted while its old rows are still here.
    FOR held IN SELECT conname FROM pg_constraint
        WHERE contype = 'f' AND conrelid = 'overbae_datasetlandingwork'::regclass
    LOOP
        EXECUTE format('ALTER TABLE overbae_datasetlandingwork DROP CONSTRAINT %I', held.conname);
    END LOOP;
END $$;
"""

# The release before this one runs until its workers and API are replaced. It inserts imports
# without a project, and writes admission, and every attachment, only to the old table.
MIRROR = """
CREATE FUNCTION dataset_import_project() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    SELECT project_id INTO NEW.project_id FROM overbae_dataset WHERE id = NEW.dataset_id;
    RETURN NEW;
END $$;

CREATE TRIGGER dataset_import_project BEFORE INSERT ON overbae_datasetimport
    FOR EACH ROW WHEN (NEW.project_id IS NULL) EXECUTE FUNCTION dataset_import_project();

CREATE FUNCTION mirror_landing_work() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- A first import has its own row, whose state the old release writes itself. A heartbeat
    -- must not wait for that row: the old release holds it while it publishes.
    IF EXISTS (SELECT 1 FROM overbae_datasetimport WHERE id = NEW.id AND NOT attachment) THEN
        UPDATE overbae_datasetimport AS import SET
            admitted_at = NEW.admitted_at,
            finished_at = COALESCE(
                import.finished_at,
                CASE WHEN import.state IN ('complete', 'blocked', 'cancelled')
                    THEN NEW.finished_at END
            )
        WHERE import.id = NEW.id AND (
            import.admitted_at IS DISTINCT FROM NEW.admitted_at
            OR (import.finished_at IS NULL AND NEW.finished_at IS NOT NULL)
        );
        RETURN NULL;
    END IF;
    INSERT INTO overbae_datasetimport (
        id, project_id, dataset_id, evaluation_id, attachment, state, inputs, source_manifest,
        queued_at, admitted_at, started_at, finished_at, lease_until, owner, attempts,
        failure_code, error, result, created_at, updated_at
    )
    SELECT
        NEW.id, dataset.project_id, dataset.id,
        (SELECT id FROM overbae_dataset
            WHERE id::text = NEW.inputs -> 'split' ->> 'eval_dataset_id'),
        -- The first source of a draft that failed before imports had rows can still be resumed.
        NOT (
            NEW.state = 'failed'
            AND dataset.operation ->> 'task_id' = NEW.id::text
            AND NOT EXISTS (SELECT 1 FROM overbae_cell WHERE dataset_id = dataset.id)
            AND NOT EXISTS (
                SELECT 1 FROM overbae_datasetimport
                WHERE dataset_id = dataset.id AND NOT attachment
            )
        ),
        CASE NEW.state WHEN 'waiting' THEN 'queued' WHEN 'finished' THEN 'complete'
            WHEN 'failed' THEN 'blocked' ELSE NEW.state END,
        NEW.inputs, '[]', NEW.queued_at, NEW.admitted_at, NEW.started_at, NEW.finished_at,
        NEW.lease_until, NEW.owner, 0, NEW.failure_code, NEW.error, '{}',
        NEW.created_at, NEW.updated_at
    FROM overbae_dataset AS dataset WHERE dataset.id = NEW.dataset_id
    ON CONFLICT (id) DO UPDATE SET
        state = EXCLUDED.state, queued_at = EXCLUDED.queued_at,
        admitted_at = EXCLUDED.admitted_at, started_at = EXCLUDED.started_at,
        finished_at = EXCLUDED.finished_at, lease_until = EXCLUDED.lease_until,
        owner = EXCLUDED.owner, failure_code = EXCLUDED.failure_code, error = EXCLUDED.error,
        updated_at = EXCLUDED.updated_at
    -- An import that this release has taken over has another owner.
    WHERE overbae_datasetimport.owner IS NOT DISTINCT FROM OLD.owner
        AND overbae_datasetimport.state IN ('queued', 'admitted', 'running');
    RETURN NULL;
END $$;

CREATE TRIGGER mirror_landing_work AFTER INSERT OR UPDATE ON overbae_datasetlandingwork
    FOR EACH ROW EXECUTE FUNCTION mirror_landing_work();

-- The rows there already go through the same trigger.
UPDATE overbae_datasetlandingwork SET id = id;
"""


class Migration(migrations.Migration):
    """One row holds an import from its request to its rows.

    ``overbae_datasetlandingwork`` stays for one release, with no model. The next release drops
    it, both triggers and their functions.
    """

    dependencies = [("overbae", "0102_archived_models")]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunSQL(DETACH, migrations.RunSQL.noop)],
            state_operations=[migrations.DeleteModel(name="DatasetLandingWork")],
        ),
        migrations.AddField(
            model_name="datasetimport",
            name="project",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="imports",
                to="overbae.project",
            ),
        ),
        migrations.RunSQL(
            "UPDATE overbae_datasetimport AS import SET project_id = dataset.project_id "
            "FROM overbae_dataset AS dataset WHERE dataset.id = import.dataset_id",
            migrations.RunSQL.noop,
        ),
        migrations.AlterField(
            model_name="datasetimport",
            name="project",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="imports",
                to="overbae.project",
            ),
        ),
        migrations.AlterField(
            model_name="datasetimport",
            name="dataset",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="imports",
                to="overbae.dataset",
            ),
        ),
        migrations.AddField(
            model_name="datasetimport",
            name="attachment",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddField(
            model_name="datasetimport",
            name="admitted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="datasetimport",
            name="finished_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="datasetimport",
            name="state",
            field=models.CharField(
                choices=[
                    ("queued", "Queued"),
                    ("admitted", "Admitted"),
                    ("running", "Running"),
                    ("blocked", "Blocked"),
                    ("complete", "Complete"),
                    ("cancelled", "Cancelled"),
                ],
                default="queued",
                max_length=16,
            ),
        ),
        migrations.AddConstraint(
            model_name="datasetimport",
            constraint=models.UniqueConstraint(
                condition=models.Q(("attachment", False)),
                fields=("dataset",),
                name="dataset_import_first",
            ),
        ),
        migrations.AddIndex(
            model_name="datasetimport",
            index=models.Index(fields=["state", "finished_at"], name="dataset_import_finished"),
        ),
        migrations.AddIndex(
            model_name="datasetimport",
            index=models.Index(
                fields=["project", "state", "queued_at"], name="dataset_import_project"
            ),
        ),
        migrations.AddIndex(
            model_name="datasetimport",
            index=models.Index(fields=["project", "-admitted_at"], name="dataset_import_fairness"),
        ),
        migrations.RunSQL(MIRROR, migrations.RunSQL.noop),
    ]
