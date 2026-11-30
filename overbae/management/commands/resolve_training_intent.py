import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from overbae.core.errors import InputValidationError
from overbae.models import TrainingCampaignDecision, TrainingExecution, TrainingPreparation
from overbae.services import training_diagnostics, training_preparation, training_provider


class Command(BaseCommand):
    help = "Attach an audited provider creation receipt to an unresolved training intent"

    def add_arguments(self, parser):
        parser.add_argument("identifier")
        parser.add_argument(
            "--kind", choices=["diagnostic", "preparation", "publication"], default="diagnostic"
        )
        parser.add_argument("--provider-id", required=True)
        parser.add_argument("--receipt", required=True)
        parser.add_argument("--operator", required=True)

    def handle(self, *args, **options):
        try:
            model, service, label = {
                "preparation": (TrainingPreparation, training_preparation, "preparation"),
                "publication": (TrainingExecution, training_provider, "execution"),
                "diagnostic": (TrainingCampaignDecision, training_diagnostics, "episode"),
            }[options["kind"]]
            target = model.objects.get(pk=options["identifier"])
            operator = get_user_model().objects.get(pk=options["operator"])
            receipt = json.loads(Path(options["receipt"]).read_text())
            result = service.resolve_intent(
                target, provider_id=options["provider_id"], receipt=receipt, operator=operator
            )
        except (InputValidationError, ValueError, OSError) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(
            json.dumps(
                {
                    label: str(result.pk),
                    "state": result.state,
                    "recovery": "identity_attached_pending_provider_confirmation"
                    if options["kind"] in {"preparation", "publication"}
                    else result.result["diagnostic"]["recovery"]["state"],
                }
            )
        )
