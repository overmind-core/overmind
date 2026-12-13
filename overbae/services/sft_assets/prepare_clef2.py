"""CPU preparation for Clef-2. Token spans come from the checkpoint encoder."""

import json

from preprocess import run
from transformers import AutoTokenizer


def _encode(tokenizer, record, max_length):
    from clef2_release import encode_record

    return encode_record(tokenizer, record, max_length=max_length)


def _admit(row):
    from modal_shared.decisions import decision_line

    decision = decision_line(row)["decision"]
    if "target_probabilities" not in decision:
        raise ValueError("Clef-2 training requires target_probabilities on every row")


def prepare(request, output):
    run(
        request,
        output,
        AutoTokenizer.from_pretrained,
        None,
        decision_encode=_encode,
        decision_admit=_admit,
    )
    report_path = output / "report.json"
    report = json.loads(report_path.read_text())
    if report.get("ready"):
        report["renderer"] = "clef2"
        report_path.write_text(json.dumps(report, sort_keys=True))
