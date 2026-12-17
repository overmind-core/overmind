"""Where to place the SDK decorators, and whether a trace carries what live scoring reads.

Both are read-only: the plan comes from the capability card's anchors, and
verification grades spans in memory against the project's enabled matrix rows.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from overbae.api import overmind_attrs as oc_attrs
from overbae.innermind import evidence
from overbae.models import Capability, EvalMatrix
from overbae.services.capabilities import identity
from overbae.services.codebase.anchors import is_script_file, module_dotted_path
from overbae.services.spans import Span
from overbae.services.transcripts.envelope import MAX_EXPECTATIONS

DECORATORS = {
    "entry_point": '@overmind.entry_point(capability_id="{capability_id}")',
    "workflow": "@overmind.workflow()",
    "tool": "@overmind.tool()",
    "retrieval": "@overmind.retrieval()",
    "function": "@overmind.observe()",
}
SPAN_FIELDS = (
    "span_id",
    "trace_id",
    "parent_span_id",
    "span_type",
    "name",
    "start_time_ns",
    "end_time_ns",
    "attributes",
    "events",
    "resource_attrs",
    "status_code",
)
REQUIRED_FIELDS = ("span_id", "trace_id", "name")

GUIDANCE = {
    "identity": "Stamp overmind.capability.id: overmind.init(capability_id=...) or "
    "@overmind.entry_point(capability_id=...).",
    "root": "Decorate the capability's entry point so each run has one root span.",
    "input": "Capture the entry point's input: keep capture='auto'; when it lives on the "
    "instance, add self_attrs=['<attribute>'] (or pass format_input).",
    "output": "Return the answer from the entry point so its output is captured.",
    "tools": "Decorate each tool with @overmind.tool() so trajectory metrics see the calls.",
    "scored_rows": "Enable an eval matrix row that applies to these spans, or declare "
    "expectations on @overmind.observe(expectations=[...]).",
}


def target(qualname: str, file_ref: str) -> dict[str, str]:
    file = file_ref.split("#", 1)[0]
    module = module_dotted_path(file) if file else ""
    local = (
        qualname[len(module) + 1 :] if module and qualname.startswith(module + ".") else qualname
    )
    symbol = local.split(".")[0] if local else ""
    return {
        "file": file,
        "qualname": qualname,
        "module": module,
        "import_line": f"from {module} import {symbol}" if module and symbol else "",
    }


def _anchors(capability: Capability) -> list[dict[str, Any]]:
    card = (capability.improvement_metadata or {}).get("capability_card") or {}
    return [a for a in card.get("anchors") or [] if isinstance(a, dict) and a.get("qualname")]


def _is_script_anchor(anchor: dict[str, Any]) -> bool:
    return is_script_file(str(anchor.get("file") or "").split("#", 1)[0])


def placements(capability: Capability) -> list[dict[str, Any]]:
    """Decorator placements for Python anchors. JavaScript/TypeScript has no SDK: its spans
    arrive over OTLP, so its anchors carry no placement."""
    capability_id = str(capability.id)
    rows = []
    for anchor in _anchors(capability):
        if _is_script_anchor(anchor):
            continue
        kind = anchor.get("kind") if anchor.get("kind") in DECORATORS else "function"
        qualname = str(anchor["qualname"])
        file_ref = str(anchor.get("file") or "")
        placement = target(qualname, file_ref)
        rows.append(
            {
                "capability": capability.name,
                "capability_id": capability_id,
                "kind": kind,
                "target": placement,
                "required_decorator": DECORATORS[kind].format(capability_id=capability_id),
            }
        )
    return sorted(rows, key=lambda row: (row["kind"] != "entry_point", row["target"]["file"]))


def _capabilities(project, capability: Capability | None) -> list[Capability]:
    if capability is not None:
        return [capability]
    return list(Capability.objects.filter(project=project).current().order_by("name"))


def plan(project, capability: Capability | None = None) -> list[dict[str, Any]]:
    return [row for cap in _capabilities(project, capability) for row in placements(cap)]


def has_script_anchors(project, capability: Capability | None = None) -> bool:
    return any(
        _is_script_anchor(anchor)
        for cap in _capabilities(project, capability)
        for anchor in _anchors(cap)
    )


def build_spans(project_id, payload: list[dict]) -> tuple[list[Span], list[dict]]:
    spans, errors = [], []
    for index, raw in enumerate(payload):
        missing = [key for key in REQUIRED_FIELDS if not raw.get(key)]
        if missing:
            errors.append({"index": index, "error": f"missing {', '.join(missing)}"})
            continue
        spans.append(Span(project_id=project_id, **{k: raw[k] for k in SPAN_FIELDS if k in raw}))
    return spans, errors


def resolve_identity(project_id, span: Span) -> Capability | None:
    for attrs in (span.attributes or {}, span.resource_attrs or {}):
        if found := attrs.get(oc_attrs.CAPABILITY_ID):
            return identity.lookup_id(project_id, str(found))
    return None


def _answers_for_capability(span: Span, trace: dict[str, Span]) -> bool:
    """The trace root, or the topmost span of a capability: the span that carries its answer."""
    if span.is_root:
        return True
    if span.capability_id is None:
        return False
    parent = trace.get(span.parent_span_id)
    return parent is None or parent.capability_id != span.capability_id


def _scores(row: EvalMatrix, span: Span, trace: dict[str, Span]) -> bool:
    """Whether the collector scores the span with the row, as ``select_rows`` in
    ``packages/evals/src/processor.rs`` decides it."""
    if (
        (row.capability_id and row.capability_id != span.capability_id)
        or (row.span_type and row.span_type != span.span_type)
        or (row.span_name and row.span_name != span.name)
    ):
        return False
    if row.type != EvalMatrix.Type.LLM or row.span_type or row.span_name:
        return True
    # An unscoped expectation describes the capability's answer.
    return not evidence.is_tool(span) and _answers_for_capability(span, trace)


def _own_expectations(span: Span) -> list[str]:
    declared = [
        *evidence.read_expectations(span.attributes or {}),
        *evidence.declared_constraints(span),
    ]
    return list(dict.fromkeys(declared))[:MAX_EXPECTATIONS]


def grade(
    project_id, spans: list[Span], fallback: Capability | None = None
) -> list[dict[str, Any]]:
    """One result per capability: each check's state and how to fix what is missing."""
    for span in spans:
        if span.capability_id is None:
            span.capability = resolve_identity(project_id, span)
    by_id = {span.span_id: span for span in spans}
    for span in spans:
        ancestor, seen = span, set()
        while ancestor.capability_id is None and ancestor.parent_span_id in by_id:
            if ancestor.span_id in seen:
                break
            seen.add(ancestor.span_id)
            ancestor = by_id[ancestor.parent_span_id]
        if span.capability_id is None:
            span.capability = ancestor.capability if ancestor.capability_id else fallback
    matrix = list(EvalMatrix.objects.filter(project_id=project_id, enabled=True))
    groups: dict[Capability | None, list[Span]] = defaultdict(list)
    for span in spans:
        groups[span.capability].append(span)
    results = []
    for capability, members in groups.items():
        roots = [span for span in members if span.parent_span_id in (None, "")]
        root = roots[0] if roots else None
        tool_spans = [span for span in members if evidence.is_tool(span)]
        scored = {
            span.span_id: list(
                dict.fromkeys(
                    [
                        *(row.name for row in matrix if _scores(row, span, by_id)),
                        *_own_expectations(span),
                    ]
                )
            )
            for span in members
        }
        checks = {
            "identity": capability is not None,
            "root": len(roots) == 1,
            "input": bool(root and evidence.read_input(root)),
            "output": bool(root and evidence.read_output(root)),
            "tools": bool(tool_spans) or not _declares_tools(capability),
            "scored_rows": any(scored.values()),
        }
        results.append(
            {
                "capability": capability.name if capability else None,
                "capability_id": str(capability.id) if capability else None,
                "checks": {name: "ok" if ok else "missing" for name, ok in checks.items()},
                "punch_list": [
                    {"check": name, "instruction": GUIDANCE[name]}
                    for name, ok in checks.items()
                    if not ok
                ],
                "spans": [
                    {
                        "span_id": span.span_id,
                        "name": span.name,
                        "span_type": span.span_type,
                        "rows": scored[span.span_id][:20],
                    }
                    for span in members[:50]
                ],
            }
        )
    return results


def _declares_tools(capability: Capability | None) -> bool:
    card = (
        (capability.improvement_metadata or {}).get("capability_card") or {} if capability else {}
    )
    return bool(card.get("tool_spec"))
