import pytest

from .datasets import JUDGE, tickets, upload
from .stack import drain

pytestmark = pytest.mark.covers("evaluate")

WEAK_REPLY = "Your refund is on its way."


def test_evaluate(workshop, cli, sample_agent, worker, tmp_path, fake_llm, console):
    fake_llm.extra_models.append("fake/weak")
    fake_llm.on(lambda r: r.model == "fake/weak", WEAK_REPLY)
    answer = workshop.capability("answer")
    dataset = upload(
        cli, sample_agent, tickets(tmp_path), "--intent", "eval", "--capability", answer["id"]
    )
    drain(worker)

    group = workshop.call(
        "run_evaluation",
        {
            "name": "backtest",
            "dataset": dataset,
            "judge_model": JUDGE,
            "targets": [
                {"mode": "recorded", "label": "recorded", "is_baseline": True},
                {"mode": "generate", "model_name": "fake/candidate", "label": "candidate"},
                {"mode": "generate", "model_name": "fake/weak", "label": "weak"},
            ],
        },
    )
    drain(worker)

    runs = {run["label"]: workshop.read(run["resource"]["uri"]) for run in group["runs"]}
    assert {label: run["status"] for label, run in runs.items()} == dict.fromkeys(
        ("recorded", "candidate", "weak"), "completed"
    )
    assert len({tuple(m["name"] for m in run["matrix"]) for run in runs.values()}) == 1

    compared = {
        run["label"]: workshop.call("compare_evaluations", {"run": run["id"]})
        for run in group["runs"]
        if not run["is_baseline"]
    }
    assert all(c["baseline_label"] == "recorded" and c["paired"] == 3 for c in compared.values()), (
        compared
    )
    assert compared["candidate"]["overall"]["status"] == "unchanged"
    assert compared["weak"]["overall"]["status"] == "regressed"
    assert compared["weak"]["losses"] == 3

    project = workshop.project()["id"]
    console.goto(f"/evaluations?projectId={project}")
    for label in ("recorded", "candidate", "weak"):
        console.sees(f"backtest · {label}")
    console.click("backtest · weak")
    console.sees("Re-run")
    console.sees("Optimise")
    console.save_evidence("evaluate-weak-run")

    console.goto(f"/evaluations?projectId={project}&view=sets")
    console.press("Create benchmark")
    console.fill('[aria-label="Benchmark name"]', "Offline contract")
    console.choose('[aria-label="Add criterion"]', "Deterministic")
    console.fill('[aria-label="Criterion 1 name"]', "Exact output")
    console.fill(
        '[aria-label="Python code"]', "def evaluate(span):\n    return span.output == span.expected"
    )
    console.sees("Python validated")
    console.press("Save benchmark")
    console.sees("Create benchmark")
    console.sees("Offline contract")
    console.goto(f"/evaluations?projectId={project}&view=online")
    console.sees("Online · Read only")
    console.save_evidence("online-evaluations")
