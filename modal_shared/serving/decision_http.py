"""Decision serving argv and the predict envelope DecisionEndpoint returns."""

from __future__ import annotations

import math


class DecisionInputError(ValueError):
    """A Clef-2 request the caller can fix. Inference failures stay out of this type."""


def validate_clef2_request(request) -> None:
    if not isinstance(request, dict):
        raise DecisionInputError("model and state are required")
    questions = request.get("questions")
    if not isinstance(request.get("model"), str) or "state" not in request:
        raise DecisionInputError("model and state are required")
    if not isinstance(questions, dict) or not questions:
        raise DecisionInputError("at least one question is required")
    for question_id, question in questions.items():
        if not isinstance(question, dict) or question.get("type") not in {
            "noul",
            "choice",
            "score",
        }:
            raise DecisionInputError(f"{question_id}: type must be noul, choice, or score")
        criteria = question.get("criteria")
        kind = question["type"]
        if kind == "choice" and (not isinstance(criteria, dict) or not criteria):
            raise DecisionInputError(f"{question_id}: criteria must not be empty")
        if kind == "score" and (not isinstance(criteria, list) or not criteria):
            raise DecisionInputError(f"{question_id}: criteria must not be empty")


def decision_endpoint_name(base_model_id: str) -> str:
    from modal_shared.modelfam import resolve

    key = resolve(base_model_id).key
    if key == "kev":
        return "KevEndpoint"
    if key == "baselabs":
        return "QevEndpoint"
    if key == "clef2":
        return "Clef2Endpoint"
    if key == "gavel":
        return "GavelEndpoint"
    return "DecisionEndpoint"


def qev_serve_command(
    *, model_path: str, served_name: str, max_model_len: int, port: int = 8000
) -> list[str]:
    """Patched OneJev text engine. The served name is what /v1/systemone matches."""
    return [
        "python",
        "-m",
        "modal_shared.qev_server",
        "--model",
        model_path,
        "--name",
        served_name,
        "--port",
        str(port),
        "--max-branch-tokens",
        str(max_model_len),
        "--max-request-tokens",
        str(max_model_len),
    ]


def clef2_serve_command(
    *, model_path: str, adapter_path: str = "", max_model_len: int, port: int = 8000
) -> list[str]:
    """Checkpoint systemone server. SGLang's Qwen4 image rejects this tokenizer."""
    command = [
        "python",
        "-m",
        "modal_shared.clef2_server",
        "--model",
        model_path,
        "--port",
        str(port),
        "--max-length",
        str(max_model_len),
    ]
    if adapter_path:
        command += ["--adapter", adapter_path]
    return command


def gavel_serve_command(
    *, model_path: str, adapter_path: str = "", max_model_len: int, port: int = 8000
) -> list[str]:
    """Native pplx or d3 systemone. vLLM and SGLang do not load this readout."""
    command = [
        "python",
        "-m",
        "modal_shared.gavel_server",
        "--model",
        model_path,
        "--port",
        str(port),
        "--max-length",
        str(max_model_len),
    ]
    if adapter_path:
        command += ["--adapter", adapter_path]
    return command


def decision_sglang_command(*, model_path: str, max_model_len: int, port: int = 8000) -> list[str]:
    """SGLang 0.5.23. Kev reads head.pt. A merged Clef folder reads joint_head.safetensors."""
    return [
        "sglang",
        "serve",
        "--model-path",
        model_path,
        "--context-length",
        str(max_model_len),
        "--host",
        "0.0.0.0",
        "--port",
        str(port),
    ]


def decision_base_vllm_command(
    *, model_path: str, served_name: str, max_model_len: int, port: int = 8000
) -> list[str]:
    """A catalog base whose decision head is already in the checkpoint."""
    return [
        "vllm",
        "serve",
        model_path,
        "--served-model-name",
        served_name,
        "--host",
        "0.0.0.0",
        "--port",
        str(port),
        "--max-model-len",
        str(max_model_len),
        "--gpu-memory-utilization",
        "0.90",
        "--enforce-eager",
        "--trust-remote-code",
        "--dtype",
        "bfloat16",
    ]


def systemone_question(request: dict) -> dict:
    kind = request["kind"]
    if kind == "noul":
        return {
            "type": "noul",
            "instructions": request["question"],
            "criteria": {"false": request["options"][0], "true": request["options"][1]},
        }
    if kind == "score":
        return {
            "type": "score",
            "instructions": request["question"],
            "criteria": list(request["options"]),
        }
    return {
        "type": "choice",
        "instructions": request["question"],
        "criteria": {option: option for option in request["options"]},
    }


def _labeled(options: list[str], raw: dict) -> list[float] | None:
    if all(option in raw for option in options):
        return [float(raw[option]) for option in options]
    folded = {str(key).casefold(): value for key, value in raw.items()}
    if all(option.casefold() in folded for option in options):
        return [float(folded[option.casefold()]) for option in options]
    return None


def _score_index(options: list[str], raw: dict) -> list[float] | None:
    # vLLM score answers are keyed by 0-based level index, not the level name.
    keys = [str(index) for index in range(len(options))]
    if all(key in raw for key in keys):
        return [float(raw[key]) for key in keys]
    return None


def probabilities_for(request: dict, answer: dict) -> list[float]:
    options = request["options"]
    raw = answer.get("probabilities")
    indexed = (
        _score_index(options, raw) if request["kind"] == "score" and isinstance(raw, dict) else None
    )
    labeled = _labeled(options, raw) if indexed is None and isinstance(raw, dict) else None
    if indexed is not None:
        values = indexed
    elif labeled is not None:
        values = labeled
    elif isinstance(raw, list) and len(raw) == len(options):
        values = [float(item) for item in raw]
    elif request["kind"] == "noul" and "noul" in answer:
        # vLLM labels a noul answer yes/no. The criteria text is options[0]/options[1],
        # and options[1] is the positive class.
        positive = float(answer["noul"])
        values = [1 - positive, positive]
    else:
        raise ValueError("Invalid decision probabilities")
    if len(values) != len(options) or any(
        not math.isfinite(value) or not 0 <= value <= 1 for value in values
    ):
        raise ValueError("Invalid decision probabilities")
    if not math.isclose(sum(values), 1, abs_tol=1e-3):
        raise ValueError("Invalid decision probabilities")
    return values


def systemone_body(request: dict, served_name: str) -> dict:
    return {
        "model": served_name,
        "state": request["state"],
        "questions": {"0": systemone_question(request)},
    }
