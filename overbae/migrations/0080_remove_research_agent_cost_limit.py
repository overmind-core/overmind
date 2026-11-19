from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("overbae", "0079_component_execution")]

    operations = [migrations.RemoveField(model_name="researchagent", name="max_cost_usd")]
