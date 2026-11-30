from modal_shared.stacks import TRAIN_U2026_10_7
from overbae.core.errors import InputValidationError
from overbae.modal.model_registry import get_unsloth_image
from overbae.services.datasets import rows
from overbae.services.datasets.examples import missing

# The chat evaluation functions run in this training image: a checkpoint trained on another
# stack does not load in it.
QUALIFICATION_STACK = TRAIN_U2026_10_7


def qualifiable(model):
    return get_unsloth_image(model) == QUALIFICATION_STACK


def check_models(models):
    held = [model for model in models if not qualifiable(model)]
    if held:
        raise InputValidationError(
            f"{', '.join(held)} cannot be qualified on final chat data: generation qualification "
            "runs only models whose benchmark catalog entry lists rouge and tool_calls. Select "
            "one of those, or train without final data."
        )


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
