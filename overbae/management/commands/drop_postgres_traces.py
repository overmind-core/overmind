"""Drop the tables that held traces before the collector did."""

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

# A project's rows may go only when the collector read back every one of its spans.
UNMOVED = """
SELECT held.project_id, held.spans, receipt.spans
FROM (
    SELECT project_id, sum(spans)::bigint AS spans FROM (
        SELECT project_id, count(*) AS spans FROM overbae_span GROUP BY project_id
        UNION ALL SELECT DISTINCT project_id, 0 FROM overbae_signalevent
        UNION ALL SELECT DISTINCT project_id, 0 FROM overbae_signalsubscription
    ) AS counted GROUP BY project_id
) AS held
JOIN overbae_project ON overbae_project.id = held.project_id
LEFT JOIN overbae_spanbackfill AS receipt ON receipt.project_id = held.project_id
WHERE receipt.spans IS DISTINCT FROM held.spans
ORDER BY held.spans DESC
"""


class Command(BaseCommand):
    help = (
        "Check that the collector holds every trace that is still in Postgres. "
        "With --drop, drop the old tables and columns when it does."
    )

    def add_arguments(self, parser):
        parser.add_argument("--drop", action="store_true", help="Drop them if the check passes.")

    @transaction.atomic
    def handle(self, *args, drop, **options):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT to_regclass('overbae_span') IS NOT NULL, "
                "to_regclass('overbae_spanbackfill') IS NOT NULL"
            )
            held, started = cursor.fetchone()
            if not held:
                self.stdout.write("Postgres holds no traces.")
                return
            if not started:
                raise CommandError("The collector has not started to copy the traces.")
            cursor.execute(UNMOVED)
            if unmoved := cursor.fetchall():
                lines = [
                    f"{project}: {spans} spans here, "
                    + ("not copied yet" if copied is None else f"{copied} copied")
                    for project, spans, copied in unmoved
                ]
                raise CommandError("The collector lacks traces of:\n" + "\n".join(lines))
            cursor.execute("SELECT count(*), coalesce(sum(spans), 0) FROM overbae_spanbackfill")
            projects, spans = cursor.fetchone()
            self.stdout.write(f"The collector holds all {spans} spans of {projects} projects.")
            if not drop:
                return
            cursor.execute(
                "DROP TABLE overbae_signalevent, overbae_signalsubscription, overbae_span, "
                "overbae_conversation, overbae_spanbackfill"
            )
            cursor.execute(
                "ALTER TABLE overbae_capability DROP COLUMN cli_version, "
                "DROP COLUMN usage_stats, DROP COLUMN last_activity_at"
            )
        self.stdout.write("Dropped the trace tables.")
