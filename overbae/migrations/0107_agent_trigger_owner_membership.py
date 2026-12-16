from django.db import migrations, models
from django.db.models import OuterRef, Subquery


def backfill_owners(apps, schema_editor):
    membership = apps.get_model("overbae", "ProjectMembership")
    subscription = apps.get_model("overbae", "AgentSubscription")
    owners = membership.objects.filter(
        project_id=OuterRef("project_id"), user_id=OuterRef("created_by_id")
    )
    subscription.objects.update(owner_membership_id=Subquery(owners.values("pk")[:1]))


class Migration(migrations.Migration):
    dependencies = [("overbae", "0106_agent_trigger_subscriptions")]
    operations = [
        migrations.AddField(
            model_name="agentsubscription",
            name="owner_membership",
            field=models.ForeignKey(
                null=True, on_delete=models.SET_NULL, to="overbae.projectmembership"
            ),
        ),
        migrations.AddField(
            model_name="agenttask", name="predecessors",
            field=models.ManyToManyField(related_name="successors", symmetrical=False, to="overbae.agenttask"),
        ),
        migrations.RunPython(backfill_owners, migrations.RunPython.noop),
    ]
