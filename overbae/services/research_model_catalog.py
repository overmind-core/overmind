from typing import Literal

from django.conf import settings
from pydantic import Field

from modal_shared.decisions import DECISION_OBJECTIVE, TEXT_OBJECTIVE
from overbae.modal import decision_catalog
from overbae.modal.model_registry import context_headroom, get_all_models_by_backend
from overbae.modal.training_type import normalize_training_type, training_context_length
from overbae.services import training_monitoring
from overbae.services.research_contract import Contract


class Catalog(Contract):
    query: str = Field(
        default="",
        max_length=200,
        description="Search model identity or display name across chat and decision models.",
    )
    family: Literal["chat", "decision"] | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=20)
    has_tool_calling: bool = False
    trainable_only: bool = Field(
        default=False, description="Require at least one available training method."
    )
    max_context: int | None = Field(
        default=None,
        gt=0,
        le=10000000,
        description="Minimum input capacity required of an enabled training method, in tokens.",
    )


def discover(request):
    decisions = decision_catalog.models()
    entries = {**get_all_models_by_backend("modal"), **decisions}
    models = []
    for identity, entry in entries.items():
        family = "decision" if identity in decisions else "chat"
        if request.family and family != request.family:
            continue
        if request.query.casefold() not in f"{identity} {entry['display']}".casefold():
            continue
        config = entry.get("finetuning", {})
        methods = normalize_training_type(config.get("training_type"))
        available = (
            decisions[identity]["training_available"]
            if family == "decision"
            else not entry.get("disabled") and any(method["enabled"] for method in methods.values())
        )
        if request.trainable_only and not available:
            continue
        if request.has_tool_calling and not entry.get("supports_tool_calling"):
            continue
        lengths = {
            kind: training_context_length(entry, kind)
            for kind, method in methods.items()
            if method["enabled"] and available
        }
        if request.max_context and not any(
            length and length >= request.max_context for length in lengths.values()
        ):
            continue
        models.append(
            {
                "model": identity,
                "name": entry["display"],
                "family": family,
                "parameters_b": entry["total_params_b"],
                "supports_tool_calling": entry.get("supports_tool_calling", False),
                "training": {
                    "available": available,
                    "unavailable_reason": entry.get("disabled_reason"),
                    "methods": methods,
                    "method_context_tokens": lengths,
                    "context_length": config.get("context_length"),
                    "min_batch_size": config.get("min_batch_size"),
                    "max_batch_size": config.get("max_batch_size"),
                    "monitoring": training_monitoring.capabilities(
                        settings.FINETUNING_BACKEND,
                        DECISION_OBJECTIVE if family == "decision" else TEXT_OBJECTIVE,
                    ),
                },
                **({"decision": entry["decision"]} if family == "decision" else {}),
            }
        )
    models.sort(key=lambda entry: (entry["parameters_b"], entry["model"]))
    end = request.offset + request.limit
    return {
        "models": models[request.offset : end],
        "total": len(models),
        "next_offset": end if end < len(models) else None,
        "scope": "Training model identities and registry capabilities across chat and decision families. Dataset compatibility is validated when binding the training operation; benchmark execution support is checked separately.",
    }


def training_context_fit(cell):
    report = (cell.intent_report or {}).get("train", {})
    longest = (cell.stats or {}).get("max_token_length")
    if not report.get("ok") or not longest:
        return None
    family = "decision" if report.get("format") == "decision" else "chat"
    headroom = context_headroom(settings.FINETUNING_BACKEND)
    required = longest + headroom
    page = discover(Catalog(family=family, trainable_only=True, max_context=required, limit=5))
    result = {
        "required_estimated_tokens": required,
        "reserved_context_tokens": headroom,
        "matching_foundations": page["total"],
        "candidates": [
            {
                "model": model["model"],
                "methods": {
                    method: length
                    for method, length in model["training"]["method_context_tokens"].items()
                    if length is not None and length >= required
                },
            }
            for model in page["models"]
        ],
    }
    if not page["total"]:
        result["reason"] = (
            "No available training method in this family fits the estimated longest row. Workshop can revise the input representation, preserve source groups and targets, and measure it again."
        )
    return result
