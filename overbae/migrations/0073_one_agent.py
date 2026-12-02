from django.db import migrations, models


def dataset_threads_to_experiments(apps, schema_editor):
    """Each dataset's conversation becomes an experiment that reads the dataset."""
    Thread = apps.get_model("overbae", "AssistantThread")
    Experiment = apps.get_model("overbae", "Experiment")
    Revision = apps.get_model("overbae", "ExperimentRevision")
    Cell = apps.get_model("overbae", "Cell")
    for thread in Thread.objects.filter(dataset__isnull=False).select_related("dataset"):
        dataset = thread.dataset
        first = thread.inputs.order_by("position").values_list("created_by_id", flat=True).first()
        author = first or dataset.created_by_id
        ready = Cell.objects.filter(dataset=dataset, state="ok").exclude(fingerprint="")
        cell = ready.filter(pk=dataset.active_id).first() or ready.order_by("-position").first()
        experiment = Experiment.objects.create(
            project_id=dataset.project_id,
            name=f"Prepare {dataset.name}"[:255],
            created_by_id=author,
            version=1 if cell else 0,
        )
        if cell is not None:
            Revision.objects.create(
                experiment=experiment,
                number=1,
                created_by_id=author,
                document={
                    "parameters": [],
                    "outputs": [],
                    "nodes": [
                        {
                            "id": "data_1",
                            "kind": "data",
                            "title": dataset.name[:120],
                            "settings": {"cell": str(cell.pk)},
                            "inputs": {},
                            "notes": "",
                        }
                    ],
                },
            )
        Experiment.objects.filter(pk=experiment.pk).update(
            created_at=thread.created_at, updated_at=thread.updated_at
        )
        Thread.objects.filter(pk=thread.pk).update(dataset=None, experiment=experiment)
        # A first pass that waited for its source would run unasked in the experiment.
        thread.inputs.filter(state="queued", request_key__startswith="first-pass:").update(
            state="removed"
        )


class Migration(migrations.Migration):
    dependencies = [("overbae", "0072_experiment_request_fingerprint")]

    operations = [
        migrations.AddField(
            model_name="experiment",
            name="notes",
            field=models.TextField(blank=True, db_default="", default=""),
        ),
        migrations.AddField(
            model_name="experimenttrigger",
            name="max_spend_usd",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True),
        ),
        migrations.AlterField(
            model_name="assistantinput",
            name="origin",
            field=models.CharField(
                choices=[
                    ("user", "User"),
                    ("run", "Run"),
                    ("trigger", "Trigger"),
                    ("continue", "Continue"),
                ],
                default="user",
                max_length=16,
            ),
        ),
        migrations.RunPython(dataset_threads_to_experiments, migrations.RunPython.noop),
    ]
