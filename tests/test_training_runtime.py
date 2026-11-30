import json
import subprocess
import sys
import threading
import time

import pytest

from modal_shared.training_monitoring import fingerprint, resolve_policy
from training_runtime import Session
from training_runtime.bridge import Bridge, serve, server
from training_runtime.bridge_client import request
from training_runtime.engine import qualifying
from training_runtime.journal import Journal
from training_runtime.procedures import (
    load_procedure,
    resolve_procedure,
    validate_training_metadata,
)

pytestmark = pytest.mark.covers("model-runtime")


def staged(tmp_path):
    contract = {
        "identity": "fixture",
        "generation": 1,
        "configuration": {"learning_rate": 0.001, "max_grad_norm": 1.0},
        "limits": {
            "max_seconds": 3600,
            "max_cost_usd": 10,
            "max_reviews": 4,
            "max_interventions": 3,
            "learning_rate": [0.00001, 0.01],
            "clip_norm": [0.1, 2],
        },
    }
    (tmp_path / "execution.json").write_text(json.dumps(contract))
    return Session(tmp_path)


def command(identity="adjust", operation="set_learning_rate", arguments=None, revision=0):
    return {
        "id": identity,
        "generation": 1,
        "expected_revision": revision,
        "operation": operation,
        "arguments": arguments if arguments is not None else {"value": 0.0001},
        "fingerprint": "a" * 64,
    }


def test_bridge_control_client_uses_loopback_and_preserves_command_identity(tmp_path):
    session = staged(tmp_path)
    httpd = server(Bridge(tmp_path), ("127.0.0.1", 0))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    try:
        assert request("/status", port=port)["identity"] == "fixture"
        control = command()
        assert request("/commands", {"commands": [control]}, port=port) == {
            "accepted": [control["id"]]
        }
        assert session.journal.pending() == [control]
        with pytest.raises(RuntimeError, match="HTTP 400"):
            request("/commands", {"commands": [{**control, "generation": 2}]}, port=port)
    finally:
        httpd.shutdown()
        thread.join()
        httpd.server_close()


def test_runtime_does_not_repeat_a_control_after_acknowledgement_loss_and_reopen(tmp_path):
    session = staged(tmp_path)
    bridge = Bridge(tmp_path)
    request = command()
    bridge.receive([request])
    effects = []
    session.boundary(
        4, apply_parameter=lambda *args: effects.append(args), checkpoint=None, evaluate=None
    )
    bridge.receive([request])
    reopened = Session(tmp_path)
    reopened.boundary(
        5, apply_parameter=lambda *args: effects.append(args), checkpoint=None, evaluate=None
    )
    assert effects == [("set_learning_rate", 0.0001)]
    receipt = Journal(tmp_path).events(0)[0]
    assert receipt["payload"]["configuration"]["learning_rate"] == 0.0001
    assert receipt["step"] == 4 and reopened.revision == 1
    with pytest.raises(ValueError):
        bridge.receive([{**request, "arguments": {"value": 0.0002}}])


def test_stop_has_priority_over_pending_parameter_changes_at_the_same_boundary(tmp_path):
    session = staged(tmp_path)
    Bridge(tmp_path).receive([command(), command("stop", "stop", {})])
    effects = []
    assert not session.boundary(
        3, apply_parameter=lambda *args: effects.append(args), checkpoint=None, evaluate=None
    )
    assert not effects
    receipts = session.journal.events(0)
    assert [event["payload"]["state"] for event in receipts] == ["applied", "rejected"]
    assert session.configuration["learning_rate"] == 0.001


@pytest.mark.parametrize("operation", ["stop", "finish"])
def test_acknowledged_disposition_survives_process_death_before_boundary_returns(
    tmp_path, operation
):
    session = staged(tmp_path)
    contract = session.contract
    contract["configuration"]["monitoring"] = {"selection": "development_loss"}
    (tmp_path / "execution.json").write_text(json.dumps(contract))
    session.journal.save_fact(
        "effective", {"configuration": contract["configuration"], "revision": 0}
    )
    Bridge(tmp_path).receive([command(operation, operation, {})])
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, sys
from training_runtime import Session
def crash(frame, event, arg):
    if event == "return" and frame.f_code.co_name == "acknowledge":
        os._exit(73)
    return crash
session = Session(sys.argv[1])
sys.settrace(crash)
session.boundary(4, apply_parameter=None, checkpoint=None, evaluate=None)
""",
            str(tmp_path),
        ],
        check=False,
        timeout=10,
    )
    assert child.returncode == 73
    reopened = Session(tmp_path)
    assert not reopened.journal.pending()
    assert not reopened.boundary(5, apply_parameter=None, checkpoint=None, evaluate=None)
    assert reopened.stopped if operation == "stop" else reopened.finishing
    assert reopened.revision == 1


def test_nonfinite_metrics_trigger_local_stop_without_storing_fake_loss(tmp_path):
    session = staged(tmp_path)
    assert not session.metrics(6, loss=float("nan"))
    assert not Session(tmp_path).boundary(6, apply_parameter=None, checkpoint=None, evaluate=None)
    events = session.journal.events(0)
    assert events[0]["kind"] == "health"
    assert not any(event["kind"] == "metrics" for event in events)


def test_completed_optimizer_evidence_is_not_limited_to_the_first_event_page(tmp_path):
    session = staged(tmp_path)
    with session.journal.connect() as db:
        for _ in range(501):
            session.journal.emit("heartbeat", {"phase": "preparing"}, db=db)
    session.metrics(0, loss=1.0)
    with pytest.raises(RuntimeError, match="optimizer step"):
        session.require_optimizer_step(1)
    session.metrics(4, loss=0.8)
    Session(tmp_path).require_optimizer_step(4)


@pytest.mark.parametrize("selection", ["development_loss", "generation"])
def test_finish_seals_a_model_while_later_user_cancel_still_takes_precedence(tmp_path, selection):
    session = staged(tmp_path)
    session.configuration["monitoring"] = {"selection": selection}
    bridge = Bridge(tmp_path)
    bridge.receive([command("finish", "finish", {})])
    assert not session.boundary(100, apply_parameter=None, checkpoint=None, evaluate=None)
    assert session.finishing and not session.stopped
    artifact = {"files": {"weights": {"bytes": 1, "sha256": "b" * 64}}}
    reopened = Session(tmp_path)
    reopened.finish(artifact=artifact)
    assert reopened.journal.fact("result")["state"] == "succeeded"
    bridge.receive([command("cancel", "stop", {}, revision=1)])
    reopened.boundary(100, apply_parameter=None, checkpoint=None, evaluate=None)
    reopened.finish(artifact=artifact)
    assert reopened.journal.fact("result")["state"] == "stopped"


def test_stale_generation_is_rejected_before_the_command_reaches_the_trainer(tmp_path):
    session = staged(tmp_path)
    with pytest.raises(ValueError):
        Bridge(tmp_path).receive([{**command(), "generation": 2}])
    assert not session.journal.pending()


def test_program_exit_without_a_result_is_a_failure_even_when_exit_code_is_zero(tmp_path):
    session = staged(tmp_path)
    source = "print('completed')\n"
    program = tmp_path / "program"
    program.mkdir()
    (program / "train.py").write_text(source)
    contract = {
        **session.contract,
        "files": {"train.py": fingerprint(source)},
        "manifest": {"entrypoint": "train.py"},
    }
    (tmp_path / "execution.json").write_text(json.dumps(contract))
    Bridge(tmp_path).run()
    result = session.journal.events(0)[-1]
    assert result["payload"]["state"] == "failed"
    assert session.journal.fact("process")["state"] == "failed"


def test_failed_program_retains_its_error_alongside_the_real_process_exit_code(tmp_path):
    session = staged(tmp_path)
    source = (
        "from training_runtime import Session\n"
        "Session().finish(error=RuntimeError('Optimizer state is corrupt'))\n"
        "raise SystemExit(1)\n"
    )
    program = tmp_path / "program"
    program.mkdir()
    (program / "train.py").write_text(source)
    contract = {
        **session.contract,
        "files": {"train.py": fingerprint(source)},
        "manifest": {"entrypoint": "train.py"},
    }
    (tmp_path / "execution.json").write_text(json.dumps(contract))
    Bridge(tmp_path).run()
    result = session.journal.events(0)[-1]["payload"]
    assert result["state"] == "failed"
    assert result["error"] == "Optimizer state is corrupt"
    assert result["process_exit_code"] == 1


def test_isolated_authored_program_qualifies_then_trains_without_changing_frozen_inputs(
    tmp_path, monkeypatch
):
    session = staged(tmp_path)
    source = """import json, os
from training_runtime import Session
from training_runtime.artifacts import seal
s = Session()
assert 'TRAINING_TEST_SECRET' not in os.environ
assert os.environ['TRL_SRC'] == '/opt/trl_src'
assert os.environ['UNSLOTH_COMPILE_DISABLE'] == '1'
data = json.loads(open(s.contract['inputs']).read())
s.start()
w = 0.0
steps = 2 if s.contract['phase'] == 'qualification' else 12
for step in range(1, steps + 1):
    gradient = sum(2*x*(w*x-y) for x,y in data)/len(data)
    w -= 0.03*gradient
    loss = sum((w*x-y)**2 for x,y in data)/len(data)
    s.metrics(step, loss=loss)
    if not s.boundary(step, apply_parameter=None, checkpoint=None, evaluate=None):
        break
output = s.directory/'output'
output.mkdir()
(output/'weights.json').write_text(json.dumps({'w':w}))
(s.directory/'runtime-receipt.json').write_text(json.dumps({'optimizer_steps':step,'finite_loss':True,'program':s.contract['identity'],'data':s.contract['data_identity']}))
s.finish(artifact=seal(output))
"""
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps([[1, 2], [2, 4], [3, 6]]))
    before = inputs.read_bytes()
    program = tmp_path / "program"
    program.mkdir()
    (program / "train.py").write_text(source)
    contract = {
        **session.contract,
        "files": {"train.py": fingerprint(source)},
        "manifest": {"entrypoint": "train.py"},
        "inputs": str(inputs),
        "data_identity": fingerprint(before.decode()),
        "phase": "training",
        "qualification": {"state": "pending", "identity": {"program": "fixture"}},
        "resources": {"usage_id": "fixture-lease", "gpu_type": "cpu", "gpu_count": 0},
    }
    (tmp_path / "execution.json").write_text(json.dumps(contract))
    monkeypatch.setenv("TRAINING_TEST_SECRET", "must-not-reach-child")
    monkeypatch.setenv("TRL_SRC", "/opt/trl_src")
    monkeypatch.setenv("UNSLOTH_COMPILE_DISABLE", "1")
    Bridge(tmp_path).run()
    events = session.journal.events(0)
    assert events[0]["kind"] == "qualification" and events[0]["payload"]["state"] == "passed"
    assert events[-1]["payload"]["state"] == "succeeded"
    usage = events[-2]["payload"]["compute_usage"]
    assert events[-2]["kind"] == "heartbeat" and usage["elapsed_seconds"] > 0
    assert usage["memory_gib_seconds"] is None
    losses = [event["payload"]["loss"] for event in events if event["kind"] == "metrics"]
    assert len(losses) == 12 and losses[-1] < losses[0] / 100
    assert inputs.read_bytes() == before
    assert json.loads((tmp_path / "events.json").read_text()) == events


def test_authored_procedure_is_invoked_without_module_bootstrap(tmp_path):
    source = tmp_path / "fit.py"
    source.write_text(
        "def fit(model, tokenizer):\n"
        "    model.append(tokenizer)\n"
        "if __name__ == '__main__':\n"
        "    raise RuntimeError('must not execute the bootstrap')\n"
    )
    path, name = resolve_procedure(tmp_path, "fit.py:fit")
    procedure = load_procedure(path, name)
    result = []
    procedure(result, "retained-tokenizer")
    assert result == ["retained-tokenizer"]


@pytest.mark.parametrize(
    "source",
    [
        "other = 1",
        "fit = 1",
        "def fit(model): pass",
        "def fit(model, tokenizer, extra): pass",
        "async def fit(model, tokenizer): pass",
        "def fit(model, tokenizer): yield None",
    ],
)
def test_invalid_authored_procedure_fails_before_model_loading(tmp_path, source):
    path = tmp_path / "fit.py"
    path.write_text(source)
    with pytest.raises(ValueError):
        load_procedure(path, "fit")


def test_authored_procedure_cannot_escape_the_retained_package(tmp_path):
    root = tmp_path / "program"
    root.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("def fit(model, tokenizer): pass")
    (root / "escape.py").symlink_to(outside)
    for specification in ["../outside.py:fit", "escape.py:fit", "fit.py", "fit.py:fit()"]:
        with pytest.raises(ValueError):
            resolve_procedure(root, specification)


@pytest.mark.parametrize("succeeds", [True, False])
def test_bridge_exits_after_exporting_terminal_evidence_without_an_observer(tmp_path, succeeds):
    session = staged(tmp_path)
    source = (
        "from training_runtime import Session\n"
        "from training_runtime.artifacts import seal\n"
        "s = Session()\n"
        "output = s.directory / 'output'\n"
        "output.mkdir()\n"
        "(output / 'weights').write_text('retained')\n"
        + (
            "s.finish(artifact=seal(output))\n"
            if succeeds
            else "raise RuntimeError('training failed')\n"
        )
    )
    program = tmp_path / "program"
    program.mkdir()
    (program / "train.py").write_text(source)
    (tmp_path / "execution.json").write_text(
        json.dumps(
            {
                **session.contract,
                "files": {"train.py": fingerprint(source)},
                "manifest": {"entrypoint": "train.py"},
            }
        )
    )
    bridge = Bridge(tmp_path)
    httpd = server(bridge, ("127.0.0.1", 0))
    thread = threading.Thread(target=serve, args=(bridge, httpd), daemon=True)
    thread.start()
    try:
        request("/start", {"identity": "fixture"}, port=httpd.server_address[1])
        thread.join(timeout=10)
        assert not thread.is_alive(), (
            "A completed bridge must not require polling to release compute"
        )
        events = json.loads((tmp_path / "events.json").read_text())
        assert events[-1]["payload"]["state"] == ("succeeded" if succeeds else "failed")
        assert events == session.journal.events(0)
    finally:
        bridge.finished.set()
        thread.join(timeout=2)
        httpd.server_close()


def test_authored_checkpoint_with_missing_identity_metadata_is_rejected(tmp_path):
    (tmp_path / "decision.json").write_text(json.dumps({"training": {"base_identity": "verified"}}))
    with pytest.raises(ValueError, match="head_initialization_seed"):
        validate_training_metadata(tmp_path)


@pytest.mark.parametrize("training", [None, [], "unverified"])
def test_authored_checkpoint_requires_structured_training_identity(tmp_path, training):
    (tmp_path / "decision.json").write_text(json.dumps({"training": training}))
    with pytest.raises(ValueError, match="training identity"):
        validate_training_metadata(tmp_path)


@pytest.mark.parametrize(
    ("monitoring_mode", "expected", "error"),
    [
        ("off", {"runtime_fingerprint": "retained-runtime", "train_sha256": "train"}, None),
        ("fixed", {}, "selected checkpoint step"),
        ("off", {"runtime_fingerprint": "different-runtime"}, "frozen runtime"),
        ("off", {"train_sha256": "different-input"}, "frozen runtime"),
        ("off", {"global_batch": 16}, "frozen runtime"),
        ("off", {"seed": 715}, "frozen runtime"),
        ("off", {"head_config": {"width": 2048}}, "frozen runtime"),
    ],
)
def test_authored_identity_matches_frozen_values_and_qualification_checkpoint_policy(
    tmp_path, monitoring_mode, expected, error
):
    training = {
        "runtime_fingerprint": "retained-runtime",
        "base_identity": "retained-base",
        "train_sha256": "train",
        "validation_sha256": "validation",
        "preparation_sha256": "preparation",
        "global_batch": 8,
        "microbatch": 8,
        "padded_token_budget": 32768,
        "epochs": 1,
        "total_steps": 2,
        "seed": 714,
        "pre_training_baseline": False,
        "model_config": {"MODEL_ID": "fixture"},
        "trainer": "unsloth.DecisionTrainer",
        "encoder": "unsloth_clef",
        "attention_implementation": "sdpa",
        "head_config": {"width": 1024},
        "head_initialization_seed": 714,
        "learning_rate": 0.0001,
        "head_learning_rate": 0.0001,
        "weight_decay": 0.01,
        "warmup_ratio": 0.05,
        "checkpoint_policy": {"selection": "last"},
        "monitoring": {"mode": monitoring_mode},
    }
    (tmp_path / "decision.json").write_text(json.dumps({"training": training}))
    if error is None:
        validate_training_metadata(tmp_path, expected=expected)
    else:
        with pytest.raises(ValueError, match=error):
            validate_training_metadata(tmp_path, expected=expected)


@pytest.mark.parametrize("baseline", ["0", "1", None])
def test_the_qualifying_steps_keep_the_baseline_the_engine_was_given(baseline):
    environment = {} if baseline is None else {"DECISION_PRE_TRAINING_BASELINE": baseline}
    policy = resolve_policy(
        json.loads(qualifying(environment)["TRAINING_MONITORING"]),
        has_development=True,
        provider="modal",
    )
    # The decision engine refuses a policy whose initial check disagrees with its baseline.
    assert policy["mode"] == "off" and policy["initial"] is (baseline != "0")


def test_running_program_logs_are_readable_before_the_process_exits(tmp_path):
    session = staged(tmp_path)
    source = """import time
from training_runtime import Session
s = Session()
print('compiler starting', flush=True)
while not (s.directory / 'release').exists():
    time.sleep(0.01)
s.finish(error=RuntimeError('finished inspection'))
"""
    program = tmp_path / "program"
    program.mkdir()
    (program / "train.py").write_text(source)
    (tmp_path / "execution.json").write_text(
        json.dumps(
            {
                **session.contract,
                "files": {"train.py": fingerprint(source)},
                "manifest": {"entrypoint": "train.py"},
            }
        )
    )
    thread = threading.Thread(target=Bridge(tmp_path).run)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        log = tmp_path / "stdout.log"
        while time.monotonic() < deadline:
            if log.exists() and "compiler starting" in log.read_text():
                break
            time.sleep(0.01)
        assert thread.is_alive()
        assert "compiler starting" in log.read_text()
    finally:
        (tmp_path / "release").touch()
        thread.join(10)
    assert not thread.is_alive()


def test_reopened_runtime_keeps_the_original_compute_deadline(tmp_path):
    session = staged(tmp_path)
    session.journal.save_fact("deadline", time.monotonic() - 1)
    reopened = Session(tmp_path)
    reopened.configuration["monitoring"] = {"selection": "generation"}
    assert reopened.remaining_seconds() == 0
    assert not reopened.boundary(16, apply_parameter=None, checkpoint=None, evaluate=None)
    assert reopened.finishing and not reopened.stopped
    assert reopened.journal.fact("finishing") is True


def test_cached_runtime_observes_another_callback_finishing_before_applying_controls(tmp_path):
    cached = staged(tmp_path)
    Session(tmp_path).finish_for_budget(16)
    Bridge(tmp_path).receive([command("late-rate")])
    applied = []
    assert not cached.boundary(
        16, apply_parameter=lambda *values: applied.append(values), checkpoint=None, evaluate=None
    )
    assert applied == []
    assert cached.journal.events(0)[-1]["payload"]["state"] == "rejected"


def test_evaluation_finishing_the_run_rejects_later_controls_at_the_same_boundary(tmp_path):
    cached = staged(tmp_path)
    Bridge(tmp_path).receive([command("probe", "evaluate", {}), command("late-rate", revision=1)])
    applied = []
    assert not cached.boundary(
        16,
        apply_parameter=lambda *values: applied.append(values),
        checkpoint=None,
        evaluate=lambda: Session(tmp_path).finish_for_budget(16),
    )
    assert applied == []
    assert cached.journal.events(0)[-1]["payload"]["state"] == "rejected"
