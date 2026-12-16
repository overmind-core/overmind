from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("overbae", "0113_close_interactive_waits")]
    operations = [migrations.RemoveField(model_name="dataset", name="intent")]
