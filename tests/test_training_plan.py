from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.test import override_settings
from rest_framework.exceptions import ValidationError

from overbae.api.serializers import (
    FinetuningCatalogTrainingTypeSerializer,
    FinetuningJobSerializer,
)
from overbae.modal.training_type import normalize_training_type, training_context_length
from overbae.services.finetuning_policy import (
    TrainingPlanError,
    default_epochs,
    derive_training_plan,
    estimated_training_context_length,
    qlora_learning_rate,
    should_pack,
)
from overbae.services.finetuning_runner import ModalRunner
from overbae.services.recommendation.hyperparams import compute_hyperparams

pytestmark = pytest.mark.covers("plans")


def _plan(**overrides):
    kwargs = dict(
        hyperparameters={},
        num_train_examples=500,
        dataset_stats={"max_token_length": 500},
        params_b=8.0,
        model_max_context=40960,
        model_min_batch=1,
        model_max_batch=8,
        gpu_type="H100",
        gpu_count=1,
    )
    kwargs.update(overrides)
    return derive_training_plan(**kwargs)


def test_dense_baselabs_lora_uses_the_measured_gpu():
    runner = ModalRunner()
    job = SimpleNamespace(
        base_model="baselabs/joey-1", hyperparameters={"training_type": {"type": "Lora"}}
    )

    def gpu(model_id: str) -> tuple[str, int]:
        job.base_model = model_id
        return runner._select_training_gpu(job, context_length=4096)

    assert gpu("baselabs/joey-1") == ("H100", 1)
    assert gpu("baselabs/groundhog-1") == ("H100", 1)
    assert gpu("baselabs/mammoth-1") == ("H200", 1)
    assert gpu("baselabs/bison-1") == ("H200", 1)


def test_context_gpu_comes_from_the_model():
    runner = ModalRunner()

    def gpu(model_id: str, context: int, kind: str = "Lora") -> tuple[str, int]:
        job = SimpleNamespace(
            base_model=model_id,
            hyperparameters={"training_type": {"type": kind}},
        )
        return runner._select_training_gpu(job, context_length=context)

    assert gpu("Qwen/Qwen3.5-0.8B", 262144) == ("H100", 1)
    assert gpu("nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-BF16", 8192) == ("H100", 1)
    assert gpu("nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-BF16", 16384) == ("H200", 1)
    assert gpu("nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-BF16", 65536, "Full") == ("H100", 1)
    assert gpu("google/gemma-4-31B-it", 8192) == ("H100", 1)
    assert gpu("google/gemma-4-31B-it", 65536, "Full") == ("H200", 1)
    assert gpu("grafanalabs/gavel-1-flash", 8192) == ("H100", 1)
    assert gpu("grafanalabs/gavel-1-flash", 32768) == ("H100", 1)
    assert gpu("grafanalabs/gavel-1-nano", 16384) == ("H200", 1)
    assert gpu("Nanbeige/Nanbeige4.3-3B", 16384) == ("H200", 1)
    assert gpu("JetBrains/Mellum2.1-12B-A2.5B-Instruct", 16384) == ("H100", 1)


def test_dataset_length_selects_the_context_gpu():
    """A dataset's longest row snaps to a context bucket, and that bucket picks the GPU."""
    catalog = json.loads(Path("overbae/modal/models.json").read_text())
    runner = ModalRunner()

    def gpu_for_rows(model_id: str, tokens: int, kind: str = "Lora") -> tuple[int, tuple[str, int]]:
        entry = runner.model_config(model_id)
        wire = "lora" if kind == "Lora" else "full"
        context = estimated_training_context_length(
            tokens, model_max=training_context_length(entry, wire)
        )
        job = SimpleNamespace(
            base_model=model_id,
            hyperparameters={"training_type": {"type": kind}, "context_length": context},
        )
        return context, runner._select_training_gpu(job, context_length=context)

    assert gpu_for_rows("Nanbeige/Nanbeige4.3-3B", 7_000) == (8192, ("H100", 1))
    assert gpu_for_rows("Nanbeige/Nanbeige4.3-3B", 15_000) == (16384, ("H200", 1))
    assert gpu_for_rows("grafanalabs/gavel-1-nano", 7_000) == (8192, ("H100", 1))
    assert gpu_for_rows("grafanalabs/gavel-1-nano", 15_000) == (16384, ("H200", 1))

    for entry in catalog["models"]:
        assert "context_gpus" not in entry["finetuning"]
        rendered = FinetuningCatalogTrainingTypeSerializer(
            entry["finetuning"]["training_type"]
        ).data
        assert set(rendered) == {"lora", "full"}
        public = normalize_training_type(entry["finetuning"]["training_type"])
        for kind, wire in (("lora", "Lora"), ("full", "Full")):
            block = entry["finetuning"]["training_type"][kind]
            assert "context_gpus" not in public[kind]
            if not block.get("enabled"):
                assert "context_gpus" not in block
                continue
            bands = block["context_gpus"]
            assert bands and [band["max_context_length"] for band in bands] == sorted(
                band["max_context_length"] for band in bands
            )
            if entry.get("disabled"):
                continue
            context, selected = gpu_for_rows(entry["id"], 100, wire)
            assert selected[0] in {"H100", "H200"} and selected[1] >= 1
            assert context <= bands[-1]["max_context_length"]


def test_gpt_oss_lora_records_4bit():
    plan = _plan(model_id="openai/gpt-oss-20b", params_b=21.0)
    assert ModalRunner._training_env(plan, "openai/gpt-oss-20b")["LOAD_IN_4BIT"] == "1"


def test_modal_plan_uses_its_catalog_bounds_for_shared_model_id():
    config = ModalRunner.model_config("Qwen/Qwen3.5-2B")
    assert config["backend"] == "modal"
    plan = _plan(
        hyperparameters={"batch_size": 1},
        model_min_batch=config["finetuning"]["min_batch_size"],
        model_max_batch=config["finetuning"]["max_batch_size"],
    )
    assert plan.batch_size == 1


class TestGapFill:
    """Missing keys are derived from the dataset, never fabricated constants."""

    def test_epochs_from_dataset_size(self):
        plan = _plan(hyperparameters={}, num_train_examples=49)
        assert plan.n_epochs == default_epochs(49)
        assert any("n_epochs" in n for n in plan.notes)

    def test_lr_from_qlora_heuristic(self):
        plan = _plan(params_b=27.0, num_train_examples=500)
        assert plan.learning_rate == qlora_learning_rate(27.0, 500, use_lora=True)

    def test_lora_defaults_scale_with_dataset(self):
        small = _plan(num_train_examples=500)
        large = _plan(num_train_examples=5000)
        assert small.lora_r == 16 and small.lora_dropout == 0.05
        assert large.lora_r == 32 and large.lora_dropout == 0.0
        assert small.lora_alpha == small.lora_r * 2


class TestExplicitValuesWin:
    def test_native_effective_batch_uses_length_budget_instead_of_chat_batch_ceiling(self):
        plan = _plan(
            hyperparameters={
                "objective": "decision_cross_entropy",
                "batch_size": 128,
                "context_length": 32768,
            },
            num_train_examples=1_164_217,
            params_b=4,
            hidden_size=2560,
            model_max_batch=16,
        )
        assert plan.batch_size == 128
        assert plan.per_device_batch * plan.grad_accum == 128
        assert plan.per_device_batch == 64
        assert plan.token_budget == 32768
        env = ModalRunner._training_env(plan, "Qwen/Qwen3.5-4B")
        assert env["PADDED_TOKEN_BUDGET"] == "32768"

    @pytest.mark.parametrize("enabled", [True, False])
    def test_native_baseline_choice_reaches_worker_environment(self, enabled):
        plan = _plan(
            hyperparameters={
                "objective": "decision_cross_entropy",
                "pre_training_baseline": enabled,
            }
        )
        assert ModalRunner._training_env(plan, "Qwen/Qwen3.5-4B")[
            "DECISION_PRE_TRAINING_BASELINE"
        ] == ("1" if enabled else "0")

    def test_experiment_seed_reaches_worker_environment(self):
        plan = _plan(hyperparameters={"seed": 73491})
        assert ModalRunner._training_env(plan, "Qwen/Qwen3-8B")["SEED"] == "73491"

    def test_user_hyperparameters_pass_through_verbatim(self):
        plan = _plan(
            hyperparameters={
                "n_epochs": 5,
                "batch_size": 4,
                "learning_rate": 3e-5,
                "warmup_ratio": 0.1,
                "weight_decay": 0.02,
                "training_type": {
                    "type": "Lora",
                    "lora_r": 8,
                    "lora_alpha": 16,
                    "lora_dropout": 0.0,
                    "lora_trainable_modules": "q_proj,v_proj",
                },
            }
        )
        assert plan.n_epochs == 5
        assert plan.batch_size == 4
        assert plan.learning_rate == 3e-5
        assert plan.warmup_ratio == 0.1
        assert plan.weight_decay == 0.02
        assert (plan.lora_r, plan.lora_alpha, plan.lora_dropout) == (8, 16, 0.0)
        assert plan.lora_target_modules == "q_proj,v_proj"

    def test_lora_rank_must_be_a_serving_step(self):
        with pytest.raises(TrainingPlanError, match="lora_r must be one of"):
            _plan(hyperparameters={"training_type": {"type": "Lora", "lora_r": 4}})
        high = _plan(hyperparameters={"training_type": {"type": "Lora", "lora_r": 512}})
        assert high.lora_r == 512
        assert high.lora_alpha == 1024
        with pytest.raises(TrainingPlanError, match="twice lora_r"):
            _plan(hyperparameters={"training_type": {"type": "Lora", "lora_r": 8, "lora_alpha": 8}})
        full = _plan(hyperparameters={"training_type": {"type": "Full", "lora_r": 4}})
        assert full.lora_r == 4
        serializer = FinetuningJobSerializer()
        with pytest.raises(ValidationError, match="twice lora_r"):
            serializer.validate_hyperparameters(
                {"training_type": {"type": "Lora", "lora_r": 16, "lora_alpha": 16}}
            )
        with pytest.raises(ValidationError, match="lora_r must be one of"):
            serializer.validate_hyperparameters({"training_type": {"type": "Lora", "lora_r": 12}})
        accepted = serializer.validate_hyperparameters(
            {"training_type": {"type": "Lora", "lora_r": 32}}
        )
        assert accepted["training_type"]["lora_r"] == 32

    @override_settings(FINETUNING_BACKEND="modal")
    def test_recommender_output_is_reproduced_exactly(self):
        entry = {
            "total_params_b": 8.0,
            "context_length_sft": 40960,
            "min_batch_size": 1,
            "max_batch_size": 8,
        }
        reco = compute_hyperparams(500, model_entry=entry, max_row_tokens=11051)
        plan = _plan(
            hyperparameters=reco,
            num_train_examples=500,
            dataset_stats={"max_token_length": 11051},
        )
        assert plan.n_epochs == reco["n_epochs"]
        assert plan.batch_size == reco["batch_size"]
        assert plan.learning_rate == reco["learning_rate"]
        assert plan.warmup_ratio == reco["warmup_ratio"]
        assert plan.context_length == reco["context_length"]
        tt = reco["training_type"]
        assert plan.lora_r == tt["lora_r"]
        assert plan.lora_alpha == tt["lora_alpha"]
        assert plan.lora_dropout == tt["lora_dropout"]
        assert plan.lora_target_modules == tt["lora_trainable_modules"]


class TestClampsAndBatchMath:
    def test_explicit_batch_above_model_max_is_rejected(self):
        with pytest.raises(TrainingPlanError, match="batch_size"):
            _plan(hyperparameters={"batch_size": 64}, model_max_batch=8)

    def test_batch_never_exceeds_corpus(self):
        with pytest.raises(TrainingPlanError, match="batch_size"):
            _plan(hyperparameters={"batch_size": 8}, num_train_examples=3)

    def test_grad_accum_ignores_gpu_count(self):
        # Training is single-process model-parallel (device_map="auto"), so gpu_count
        # must not divide the effective batch.
        plan = _plan(hyperparameters={"batch_size": 8}, gpu_count=2, params_b=70.0)
        assert plan.per_device_batch == 1
        assert plan.grad_accum == 8
        assert plan.per_device_batch * plan.grad_accum == plan.batch_size


class TestContext:
    def test_context_snapped_from_dataset(self):
        plan = _plan(dataset_stats={"max_token_length": 11051})
        assert plan.context_length == 16384

    def test_requested_context_honoured(self):
        plan = _plan(hyperparameters={"context_length": 32768})
        assert plan.context_length == 32768


class TestGuardrails:
    def test_zero_examples_raises(self):
        with pytest.raises(TrainingPlanError):
            _plan(num_train_examples=0)

    def test_unknown_training_type_raises(self):
        with pytest.raises(TrainingPlanError, match="training_type"):
            _plan(hyperparameters={"training_type": {"type": "Dpo"}})

    def test_rows_over_model_max_raise_instead_of_truncating(self):
        with pytest.raises(TrainingPlanError, match="truncated"):
            _plan(dataset_stats={"max_token_length": 40961}, model_max_context=40960)

    def test_weights_over_vram_raise(self):
        # Even QLoRA (~0.5 B/param) can't fit 200B on 1×H100 (≈100 GB > 68 GB).
        with pytest.raises(TrainingPlanError, match="cannot fit"):
            _plan(params_b=200.0, gpu_type="H100", gpu_count=1)

    def test_70b_qlora_on_one_h100_passes(self):
        # QLoRA path: bf16 140 GB won't fit 1×H100, but 4-bit ≈35 GB does.
        plan = _plan(params_b=70.0, gpu_count=1)
        assert plan.context_length > 0
        assert any("QLoRA" in n for n in plan.notes)


class TestFullFinetuning:
    def test_full_plan_uses_full_ft_lr_heuristic(self):
        plan = _plan(hyperparameters={"training_type": {"type": "Full"}}, params_b=8.0)
        assert plan.training_type == "Full"
        assert plan.learning_rate == qlora_learning_rate(8.0, 500, use_lora=False)

    def test_full_batch_ceiling_is_halved(self):
        lora = _plan(num_train_examples=5000, model_max_batch=8)
        full = _plan(
            hyperparameters={"training_type": {"type": "Full"}},
            num_train_examples=5000,
            model_max_batch=8,
        )
        assert lora.batch_size == 8
        assert full.batch_size == 4

    def test_full_memory_guardrail_is_stricter(self):
        # 32B full FT ≈ 192 GB > 0.85 × 80 GB — must refuse the LoRA GPU pairing.
        with pytest.raises(TrainingPlanError, match="cannot fit"):
            _plan(
                hyperparameters={"training_type": {"type": "Full"}},
                params_b=32.0,
                gpu_type="H100",
                gpu_count=1,
            )
        plan = _plan(
            hyperparameters={"training_type": {"type": "Full"}},
            params_b=32.0,
            gpu_type="H100",
            gpu_count=4,
        )
        assert plan.training_type == "Full"

    def test_default_plan_stays_lora(self):
        assert _plan().training_type == "Lora"


class TestPacking:
    def test_no_pack_small_dataset(self):
        assert not should_pack(200, avg_row_tokens=300, context_length=4096)

    def test_no_pack_long_rows(self):
        assert not should_pack(5000, avg_row_tokens=3000, context_length=4096)

    def test_plan_derives_packing_from_stats(self):
        packed = _plan(
            num_train_examples=5000,
            dataset_stats={
                "max_token_length": 900,
                "avg_input_chars": 600,
                "avg_output_chars": 300,
            },
        )
        unpacked = _plan(
            num_train_examples=50,
            dataset_stats={
                "max_token_length": 900,
                "avg_input_chars": 600,
                "avg_output_chars": 300,
            },
        )
        assert packed.packing is False
        assert any("does not isolate" in n for n in packed.notes)
        assert unpacked.packing is False

    def test_native_decisions_keep_independent_sequence_boundaries(self):
        plan = _plan(
            hyperparameters={"objective": "decision_cross_entropy", "packing": False},
            num_train_examples=5000,
            dataset_stats={
                "max_token_length": 900,
                "avg_input_chars": 600,
                "avg_output_chars": 300,
            },
        )
        assert plan.packing is False

    def test_gemma4_never_packs(self):
        # flex_attention + GC-off OOMs when packing fills steps to MAX_LENGTH.
        plan = _plan(
            num_train_examples=5000,
            dataset_stats={
                "max_token_length": 900,
                "avg_input_chars": 600,
                "avg_output_chars": 300,
            },
            model_id="google/gemma-4-12B-it",
        )
        assert plan.packing is False
        assert any("packing disabled" in n for n in plan.notes)

    def test_muse_never_packs(self):
        plan = _plan(
            num_train_examples=5000,
            dataset_stats={
                "max_token_length": 900,
                "avg_input_chars": 600,
                "avg_output_chars": 300,
            },
            model_id="meta-models/Muse-Glimmer-1.5-30B",
        )
        assert plan.packing is False
        assert any("packing disabled" in n for n in plan.notes)

    def test_nemotron35_never_packs(self):
        plan = _plan(
            num_train_examples=5000,
            dataset_stats={
                "max_token_length": 900,
                "avg_input_chars": 600,
                "avg_output_chars": 300,
            },
            model_id="nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B",
        )
        assert plan.packing is False
        assert any("packing disabled" in n for n in plan.notes)

    def test_gemma4_moe_rejects_requested_nonzero_dropout(self):
        with pytest.raises(TrainingPlanError, match="lora_dropout"):
            _plan(
                hyperparameters={"training_type": {"type": "Lora", "lora_dropout": 0.05}},
                params_b=25.2,
                model_id="google/gemma-4-26B-A4B-it",
            )
