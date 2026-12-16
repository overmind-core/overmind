from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("overbae", "0115_retire_prelaunch_training_experiments")]
    operations = [
        AddIndexConcurrently(
            model_name="researchaction",
            index=models.Index(
                models.F("agent"),
                models.F("arguments__request__tools_fingerprint"),
                condition=models.Q(arguments__request__has_key="tool_definitions"),
                name="research_request_schema_idx",
            ),
        )
    ]
