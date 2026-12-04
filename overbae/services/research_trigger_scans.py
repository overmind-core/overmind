from django.db.models import Q

from overbae.core.errors import InputValidationError
from overbae.innermind.metrics import FAIL_BELOW
from overbae.models import ResearchTriggerScan, ResearchTriggerScanPage, Span
from overbae.services import context_graph

PAGE = 200


def advance(trigger, *, since, until):
    scan = trigger.scans.filter(version=trigger.version, state="building").first()
    if scan is None:
        scan = ResearchTriggerScan.objects.create(
            trigger=trigger, version=trigger.version, since=since, until=until
        )
    roots = Span.objects.filter(
        project_id=trigger.experiment.project_id,
        capability_id=trigger.capability_id,
        parent_span_id__isnull=True,
        received_at__gte=scan.since,
        received_at__lt=scan.until,
    )
    if scan.cursor:
        roots = roots.filter(pk__gt=scan.cursor)
    rows = list(
        roots.annotate(failing=Q(status_code=2) | Q(eval_attributes__score__lt=FAIL_BELOW))
        .only("pk", "status_code", "eval_attributes")
        .order_by("pk")[: PAGE + 1]
    )
    page = rows[:PAGE]
    entries = {
        str(row.pk): context_graph.fingerprint([row.status_code, row.eval_attributes])
        for row in page
        if row.failing
    }
    digest = context_graph.fingerprint(entries)
    ResearchTriggerScanPage.objects.create(
        scan=scan, ordinal=scan.pages, entries=entries, fingerprint=digest
    )
    scan.fingerprint = context_graph.fingerprint([scan.fingerprint, digest])
    for key, value in sorted(entries.items()):
        scan.measurement_fingerprint = context_graph.fingerprint(
            [scan.measurement_fingerprint, key, value]
        )
    scan.total += len(page)
    scan.evaluated += sum("score" in row.eval_attributes for row in page)
    scan.failing += len(entries)
    scan.pages += 1
    scan.cursor = page[-1].pk if page else scan.cursor
    scan.state = "building" if len(rows) > PAGE else "completed"
    scan.save()
    return scan


def evidence(scan):
    return {
        "since": scan.since.isoformat(),
        "until": scan.until.isoformat(),
        "failing": scan.failing,
        "total": scan.total,
        "evaluated": scan.evaluated,
        "manifest_ref": {
            "scan": str(scan.pk),
            "fingerprint": scan.fingerprint,
            "entries": scan.failing,
        },
    }


def entries(evidence, trigger):
    reference = evidence.get("manifest_ref")
    if not reference:
        return
    scan = ResearchTriggerScan.objects.filter(
        pk=reference["scan"],
        trigger=trigger,
        state="completed",
        fingerprint=reference["fingerprint"],
    ).first()
    if scan is None:
        raise InputValidationError("Retained failure evidence is unavailable")
    count, pages, digest = 0, 0, ""
    previous = None
    for page in scan.chunks.order_by("ordinal").iterator(chunk_size=1):
        if page.ordinal != pages or context_graph.fingerprint(page.entries) != page.fingerprint:
            raise InputValidationError("Retained failure evidence changed")
        digest = context_graph.fingerprint([digest, page.fingerprint])
        pages += 1
        for key, value in sorted(page.entries.items()):
            if previous is not None and key <= previous:
                raise InputValidationError("Retained failure evidence ordering changed")
            previous, count = key, count + 1
            yield key, value
    if (
        digest != scan.fingerprint
        or count != scan.failing
        or pages != scan.pages
        or count != reference["entries"]
    ):
        raise InputValidationError("Retained failure evidence is incomplete")


def has_new(evidence, trigger):
    previous_id = trigger.source_state.get("failure_manifest_fire")
    prior = trigger.fires.get(pk=previous_id).evidence if previous_id else {}
    earlier = iter(entries(prior, trigger))
    previous = next(earlier, None)
    novel = False
    for key, value in entries(evidence, trigger):
        while previous and previous[0] < key:
            previous = next(earlier, None)
        novel |= previous is None or previous != (key, value)
    # Consume both streams even after a new entry: every retained page must verify.
    for _ in earlier:
        pass
    return novel


def page(experiment, fire, *, cursor=0, limit=100):
    if not 1 <= limit <= 100 or cursor < 0:
        raise InputValidationError("Choose a valid evidence page")
    record = experiment.triggers.get(pk=fire.trigger_id).fires.get(pk=fire.pk)
    reference = record.evidence.get("manifest_ref", {})
    scan = ResearchTriggerScan.objects.filter(
        pk=reference.get("scan"),
        trigger=record.trigger,
        state="completed",
        fingerprint=reference.get("fingerprint"),
    ).first()
    if scan is None:
        raise InputValidationError("The retained failure scan is unavailable")
    ordinal, offset = divmod(cursor, PAGE)
    chunk = scan.chunks.filter(ordinal=ordinal).first()
    if chunk is None or context_graph.fingerprint(chunk.entries) != chunk.fingerprint:
        raise InputValidationError("The retained evidence page is unavailable")
    ordered = sorted(chunk.entries.items())
    next_cursor = (
        cursor + limit
        if len(ordered) > offset + limit
        else (ordinal + 1) * PAGE
        if ordinal + 1 < scan.pages
        else None
    )
    return {
        "fire": str(record.pk),
        "entries": [
            {"span": key, "fingerprint": value} for key, value in ordered[offset : offset + limit]
        ],
        "total": scan.failing,
        "next_cursor": next_cursor,
    }
