import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from overbae.models.slack import SlackConnection
from overbae.tasks.slack import deliver_notifications


class Command(BaseCommand):
    help = "Dispatch only Slack notifications where the local stack deliberately has no beat."

    def handle(self, *args, **options):
        pending = None
        while True:
            close_old_connections()
            if (pending is None or pending.ready()) and SlackConnection.objects.filter(
                enabled=True
            ).exists():
                pending = deliver_notifications.delay()
            time.sleep(30)
