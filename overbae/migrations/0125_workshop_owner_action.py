from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("overbae", "0124_graph_definition_changes")]
    operations = [
        migrations.AddField(
            model_name="workshoptask",
            name="owner_action",
            field=models.OneToOneField(
                null=True,
                on_delete=models.PROTECT,
                related_name="workshop_task",
                to="overbae.agentaction",
            ),
        )
    ]
