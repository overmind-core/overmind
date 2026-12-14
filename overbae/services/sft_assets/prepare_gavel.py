"""CPU preparation for Gavel. The trainer retokenizes with the native encoder."""

import json
from dataclasses import dataclass

from gavel_engine import admit_gavel_row
from preprocess import run
from transformers import AutoTokenizer

from modal_shared.serving.artifacts import atomic_json


@dataclass
class _Encoded:
    input_ids: list
    state: str


def _encode(tokenizer, record, max_length):
    del max_length
    state = record["state"]
    question = record["questions"]["decision"]
    text = "\n".join(
        (
            state,
            question.get("instructions") or "",
            json.dumps(question.get("criteria"), ensure_ascii=False, sort_keys=True),
        )
    )
    return _Encoded(
        input_ids=list(tokenizer(text, add_special_tokens=False)["input_ids"]),
        state=state,
    )


def prepare(request, output):
    run(
        request,
        output,
        AutoTokenizer.from_pretrained,
        None,
        decision_encode=_encode,
        decision_admit=admit_gavel_row,
    )
    report_path = output / "report.json"
    report = json.loads(report_path.read_text())
    if report.get("ready"):
        report["renderer"] = "gavel"
        atomic_json(report_path, report)
