from __future__ import annotations

import asyncio

from overbae.innermind import evidence
from overbae.innermind.evals import evaluator_factory, expectation_rows, matches
from overbae.innermind.metrics import Metric, answers_for_capability, mean_of
from overbae.models import EvalMatrix, Span

# Judging passes per span, counted before the judges are called so a killed or hung pass
# counts too. A failing row on the last pass, or every row still missing once the passes are
# spent, is recorded as an error metric and the span is scored.
MAX_ATTEMPTS = 3


class SpanProcessor:
    """Scores one span against the matching matrix rows and its own expectations."""

    def __init__(self, project_id: str, pinned: dict | None = None):
        self.project_id = str(project_id)
        self.pinned = pinned

    def takes_unscoped_expectations(self, span: Span, trace: dict[str, Span]) -> bool:
        """Unscoped llm rows describe the capability's answer."""
        return answers_for_capability(span, trace)

    def applies(self, row: EvalMatrix, span: Span) -> bool:
        return matches(row, span)

    def rows(
        self, span: Span, matrix: list[EvalMatrix], trace: dict[str, Span]
    ) -> list[EvalMatrix]:
        rows: dict[str, EvalMatrix] = {}
        for row in matrix:
            if not self.applies(row, span):
                continue
            unscoped = not row.span_type and not row.span_name
            if (
                row.type == EvalMatrix.Type.LLM
                and unscoped
                and not self.takes_unscoped_expectations(span, trace)
            ):
                continue
            rows[row.name] = row
        for row in expectation_rows(span):
            rows.setdefault(row.name, row)
        return list(rows.values())

    async def evaluate(
        self,
        span: Span,
        matrix: list[EvalMatrix],
        trace: dict[str, Span] | None = None,
        *,
        fallback_intent: str = "",
        judge: bool = True,
        last_attempt: bool = False,
    ) -> Span:
        """Writes "score" only once the result is final; a span without it is retried.

        The span is judged with what has arrived: an ancestor or the root that lands later
        never changes its score. A row's metric is kept in ``attrs["partial"]`` the moment
        it is computed, so a retry judges only the rows that failed. A failing row raises
        its error unless this is the ``last_attempt``; then it, like every missing row when
        ``judge`` is off, is recorded as an error metric and the span is scored with the
        rest."""
        trace = trace or {span.span_id: span}
        attrs = span.eval_attributes

        intent = evidence.read_intent(span, trace, fallback_intent)
        rows = self.rows(span, matrix, trace)
        span.eval_attributes = {**attrs, "intent": intent or fallback_intent}
        nodes = list(trace.values())
        done: dict[str, dict] = dict(attrs.get("partial") or {})
        # Rows with the same expectation are judged once per span.
        distinct = (
            {
                (row.type, row.source, str(row.judge_options)): row
                for row in rows
                if row.name not in done
            }.values()
            if judge
            else []
        )
        outcomes = await asyncio.gather(
            *(
                evaluator_factory.get_evaluator(row, self.project_id, self.pinned).score(
                    row, span, nodes
                )
                for row in distinct
            ),
            return_exceptions=True,
        )
        by_source = {}
        failed: list[Exception] = []
        for row, outcome in zip(distinct, outcomes, strict=True):
            if isinstance(outcome, Exception):
                failed.append(outcome)
            elif isinstance(outcome, BaseException):
                raise outcome
            else:
                by_source[(row.type, row.source, str(row.judge_options))] = outcome
        for row in rows:
            if row.name not in done and (row.type, row.source, str(row.judge_options)) in by_source:
                done[row.name] = by_source[(row.type, row.source, str(row.judge_options))].as_dict(
                    row.type
                )

        if failed and not last_attempt:
            span.eval_attributes = {
                **span.eval_attributes,
                "partial": done,
                "error": f"{type(failed[0]).__name__}: {failed[0]}",
            }
            raise failed[0]
        for row in rows:
            done.setdefault(
                row.name,
                Metric(row.name, error=f"scoring failed after {MAX_ATTEMPTS} attempts").as_dict(
                    row.type
                ),
            )
        metrics = {row.name: done[row.name] for row in rows}
        span.eval_attributes = {
            "version": attrs.get("version", 0) + 1,
            "intent": intent or fallback_intent,
            "fingerprint": evidence.fingerprint(span),
            "score": mean_of(metric["score"] for metric in metrics.values()),
            "metrics": metrics,
        }
        return span


class LLMSpanProcessor(SpanProcessor):
    pass


class WorkflowSpanProcessor(SpanProcessor):
    pass


class ToolSpanProcessor(SpanProcessor):
    def takes_unscoped_expectations(self, span: Span, trace: dict[str, Span]) -> bool:
        return False


class RetrievalSpanProcessor(ToolSpanProcessor):
    pass


class GenericSpanProcessor(SpanProcessor):
    pass


class SpanProcessorFactory:
    processors: dict[str, type[SpanProcessor]] = {
        Span.SpanType.LLM_CALL: LLMSpanProcessor,
        Span.SpanType.WORKFLOW: WorkflowSpanProcessor,
        Span.SpanType.TOOL_CALL: ToolSpanProcessor,
        "tool": ToolSpanProcessor,
        Span.SpanType.RETRIEVAL: RetrievalSpanProcessor,
    }

    def get_processor(self, span: Span) -> SpanProcessor:
        return self.processors.get(span.span_type, GenericSpanProcessor)(span.project_id)


span_processor_factory = SpanProcessorFactory()
