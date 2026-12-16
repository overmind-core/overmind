from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from overbae.models import AgentTask
from overbae.services import research_telemetry
from overbae.services.agents import tracing


class Command(BaseCommand):
    help = "Re-export committed orchestration receipts to their project's collector."

    def add_arguments(self, parser):
        parser.add_argument("--project", type=UUID, required=True)
        parser.add_argument("--task", type=UUID)
        parser.add_argument(
            "--include-retained",
            action="store_true",
            help="Include redacted historical receipt I/O for the configured capture project.",
        )

    def handle(self, *, project, task, include_retained, **options):
        if include_retained and not research_telemetry.captures(project):
            raise CommandError(
                "Enable payload capture for this exact project before exporting retained I/O"
            )
        roots = AgentTask.objects.filter(project_id=project, parent=None)
        if task:
            roots = roots.filter(pk=task)
        count = 0
        for root in roots.order_by("created_at").iterator(chunk_size=50):
            tracing.export(root, include_retained=include_retained)
            count += 1
        self.stdout.write(f"Exported {count} orchestration traces")
