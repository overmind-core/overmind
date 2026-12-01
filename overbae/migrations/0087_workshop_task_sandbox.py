from django.db import migrations
from django.utils import timezone

REASON = "The Data Workshop was replaced while this task was open. Send the request again."


def end_open_tasks(apps, schema_editor):
    """A task of the earlier runtime cannot be continued by the one that replaces it: its
    transcript lives in a workspace that no longer exists. Its dataset is freed for the next
    request."""
    task = apps.get_model("overbae", "WorkshopTask")
    preparation = apps.get_model("overbae", "DatasetPreparation")
    activity = apps.get_model("overbae", "Activity")
    still_open = task.objects.exclude(state__in=["completed", "cancelled", "failed"])
    preparations = list(
        preparation.objects.filter(
            pk__in=still_open.values("preparation_id"), state__in=["preparing", "paused"]
        ).values_list("pk", flat=True)
    )
    now = timezone.now()
    preparation.objects.filter(pk__in=preparations).update(state="cancelled", updated_at=now)
    activity.objects.filter(key__in=[f"preparation:{pk}" for pk in preparations]).update(
        status="cancelled", action="Stopped preparation of", updated_at=now
    )
    still_open.update(
        state="cancelled", desired_state="cancelled", result={"reason": REASON}, updated_at=now
    )


def forget_workspaces(apps, schema_editor):
    apps.get_model("overbae", "WorkshopTask").objects.update(workspace={})


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0085_preserve_native_preparation"),
        # main's migrations after 0059 run before the branch's later ones.
        ("overbae", "0069_project_owner_and_assistant_billing"),
    ]
    operations = [
        migrations.RunPython(end_open_tasks, migrations.RunPython.noop),
        migrations.RenameField(
            model_name="workshoptask", old_name="retention", new_name="workspace"
        ),
        migrations.RunPython(forget_workspaces, migrations.RunPython.noop),
        migrations.DeleteModel(name="WorkshopWorkspace"),
    ]
