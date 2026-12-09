"""CPU preparation for Base Labs decision checkpoints."""

import json
from dataclasses import dataclass

from preprocess import run
from qev_engine import admit_baselabs_row
from transformers import AutoTokenizer


@dataclass
class _Encoded:
    input_ids: list[int]
    state: str


def _encode(tokenizer, record, max_length):
    if max_length < 1:
        raise ValueError("max_length")
    state = record["state"]
    ids = tokenizer(state, add_special_tokens=False)["input_ids"]
    return _Encoded(input_ids=list(ids), state=state)


def prepare(request, output):
    run(
        request,
        output,
        AutoTokenizer.from_pretrained,
        None,
        decision_encode=_encode,
        decision_admit=admit_baselabs_row,
    )
    report_path = output / "report.json"
    report = json.loads(report_path.read_text())
    if report.get("ready"):
        report["renderer"] = "qev_slot"
        report_path.write_text(json.dumps(report, sort_keys=True))
