import hashlib
import json
import os
import shutil
import time
from pathlib import Path

import torch
from transformers import TrainerCallback

from modal_shared.training_monitoring import fingerprint
from training_runtime import Session
from training_runtime.artifacts import seal, verify


def constant_rate(step):
    return 1.0


class TrainingCallback(TrainerCallback):
    def __init__(self, trainer, evaluate):
        self.trainer = trainer
        self.session = Session()
        self.forced_rate = self.session.contract.get("recovery", {}).get("forced_rate")
        self.restored = {}
        self.evaluate = evaluate
        self.saved_at = time.monotonic()

    def on_train_begin(self, args, state, control, **kwargs):
        recovery = self.session.contract.get("recovery")
        if recovery:
            directory = Path(os.environ["TRAINING_RESUME_FROM"])
            # LambdaLR excludes function bodies from state_dict; restore the retained override before comparing state.
            if self.forced_rate is not None:
                self.apply_parameter("set_learning_rate", self.forced_rate)
            for name, actual in (
                ("optimizer.pt", self.trainer.optimizer.state_dict()),
                ("scheduler.pt", self.trainer.lr_scheduler.state_dict()),
            ):
                expected = torch.load(directory / name, map_location="cpu", weights_only=False)
                if state_digest(expected) != state_digest(actual):
                    raise RuntimeError(f"Restored {name} differs from the retained checkpoint")
            if (directory / "scaler.pt").exists():
                scaler = self.trainer.accelerator.scaler
                expected = torch.load(
                    directory / "scaler.pt", map_location="cpu", weights_only=False
                )
                if scaler is None or state_digest(scaler.state_dict()) != state_digest(expected):
                    raise RuntimeError("The mixed-precision scaler was not restored")
            if state.global_step != recovery["step"]:
                raise RuntimeError("The training cursor was not restored")
            self.restored = {
                "restored_step": state.global_step,
                "optimizer_verified": True,
                "scheduler_verified": True,
                "checkpoint": recovery["manifest"],
            }
        if self.forced_rate is not None:
            self.apply_parameter("set_learning_rate", self.forced_rate)
        self.session.start()
        self.trainer.args.max_grad_norm = self.session.configuration["max_grad_norm"]
        self.trainer.args.save_only_model = False
        self.trainer.args.ignore_data_skip = False
        return control

    def on_log(self, args, state, control, logs=None, **kwargs):
        values = {key: value for key, value in (logs or {}).items() if type(value) in {float, int}}
        if values and state.max_steps > 0:
            values["total_steps"] = state.max_steps
        if values and not self.session.metrics(state.global_step, **values):
            control.should_training_stop = True
        return control

    def apply_parameter(self, operation, value):
        if operation == "set_clip_norm":
            self.trainer.args.max_grad_norm = value
        else:
            scheduler = self.trainer.lr_scheduler
            scheduler = getattr(scheduler, "scheduler", scheduler)
            if not isinstance(scheduler, torch.optim.lr_scheduler.LambdaLR):
                raise RuntimeError(
                    "This scheduler does not support an absolute learning-rate override"
                )
            self.forced_rate = value
            self.trainer.args.learning_rate = value
            scheduler.base_lrs = [value for _ in self.trainer.optimizer.param_groups]
            scheduler.lr_lambdas = [constant_rate for _ in scheduler.base_lrs]
            scheduler._last_lr = list(scheduler.base_lrs)
            for group in self.trainer.optimizer.param_groups:
                group["lr"] = value
                group["initial_lr"] = value

    def checkpoint(self, command_id):
        # The pinned Transformers implementation saves optimizer, scheduler, RNG and trainer cursor together.
        self.trainer._save_checkpoint(self.trainer.model, trial=None)
        return self.retain(self.trainer.state.global_step)

    def retain(self, step):
        directory = Path(self.trainer.args.output_dir) / f"checkpoint-{step}"
        required = {"optimizer.pt", "scheduler.pt", "trainer_state.json"}
        if not required.issubset({p.name for p in directory.iterdir()}):
            raise RuntimeError("The checkpoint is missing full optimizer recovery state")
        if not list(directory.glob("rng_state*.pth")):
            raise RuntimeError("The checkpoint is missing RNG recovery state")
        manifest = seal(directory)
        verify(directory, manifest)
        # Trainer rotation must not delete a checkpoint already advertised as recoverable.
        retained = self.session.directory / "checkpoints" / f"{step}-{fingerprint(manifest)[:16]}"
        if retained.exists():
            verify(retained, manifest)
        else:
            pending = retained.with_suffix(".pending")
            shutil.copytree(directory, pending, dirs_exist_ok=True)
            verify(pending, manifest)
            pending.rename(retained)
        receipt = {
            "path": str(retained.relative_to(self.session.directory)),
            "step": step,
            "total_steps": self.trainer.state.max_steps,
            "program": self.session.contract["identity"],
            "configuration": self.session.configuration,
            "revision": self.session.revision,
            "data": self.session.contract["data_identity"],
            "manifest": manifest,
            "resume_verified": False,
            "retention": "immutable",
        }
        receipt["forced_rate"] = self.forced_rate
        return receipt

    def on_pre_optimizer_step(self, args, state, control, **kwargs):
        if self.forced_rate is not None:
            for group in self.trainer.optimizer.param_groups:
                group["lr"] = self.forced_rate
        return control

    def on_step_end(self, args, state, control, **kwargs):
        if not self.session.boundary(
            state.global_step,
            apply_parameter=self.apply_parameter,
            checkpoint=self.checkpoint,
            evaluate=self.evaluate,
        ):
            control.should_training_stop = True
        if (
            self.session.contract.get("phase") == "recovery_qualification"
            and state.global_step > self.restored["restored_step"]
        ):
            control.should_training_stop = True
        if time.monotonic() - self.saved_at >= 300 or state.global_step == state.max_steps:
            control.should_save = True
            self.saved_at = time.monotonic()
        return control

    def on_save(self, args, state, control, **kwargs):
        self.session.journal.emit(
            "checkpoint", self.retain(state.global_step), step=state.global_step
        )
        return control

    def on_train_end(self, args, state, control, **kwargs):
        self.session.require_optimizer_step(state.global_step)
        (self.session.directory / "runtime-receipt.json").write_text(
            json.dumps(
                {
                    "optimizer_steps": state.global_step,
                    "program": self.session.contract["identity"],
                    "data": self.session.contract["data_identity"],
                    "finite_loss": True,
                    **self.restored,
                }
            )
        )
        return control


def state_digest(value):
    digest = hashlib.sha256()

    def visit(item):
        if isinstance(item, torch.Tensor):
            tensor = item.detach().cpu().contiguous()
            digest.update(str((tensor.dtype, tuple(tensor.shape))).encode())
            digest.update(tensor.reshape(-1).view(torch.uint8).numpy().tobytes())
        elif isinstance(item, dict):
            for key in sorted(item, key=str):
                digest.update(str(key).encode())
                visit(item[key])
        elif isinstance(item, (list, tuple)):
            for child in item:
                visit(child)
        else:
            digest.update(repr(item).encode())

    visit(value)
    return digest.hexdigest()
