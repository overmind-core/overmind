from django.core.management.base import BaseCommand, CommandError

from overbae.core.errors import InputValidationError
from overbae.services.research_sdk import upgrade_runtime


class Command(BaseCommand):
    help = "Upgrade a blocked conversation to a compatible executor without changing its journal"

    def add_arguments(self, parser):
        for name in ("agent", "conversation", "release", "replacement", "reason"):
            parser.add_argument(f"--{name}", required=True)
        parser.add_argument("--epoch", required=True, type=int)

    def handle(self, *args, **options):
        try:
            upgrade_runtime(
                options["agent"],
                **{
                    key: options[key]
                    for key in ("conversation", "release", "replacement", "epoch", "reason")
                },
            )
        except InputValidationError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write("Executor upgraded; resume the experiment through its normal control")
