from django.db import migrations
from django.utils import timezone


def retire_prelaunch(apps, schema_editor):
    experiments = apps.get_model("overbae", "TrainingExperiment")
    experiments.objects.using(schema_editor.connection.alias).filter(
        state__in=("draft", "preparing", "prepared", "preparation_failed")
    ).update(state="retired", attempt=None, lease_until=None, updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("overbae", "0114_remove_dataset_intent")]
    operations = [migrations.RunPython(retire_prelaunch, migrations.RunPython.noop)]
