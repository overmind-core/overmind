import json

from django.core.management.base import BaseCommand

from overbae.modal.lifecycle import LIMIT_GIB
from overbae.services import model_lifecycle


class Command(BaseCommand):
    help = "Show what the daily Modal sweep would archive, remove and stop. --apply runs it."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--limit-gib", type=float, default=LIMIT_GIB)

    def handle(self, *args, **options):
        result = model_lifecycle.sweep(apply=options["apply"], limit_gib=options["limit_gib"])
        self.stdout.write(json.dumps(result, indent=2))
