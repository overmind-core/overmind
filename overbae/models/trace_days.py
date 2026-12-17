from django.db import models


class TraceDay(models.Model):
    """A project's spans received on one UTC day. The collector counts and writes them, so
    reports over many projects need not open each project's trace database."""

    project = models.ForeignKey(
        "overbae.Project", on_delete=models.CASCADE, related_name="trace_days"
    )
    day = models.DateField()
    spans = models.BigIntegerField()
    # Root spans.
    traces = models.BigIntegerField()
    first_received_at = models.DateTimeField()
    last_received_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["project", "day"], name="uniq_trace_day"),
        ]
        indexes = [models.Index(fields=["day"], name="trace_day_day")]

    def __str__(self) -> str:
        return f"{self.project_id} {self.day}: {self.spans} spans"
