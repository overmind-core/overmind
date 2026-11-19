from overbae.core.errors import InputValidationError
from overbae.services.datasets import rows
from overbae.services.datasets.examples import missing


def check_cell(cell, *, purpose="final"):
    if (purpose != "development" and cell.dataset.intent != "eval") or not (
        cell.fits("eval")[0] or cell.fits("train")[0]
    ):
        raise InputValidationError("Select a readable sealed evaluation or chat version")


def examples(cell):
    for row in rows.iter_rows(cell):
        transcript = row.extra.get("messages")
        if transcript and missing(row.expected_output):
            if (
                not isinstance(transcript, list)
                or len(transcript) < 2
                or not isinstance(transcript[-1], dict)
                or transcript[-1].get("role") != "assistant"
            ):
                raise InputValidationError(
                    "Sealed chat examples must end with an assistant reference"
                )
            response = transcript[-1]
            request = {"messages": transcript[:-1]}
            if row.extra.get("tools"):
                request["tools"] = row.extra["tools"]
            if (
                isinstance(row.input, dict)
                and "messages" in row.input
                and row.input
                != {
                    **request,
                    "messages": transcript,
                }
            ):
                raise InputValidationError(
                    "Sealed chat examples have conflicting input representations"
                )
            row.input = request
            row.expected_output = (
                response if response.get("tool_calls") else response.get("content")
            )
        yield row
