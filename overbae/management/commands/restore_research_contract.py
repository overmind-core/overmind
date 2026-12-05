import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from overbae.core.errors import InputValidationError
from overbae.services.research_runtime import restore_contract


class Command(BaseCommand):
    help = "Restore an idle conversation's contract from its retained SDK runtime manifest"

    def add_arguments(self, parser):
        parser.add_argument("--agent", required=True)
        parser.add_argument("--conversation", required=True)
        parser.add_argument("--release", required=True)
        parser.add_argument("--epoch", required=True, type=int)
        parser.add_argument("--manifest", required=True)

    def handle(self, *args, **options):
        try:
            restore_contract(
                options["agent"],
                conversation=options["conversation"],
                release=options["release"],
                epoch=options["epoch"],
                manifest=json.loads(Path(options["manifest"]).read_text()),
            )
        except (InputValidationError, ValueError, OSError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write("Conversation contract retained")
