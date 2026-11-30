import json
from pathlib import Path

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import connections, transaction
from django.db.migrations.executor import MigrationExecutor

from overbae.migration_support.research_authority import canonical, classify, fingerprint
from overbae.services import preparation_intent_recovery
from overbae.services.execution_mandates import normalize


class Command(BaseCommand):
    help = "Inspect retained Research authority and validate immutable operator mappings"

    def add_arguments(self, parser):
        parser.add_argument("--database", default="default")
        parser.add_argument("--mapping")
        parser.add_argument("--apply-mapping", action="store_true")
        parser.add_argument("--operator")
        parser.add_argument("--reconcile-preparation")
        parser.add_argument("--receipt")

    def handle(self, *args, **options):
        alias = options["database"]
        executor = MigrationExecutor(connections[alias])
        applied = [
            key
            for key in executor.loader.applied_migrations
            if key[0] == "overbae" and key in executor.loader.graph.nodes
        ]
        if not applied:
            raise CommandError(
                "This database has no applied Overmind migrations; select the development database"
            )
        apps = executor.loader.project_state([max(applied)]).apps
        if options["reconcile_preparation"]:
            if options["mapping"] or options["apply_mapping"]:
                raise CommandError("Reconcile one preparation separately from authority mappings")
            try:
                if options["receipt"]:
                    if not options["operator"]:
                        raise CommandError("Preparation reconciliation requires --operator")
                    path = Path(options["receipt"])
                    if path.stat().st_size > 32768:
                        raise CommandError("Creation and rejection receipts are limited to 32 KiB")
                    result = preparation_intent_recovery.reconcile(
                        apps,
                        alias,
                        options["reconcile_preparation"],
                        operator=options["operator"],
                        receipt=json.loads(path.read_text()),
                    )
                else:
                    row = (
                        apps.get_model("overbae", "TrainingPreparation")
                        .objects.using(alias)
                        .select_related("cell__dataset")
                        .get(pk=options["reconcile_preparation"])
                    )
                    result = preparation_intent_recovery.describe(row)
            except (OSError, ValueError, ValidationError, ObjectDoesNotExist) as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(canonical(result))
            return
        if options["receipt"]:
            raise CommandError("--receipt requires --reconcile-preparation")
        if options["mapping"]:
            if not options["operator"]:
                raise CommandError("Mapping verification requires --operator")
            entries = json.loads(Path(options["mapping"]).read_text())
            with transaction.atomic(using=alias):
                for entry in entries:
                    entity = entry.get("entity_type", "assignment")
                    model = "TrainingCampaign" if entity == "campaign" else "ResearchAssignment"
                    row = (
                        apps.get_model("overbae", model)
                        .objects.using(alias)
                        .select_for_update()
                        .get(pk=entry["entity"])
                    )
                    if row.fingerprint != entry["expected_fingerprint"]:
                        raise CommandError(
                            "The mapping fingerprint no longer identifies the record"
                        )
                    if (
                        not apps.get_model("overbae", "ProjectMembership")
                        .objects.using(alias)
                        .filter(
                            project_id=row.project_id,
                            user_id=options["operator"],
                            user__is_active=True,
                        )
                        .exists()
                    ):
                        raise CommandError(
                            "The mapping operator requires active project membership"
                        )
                    mandate = normalize(entry["mandate"])
                    payload = {
                        "entity": str(row.pk),
                        "expected_fingerprint": row.fingerprint,
                        "mandate": mandate,
                        "operator": options["operator"],
                    }
                    payload["mapping_fingerprint"] = fingerprint(payload)
                    if entity == "campaign":
                        if not hasattr(row, "authority_preflight"):
                            raise CommandError(
                                "Apply the additive authority schema before storing campaign mappings"
                            )
                        previous = row.authority_preflight
                        if previous and previous != payload:
                            raise CommandError("An immutable campaign mapping already exists")
                        row.authority_preflight = payload
                        row.save(using=alias, update_fields=["authority_preflight"])
                    else:
                        event = apps.get_model("overbae", "ResearchEvent")
                        previous = list(
                            event.objects.using(alias)
                            .filter(assignment=row, kind="authority_preflight")
                            .values_list("payload", flat=True)
                        )
                        if any(item != payload for item in previous):
                            raise CommandError(
                                "An immutable mapping already exists with different inputs"
                            )
                        if not previous:
                            event.objects.using(alias).create(
                                assignment=row, kind="authority_preflight", payload=payload
                            )
                changes, issues = classify(apps, alias)
                if issues:
                    raise CommandError("Mapping validation failed: " + canonical(issues))
                if not options["apply_mapping"]:
                    transaction.set_rollback(True, using=alias)
        else:
            if options["apply_mapping"]:
                raise CommandError("--apply-mapping requires --mapping")
            changes, issues = classify(apps, alias)
        counts = {}
        for model, _, _ in changes:
            counts[model] = counts.get(model, 0) + 1
        self.stdout.write(
            canonical(
                {
                    "updates": counts,
                    "issues": issues,
                    "mapping_applied": bool(options["mapping"] and options["apply_mapping"]),
                }
            )
        )
        if issues:
            raise CommandError(f"Resolve {len(issues)} retained authority issues before migration")
