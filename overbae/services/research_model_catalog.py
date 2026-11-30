from django.conf import settings

from modal_shared.decisions import DECISION_OBJECTIVE, TEXT_OBJECTIVE
from overbae.modal import decision_catalog
from overbae.modal.model_registry import get_all_models_by_backend
from overbae.modal.training_type import normalize_training_type, training_context_length
from overbae.services import training_monitoring


def decision_models():
    """The decision models that can be trained now, smallest first."""
    return [
        {"model": identity, "name": entry["display"], "parameters_b": entry["total_params_b"]}
        for identity, entry in sorted(
            decision_catalog.models().items(),
            key=lambda item: (item[1]["total_params_b"], item[0]),
        )
        if entry["training_available"]
    ]


def discover(request):
    decisions = decision_catalog.models()
    entries = {**get_all_models_by_backend("baseten"), **decisions}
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
        if request.has_tool_calling and not entry.get("supports_tool_calling"):
            continue
        lengths = [
            training_context_length(entry, kind)
            for kind, method in methods.items()
            if method["enabled"]
        ]
        if request.max_context and not any(
            length and length >= request.max_context for length in lengths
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
