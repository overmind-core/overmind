from django.db import migrations

from overbae.migration_support.research_authority import apply, irreversible


class Migration(migrations.Migration):
    dependencies = [("overbae", "0093_research_execution_authority")]
    operations = [
        migrations.RunPython(apply, irreversible),
    ]
