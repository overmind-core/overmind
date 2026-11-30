import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def own_by_first_member(apps, schema_editor):
    Project = apps.get_model("overbae", "Project")
    ProjectMembership = apps.get_model("overbae", "ProjectMembership")
    alias = schema_editor.connection.alias
    first = {}
    for project_id, user_id in (
        ProjectMembership.objects.using(alias)
        .order_by("project_id", "created_at")
        .values_list("project_id", "user_id")
    ):
        first.setdefault(project_id, user_id)
    for project_id, user_id in first.items():
        Project.objects.using(alias).filter(pk=project_id).update(owner_id=user_id)


class Migration(migrations.Migration):
    dependencies = [
        ("overbae", "0068_credits_only"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="owner",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="owned_projects",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(own_by_first_member, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="billingtelemetry",
            name="service",
            field=models.CharField(
                choices=[
                    ("grant", "Grant"),
                    ("purchase", "Purchase"),
                    ("finetuning-job", "Finetuning job"),
                    ("inference", "Inference"),
                    ("inference-ft-model", "Fine-tuned inference"),
                    ("dedicated-inference", "Dedicated inference"),
                    ("data-workshop", "Data workshop"),
                    ("evaluation", "Evaluation"),
                    ("assistant", "Assistant"),
                    ("workspace", "Assistant workspace"),
                ],
                max_length=32,
            ),
        ),
        migrations.CreateModel(
            name="WorkspaceSandbox",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("sandbox_id", models.CharField(max_length=64, unique=True)),
                ("started_at", models.DateTimeField(auto_now_add=True)),
                ("billed_until", models.DateTimeField()),
                ("finished", models.BooleanField(db_index=True, default=False)),
                (
                    "project",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="workspace_sandboxes",
                        to="overbae.project",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="workspace_sandboxes",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
    ]
