from django.db import migrations


class Migration(migrations.Migration):
    """Deleted rows of Celery beat's schedule, which left with Celery. Applied databases
    record this name."""

    dependencies = [("overbae", "0066_remove_optimizer")]

    operations = []
