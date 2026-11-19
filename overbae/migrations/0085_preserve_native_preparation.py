from django.db import migrations, models


def classify_training(apps, schema_editor):
    Dataset = apps.get_model("overbae", "Dataset")
    Cell = apps.get_model("overbae", "Cell")
    Dataset.objects.filter(intent="ft").update(intent="train")
    Dataset.objects.filter(intent="unstructured").update(intent="eval")
    for dataset in Dataset.objects.filter(intent="train").iterator():
        cell = (
            Cell.objects.filter(pk=dataset.active_id).first()
            if dataset.active_id
            else Cell.objects.filter(dataset=dataset, state="ok").order_by("-position").first()
        )
        train = ((cell.intent_report or {}).get("train") or {}) if cell else {}
        if train.get("ok"):
            dataset.train_format = "decision" if train.get("format") == "decision" else "sft"
            dataset.save(update_fields=["train_format"])


class Migration(migrations.Migration):
    # Native installations have not applied the removal branch. Its replacement
    # keeps their preparation records and evidence; main installations with a
    # partially applied replacement use the original forward restoration instead.
    replaces = [
        ("overbae", "0058_remove_dataset_preparation"),
        ("overbae", "0059_data_plane_rebuild"),
        ("overbae", "0083_merge_20261119_0615"),
        ("overbae", "0084_cell_preparation_plan_cell_quality_report_and_more"),
    ]
    dependencies = [
        ("overbae", "0057_assistant"),
        ("overbae", "0082_research_observation_identity"),
    ]
    operations = [
        migrations.AddField(
            model_name="dataset",
            name="train_format",
            field=models.CharField(
                blank=True, choices=[("sft", "Sft"), ("decision", "Decision")], max_length=8
            ),
        ),
        migrations.AlterField(
            model_name="dataset",
            name="intent",
            field=models.CharField(
                choices=[
                    ("explore", "Explore"),
                    ("train", "Train"),
                    ("eval", "Eval"),
                    ("pending", "Pending"),
                ],
                default="pending",
                max_length=8,
            ),
        ),
        migrations.RunPython(classify_training, migrations.RunPython.noop),
    ]
