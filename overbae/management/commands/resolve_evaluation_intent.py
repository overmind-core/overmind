import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from overbae.core.errors import InputValidationError
from overbae.models import NativeEvaluationPlan
from overbae.services import native_evaluation


class Command(BaseCommand):
    help = "Attach an audited provider receipt to an unresolved native evaluation intent"

    def add_arguments(self, parser):
        parser.add_argument("evaluation")
        parser.add_argument("--stage", required=True)
        parser.add_argument("--provider-id", required=True)
        parser.add_argument("--receipt", required=True)
        parser.add_argument("--operator", required=True)

    def handle(self, *args, **options):
        try:
            plan = NativeEvaluationPlan.objects.get(pk=options["evaluation"])
            operator = get_user_model().objects.get(pk=options["operator"])
            receipt = json.loads(Path(options["receipt"]).read_text())
            result = native_evaluation.resolve_intent(
                plan,
                stage=options["stage"],
                provider_id=options["provider_id"],
                receipt=receipt,
                operator=operator,
            )
        except (InputValidationError, ValueError, OSError) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(
            json.dumps(
                {
                    "evaluation": str(result.pk),
                    "state": result.state,
                    "recovery": "identity_attached_pending_provider_confirmation",
                }
            )
        )
