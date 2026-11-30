import json
import tempfile
from collections import defaultdict
from pathlib import Path

import numpy as np
from rouge_score.rouge_scorer import RougeScorer

from modal_shared.serving.artifacts import atomic_json, digest_file
from modal_shared.training_monitoring import fingerprint
from overbae.services import generation_evaluation

METRICS = ("rouge1", "rouge2", "rougeL")
SCORER = {
    "package": "rouge-score",
    "version": "0.1.2",
    "use_stemmer": True,
    "statistic": "fmeasure",
}


def write_suite(cell, target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        staging = Path(temporary) / "suite"
        staging.mkdir()
        count = 0
        with (
            (staging / "inputs.jsonl").open("w") as inputs,
            (staging / "references.jsonl").open("w") as references,
        ):
            for row in generation_evaluation.examples(cell):
                request, reference = row.input, row.expected_output
                if (
                    not isinstance(request, dict)
                    or set(request) != {"messages"}
                    or not isinstance(reference, str)
                    or not reference.strip()
                ):
                    raise ValueError(
                        "Text qualification needs input-only messages and a separate nonempty reference"
                    )
                messages = request["messages"]
                if (
                    not messages
                    or messages[-1].get("role") != "user"
                    or any(
                        m.get("role") not in {"system", "user"}
                        or not isinstance(m.get("content"), str)
                        for m in messages
                    )
                ):
                    raise ValueError("Text qualification inputs must end at the user request")
                identity = {"key": str(row.index), "input_sha256": fingerprint(request)}
                inputs.write(json.dumps({**identity, "input": request}) + "\n")
                references.write(
                    json.dumps(
                        {
                            **identity,
                            "benchmark": cell.dataset.name,
                            "group": str(row.extra.get("group") or identity["input_sha256"]),
                            "reference": reference,
                        }
                    )
                    + "\n"
                )
                count += 1
        if not count:
            raise ValueError("Text qualification requires at least one reference")
        (staging / "failures.jsonl").write_text("")
        atomic_json(
            staging / "manifest.json",
            {
                "decisions": count,
                "source_rows": cell.rows,
                "cell": str(cell.pk),
                "fingerprint": cell.fingerprint,
                "scorer": SCORER,
                "files": {
                    name: digest_file(staging / name)
                    for name in ("inputs.jsonl", "references.jsonl", "failures.jsonl")
                },
            },
        )
        staging.rename(target)
    return target / "inputs.jsonl"


def compare(source, *, baseline, candidate, seed, samples):
    def records(path):
        with path.open() as stream:
            return [json.loads(line) for line in stream]

    references = records(source / "references.jsonl")
    identities = {item["key"] for item in references}
    scorer = RougeScorer(list(METRICS), use_stemmer=True)
    cards, values, groups = {}, {}, defaultdict(list)
    for index, reference in enumerate(references):
        groups[reference["group"]].append(index)
    for label, arm in (("baseline", baseline), ("candidate", candidate)):
        raw = records(source / f"{arm}.jsonl")
        predictions = {item["key"]: item for item in raw}
        if len(predictions) != len(raw) or set(predictions) != identities:
            raise ValueError("Qualification requires one prediction for every sealed input")
        scores, stopped = [], 0
        for reference in references:
            prediction = predictions[reference["key"]]
            if prediction.get("input_sha256") != reference["input_sha256"] or not isinstance(
                prediction.get("output"), str
            ):
                raise ValueError("Text prediction identity or output is invalid")
            text = prediction["output"]
            stopped += prediction.get("finish_reason") == "stop"
            scored = scorer.score(reference["reference"], text)
            scores.append([scored[name].fmeasure for name in METRICS])
        values[label] = np.asarray(scores)
        cards[label] = {
            "benchmarks": {
                references[0]["benchmark"]: {
                    "expected": len(references),
                    "scored": len(scores),
                    "coverage": 1.0,
                    "missing_predictions": 0,
                    "invalid_predictions": 0,
                    "incompatible_inputs": 0,
                    "stopped": stopped,
                    "output_limited": len(scores) - stopped,
                    "metrics": {
                        name: {"mean": float(values[label][:, index].mean()), "count": len(scores)}
                        for index, name in enumerate(METRICS)
                    },
                }
            },
            "predictions_sha256": digest_file(source / f"{arm}.jsonl"),
            "suite_manifest_sha256": digest_file(source / "manifest.json"),
        }
    # Resample source groups together so repeated records cannot shrink uncertainty.
    delta = values["candidate"] - values["baseline"]
    rng = np.random.default_rng(seed)
    members = list(groups.values())
    draws = np.asarray(
        [
            delta[
                np.concatenate([members[i] for i in rng.integers(0, len(members), len(members))])
            ].mean(axis=0)
            for _ in range(samples)
        ]
    )
    paired = {
        name: {
            "candidate_minus_baseline": float(delta[:, index].mean()),
            "interval_95": [float(x) for x in np.quantile(draws[:, index], [0.025, 0.975])],
        }
        for index, name in enumerate(METRICS)
    }
    return {
        **cards,
        "benchmarks": {
            references[0]["benchmark"]: {
                "metrics": paired,
                "paired_decisions": len(delta),
                "expected": len(references),
            }
        },
        "paired": {"metrics": paired, "groups": len(groups), "samples": samples, "seed": seed},
        "scorer": SCORER,
        "interpretation": "Paired lexical overlap with retained human references. ROUGE does not establish factual correctness or operational safety. Truncated outputs are scored as emitted and counted separately.",
    }
