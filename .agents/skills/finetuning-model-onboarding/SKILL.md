---
name: finetuning-model-onboarding
description: Rules for adding a new model or model family to the finetuning pipeline, or changing finetuning behavior for an existing one — engine-agnostic customization via family hooks instead of if/else in the shared script, TRL-compatible chat templates ({% generation %} / pretok_trl), H100-before-H200 GPU probing, populating real_max_context_length/validated_context_length in models.json, setting finetuning cost/pricing, and measuring dedicated inference (thinking off, vLLM vs SGLang, MTP/DFlash, GPU tokens/s). Use when onboarding a model to Modal+Unsloth finetuning, adding a ModelFamily, pretok_trl falls back with a training-compatible chat template error, a model fails on its assigned GPU/context length, pricing a new model's training cost, choosing a dedicated serving engine, or retiring a catalog row from finetuning and inference because a successor in a similar size range scores higher. When the ask is to add a model and test fine-tuning plus serverless and dedicated inference, the proof is the running Docker Compose API (and MCP on that API when that is the user path). An experiment patch counts only after it is in platform code and that Docker run uses it.
---

# Finetuning model onboarding

All finetuning runs on Modal with Unsloth (`overbae/services/sft_assets/engine_unsloth.py`). Every chat model and family goes through the same engine — the rules below exist to keep it that way. Clef, D3 and D1 run `sft_assets/decision_engine.py`. Kev runs `sft_assets/kev_engine.py`. Base Labs runs `sft_assets/qev_engine.py`. Gavel runs `sft_assets/gavel_engine.py`.

## 1. Never branch on model/family in the shared script

`engine_unsloth.py` and `overbae/services/finetuning_runner.py`/`finetuning_policy.py` are shared by every model. If a new model needs different behavior:

- Do **not** add `if model_id == "..."` or `if family == "..."` branches to the engine, runner, or policy.
- Do add/extend a family hooks module under `overbae/services/sft_assets/families/<family>.py`, subclassing `DefaultHooks` (`families/__init__.py`) and overriding only the hook methods you need (`env_overrides`, `load_kwargs`, `post_load`, `device_map`, `sft_config_overrides`, `peft_lora_dropout`, `peft_gradient_checkpointing`, `peft_kwargs`, `fast_model_cls`). Export a single `hooks = XxxHooks()`.
- Register the family in `modal_shared/modelfam/families.py` as a `FamilySpec` (patterns, images, `hooks_module="families.<family>"`), then add it to the ordered `_FAMILIES` tuple in `modal_shared/modelfam/registry.py` — **specific patterns before general ones** (e.g. `qwen38`, `qwen35` and `qwen3_coder` before `qwen_mm` before `qwen`).
- The engine calls hooks uniformly (`load_hooks(_spec.hooks_module)` then `_hooks.<method>(...)`) — it never knows which family it's running. That's the contract to preserve.

Reference existing hooks files for scale: `llama.py` (`hooks = DefaultHooks()`) up to `gpt_oss.py` (monkeypatches + adapter base-model swap) — match the size of the override to the size of the actual quirk, don't build more than the model needs.

## 2. Chat template must be training-compatible (pretok Path A)

Unsloth labels come from `overbae/services/sft_assets/pretok.py`. Path A is TRL `get_training_chat_template` + `return_assistant_tokens_mask`. That only works if the live tokenizer template already has `{% generation %}` / `{% endgeneration %}` markers, or TRL can exact-match it to a bundled original, or we swap in a hand-patched twin.

If the log shows:

```
diag: pretok_trl unsupported (ValueError('The chat template is not training-compatible (missing prefix-preservation or `{% generation %}` markers) and patching is not supported for this template. ...')); using multi_header fallback
```

the job may still train, but assistant-only masks are the weaker Path B. **Onboarding is not done until Path A succeeds**: `pretok_row` returns `path` `trl_training_template` or `native_generation_markers`, not `multi_header_fallback`. A missing `pretok_trl unsupported` line is not proof: when TRL's helper is unavailable the fallback is silent, and preprocessing does not keep the path.

How to check (tokenizer issue — LoRA is enough; skip a second Full run):

1. Probe the catalog **`hf_model_id`**, not the catalog `id`. Unsloth repos often ship a different `chat_template.jinja` than the upstream id; TRL and our patches match the live string after `from_pretrained`.
1. Tiny Modal LoRA (`MAX_STEPS=2`, short `MAX_LENGTH`) is enough. Pretok runs in CPU preparation, so read `preparations/<id>/preprocess_stdout.log` on the SFT volume for `pretok_trl unsupported`, and confirm Path A by calling `pretok_row` on a sample conversation in the training image and reading its `path`.
1. One size is not enough when Unsloth templates differ inside a family (Gemma 4 E2B vs 12B, Qwen3-0.6B vs 8B, Qwen3.5-0.8B vs 4B). Hash the Hub template for each `hf_model_id` you enable.

How to fix — do **not** branch in `engine_unsloth.py` / `pretok.py`:

1. Save the **live** Hub template as a base jinja under `overbae/services/sft_assets/` (existing dirs: `llama_templates/`, `qwen_templates/`, `gemma_templates/`, …).
1. Copy it to `*_training.jinja` and wrap only assistant-generated spans in `{% generation %}` / `{% endgeneration %}`. `{% generation %}` is a real Jinja block: it cannot open inside `{% if %}` and close after `{% endif %}`, and `{% if %}`/`{% else %}`/`{% endif %}` must sit wholly inside or wholly outside it. The training file must render **byte-identical** text to the base; markers are invisible in the rendered string. Qwen3's twins omit the empty `<think>` block the base inserts on a final assistant turn: that block is not prefix-preserving, and serving keeps thinking off. Compile every twin (see `test_every_training_template_compiles`).
1. Register `(base, training)` in `KNOWN_TEMPLATE_PATCHES` in `overbae/services/sft_assets/training_chat_template.py`. `pretok.py` calls `patch_known_training_template` — that is the only dispatch table.
1. Add a pair assertion in `tests/test_sft_training_chat_template.py` (or rely on `test_every_patch_pair_exists_and_training_has_markers`).
1. `sft_assets` is baked into the train image (`add_local_dir`). A pretok/jinja change does nothing until `modal deploy` of `overbae/modal/modal_sft_worker.py`. Re-run the LoRA probe after deploy.

## 3. If a model fails on its assigned environment, re-derive the GPU, don't patch around it

GPU selection for training reads `training_type.lora.context_gpus` or `training_type.full.context_gpus`: the first band whose `max_context_length` covers the requested context supplies `gpu_type` and `gpu_count`. A request past every band uses the last band. `clamp_training_gpus` still applies. `_GPU_TABLE` / `_GPU_TABLE_FULL` are the fallback when that training type has no bands. A Gemma 4 run the table puts on more than one GPU moves to 1×H200, because Unsloth's `device_map="balanced"` multi-GPU split is broken for it.

If a new model OOMs or errors on its assigned GPU:

1. Check whether the failure is architectural (needs a real device_map/env override → family hook, §1) or capacity (needs a different GPU/context ceiling → §4).
1. If it's a one-off model/family quirk, add a clamp or override scoped to that family only (see the Gemma4 precedent), not a new general rule in the shared table.
1. Re-run the context-length probe (§4) rather than guessing a new ceiling.

## 4. Deriving `real_max_context_length` and `validated_context_length`

For every new model, before it's usable for finetuning:

1. **Find the real max context length.** This is the HF `max_position_embeddings` (no RoPE/YaRN scaling) — it goes in `finetuning.context_length` in `models.json`, distinct from the top-level `context_length` (published inference window, which may be YaRN-extended). A decision runtime that rejects a shorter window records that window. Gavel Flash raises past 32,768.
1. **Probe each enabled training type (`full`, `lora`) independently.** Run tiny real Modal jobs (`MAX_STEPS=2`) at increasing `MAX_LENGTH` and read `vram_peak_gb` from the run's metrics records to find the largest context that trains without OOM. The repo has no calibration script for this sweep.
1. **Try H100 first, then H200.** `TRAINING_GPU_VRAM_GB = {"H100": 80.0, "H200": 141.0}` (`finetuning_policy.py`) — H100 has less VRAM, so it's the cheaper GPU and must be tried first. Move a longer context to H200 only after a step finishes there.
1. **Record the GPU with the length** on that training type, `training_type.<full|lora>.context_gpus`: bands of `max_context_length`, `gpu_type`, and `gpu_count`, ascending. A band stops at the longest context a step finished on that GPU. Put the bands only on a training type that is enabled. There is no global context cutoff.
1. **Record the result per training type** in `models.json` under `finetuning.training_type.<full|lora>`:
   - `context_length`: the largest context that trained successfully (equal to `finetuning.context_length` if the full ceiling was reached, lower otherwise).
   - `validated_context_length: true` once probed — this flag means "this number came from an actual training run on H100/H200," not an assumption.
1. Set `finetuning.real_max_context_length` to the longest context training can use: the native position length, or the long-context stage when the release continued training there. It is the ceiling to probe toward, not the longest run that has succeeded here, and not the inference window. Leave out YaRN that is only applied at inference, a sampling context longer than the training context, and a position table larger than the context the model was trained at. Keep every `training_type.*.context_length <= real_max_context_length`.

`tests/test_modelfam.py::test_modal_real_max_context_length` enforces this shape for every `backend: "modal"` entry — run it before considering onboarding done.

## 5. Everything model-specific goes in `models.json`

Model configuration — context lengths, batch sizes, training type enablement, GPU/VRAM-relevant architecture fields (`hidden_size`, `num_attn_layers`, `num_kv_heads`, `head_dim`, `fp8_supported`), pricing, disabled state — belongs in `overbae/modal/models.json`, not scattered across Python as constants or conditionals. The file's own `"comment"` field documents each field; read it before adding a new one. If a field doesn't exist yet and is genuinely per-model data (not behavior), add it to the schema there rather than hardcoding it in a script.

## 6. Cost: usually nothing to add, one marketing floor to set

Actual training cost is **computed, not stored per model** — `overbae/services/finetuning_pricing.py` derives it from fields already in `models.json`:

- Modal (the only backend settings allow): `estimate_training_cost()` picks GPU count from `_GPU_COUNT_TIERS` keyed on `total_params_b`, estimates duration from FLOPs (`6·N·D` full / `4·N·D` LoRA at 35% assumed MFU) plus a fixed 10-minute overhead, and bills GPU count × seconds × `_MODAL_H100_USD_PER_SECOND`.

So as long as the new model's `total_params_b` is set correctly in `models.json`, cost estimation works automatically — don't add a new pricing branch or per-model rate to `finetuning_pricing.py`. It returns `None` for an unpriced backend and for zero trained tokens.

The one thing to add by hand is the **"from" price**: `models.json`'s `pricing.train_from_usd` (paired with `pricing.run_from_usd_per_1m_output` — `model_library.py`'s `_pricing()` drops the whole block from the API response unless both are set). This is a display-only number for the model library UI, not read by the cost estimator. It is at cost, with no markup: set it from `estimate_training_cost()` for a small representative LoRA run on the new model, to two decimals, consistent with similarly-sized peer models already in the catalog (e.g. dense ~1-4B models sit around `0.30–0.43`, larger dense/MoE tiers `0.61–1.52`, frontier-scale `2.73–3.04`).

## 7. New `ModelFamily` needs a frontend icon

If the family has no existing icon mapping, it falls through to a generic simpleicons/placeholder fallback (see `model-provider.ts`'s `SIMPLEICONS_SLUG_FIXES`, and `model-provider-chip.tsx`'s `ProviderLogo` fallback chain). To add one:

1. Add a `ProviderId` variant and `PROVIDER_BY_SLUG` entry in `frontend/src/components/model-provider.ts` (or a `PROVIDER_ALIASES` entry if it should map onto an existing provider, e.g. `metallama` → `meta`).
1. If a dedicated icon should render (not the CDN fallback), import the `@lobehub/icons` component and add it to `PROVIDER_ICONS` in `frontend/src/components/model-provider-chip.tsx`.
1. Extend `inferProviderFromModelId()` if the model id doesn't carry an explicit provider prefix.

## 8. Dedicated inference is part of onboarding

A catalog row that only trains is unfinished. Serving is measured on Modal `--env overmind-dev`. Independent GPU jobs run at the same time.

1. **Thinking has to turn off.** `is_always_on_thinking_template` must be false for the live `hf_model_id` chat template. Then one completion with `chat_template_kwargs.enable_thinking=false` (dedicated serving sets this on every request). `content` has to be the answer. An open `<think>`, or an empty `content` whose answer sits only in `reasoning_content`, is the failure that retired LFM2.5-2.6B. A new checkpoint with that template stays `disabled` and is not trained.
1. **Engine.** First boot the pinned dedicated vLLM image and the pinned SGLang image on L4. If both refuse the architecture, try the vendor image and record which image actually loaded. A new serve stack is a new image key (`modal_shared/stacks.py`), not a pin edit on an existing key. Record the winner on the catalog row as `inference.dedicated_engine` and `inference.serverless_engine`. Omit a key to use the family `serve_image`. `engine_for` and `serverless_engine` read that row, then the family. Do not add the id to a Python set.
1. **Speculative decoding.** Native MTP only when the checkpoint config has the MTP head (`mtp_for`). DFlash or DFlash2 only when a draft repo exists (`draft_for`). EAGLE with no draft is a refusal. No draft means the server stays on the base.
1. **GPUs.** After one engine loads, repeat on every dedicated GPU that fits: L4, L40S, A100-80GB, H100, H200. Record tokens/s. A missing cell in `serving_benchmarks.json` stays unmeasured in the Console.
1. **Order.** Catalog row first. Then a `MAX_STEPS=2` LoRA through Docker Compose (the Training API, not a side Modal app), which also checks pretok Path A. Then serverless completions of the base and of that adapter. Then dedicated speed on that same adapter (`lora_bf16`, and `merged_fp8` only when `fp8_supported` is true), including H100 when the weights fit in 80 GB. A longer training run can overlap the serving sweep. Context-length probes still follow §4 and are what flips `validated_context_length`. A Modal experiment can find the shape. It does not replace this Docker run (§10).

## 9. A pinned image that cannot load the model gets a new image, not a pin edit

`modal_shared/stacks.py` pins are immutable. When the current Unsloth, vLLM, or SGLang pin cannot load the architecture (missing `model_type`, transformers cap, parser, kernel), add a new stack key, a new `Image`, a canary for a train stack, and point only that family at it. Do not change the pip or docker pin on a key other families already use.

Boot the existing pinned vLLM image and the existing pinned SGLang image once, on the smallest GPU that could hold the weights, and record the refusal. The image that actually loads is a new key. Pin a digest or an immutable tag, not a floating tag such as `:qwen4`. A checkpoint whose weight bytes are already larger than a GPU's VRAM is not a probe target on that GPU: record the comparison and start at the first tier that can hold the weights.

## 10. Prove the row through Docker, on Modal dev

`modal run --env overmind-dev` finds a working shape: a weight fetch, a context sweep, an engine or LoRA experiment. Independent jobs may run at the same time. Context sweeps stay on one GPU so a larger length starts only after the shorter one finishes a step. That run is not the test the user asked for.

When the ask is to add a model and test fine-tuning, serverless inference, and dedicated inference, drive all three through the Docker Compose stack that is already running. Do not start a second API. Create the short LoRA with the Training API, then a serverless completion and a dedicated completion of that same adapter, the way an end user calls the API. Both servings must load the LoRA. A completion that only hits the base model does not count. Serverless applies the adapter with `/load_lora_adapter` and `lora_path`. Dedicated folds that adapter at boot. `enable_thinking=false` (or the family's off switch) has to come back in `content`.

MCP is the same Compose API. When the user path is MCP, call the catalog tool on that API and read the job or completion back through `get_job`. A unit test or a script that never hits the running API does not count.

A fix that exists only under `experiments/` is not on the platform. Copy it into the family hook, the worker, the image, or the catalog, redeploy the Modal app the Compose worker calls, and run the Docker path again. The Docker run is what shows a patch never left the experiment.

Write the context that finished a step into `training_type.lora.context_length` and set `validated_context_length` only then. The step counts when `num_tokens` is that length. Setting `max_seq_length` on a short row does not. A 131,072-token step that OOMs leaves the last finished length in place. Write measured tokens/s into `serving_benchmarks.json` for every GPU that actually served. Leave an unmeasured GPU out.

A new SGLang image can 403 `/load_lora_adapter` until the server and the caller share `SGLANG_ADMIN_API_KEY`. Generate that key in the process and send it as a bearer token. Do not put it on the command line. The request still has to set `lora_path` or the server answers from the base.

## 11. Copy the base checkpoint to staging and prod after dev is done

Each Modal environment has its own weights volume. A snapshot on `overmind-dev` is not visible to staging or prod, and an unused one leaves dev after 14 days. Dev is where the proof runs, including the base download. Once finetuning, serverless inference, and dedicated inference all work end to end for that row, call `fetch_base_model` on `overmind-register` for the same `hf_model_id` in `overmind-staging` and `overmind-prod`. That function is the only writer, and it also pulls the draft when the row has one. Do this after the proof, not during it. A row that is still `disabled`, or whose adapter completion did not select the LoRA, does not get a staging or prod download.

## 12. Retiring a model

A row leaves finetuning, serverless inference, and dedicated inference together by deleting it from `models.json`. Do not leave it `disabled`. `disabled` is for a row that stays in the catalog but cannot be offered yet, such as a checkpoint whose thinking cannot be turned off.

Retire a row when a newer model in a similar parameter range already scores higher on shared benchmark percentiles, and the older size is not worth keeping. A family with no in-family successor stays (Llama stays, even where a smaller Qwen scores higher). A near-tie on a short overlap stays (`Qwen3-0.6B`). A different serving shape stays (a MoE whose active-parameter cost is the point of the row).

Current successor removals: every Qwen 2.5 row, Qwen 3 except `Qwen3-0.6B`, `Qwen3-Coder-30B-A3B-Instruct`, and `Qwen3.5-27B` (successor `Qwen3.6-27B`). Each had a newer model in a similar size range with stronger benchmarks. Also removed because neither training kind was enabled: `LFM2.5-2.6B`, `LFM2.5-24B-A2B`, `LFM2.5-8B-A1B`, `Qwen3.6-35B-A3B`, `kev-27b`, and `d1-omni-600M`.

A missing catalog row is not unused family code. `qwen3_coder` still resolves serving (tool parser, DFlash draft, dedicated engine) for that retired id. `phi4` and `olmo` stay as training-family hooks and templates; they are not offered until a model completes this onboarding, including the context probe and the serving bake-off. Do not add a catalog row to make the family "used".

## Checklist for onboarding a new model

- [ ] Family resolves correctly (`modal_shared/modelfam/registry.py` pattern order) — add a `FamilySpec` only if genuinely new, otherwise reuse
- [ ] Family quirks live in a hooks module, not in `engine_unsloth.py`/`finetuning_runner.py`/`finetuning_policy.py`
- [ ] Chat template is pretok Path A on the **`hf_model_id` tokenizer** (`pretok_row` returns `path` `trl_training_template` or `native_generation_markers`). If TRL cannot auto-patch, add a byte-identical `{% generation %}` twin and register it in `training_chat_template.py` `KNOWN_TEMPLATE_PATCHES`; LoRA-only is enough to verify. Redeploy the SFT worker after jinja/pretok edits. Decision trainers that encode with their own prompt (Gavel) skip this.
- [ ] `finetuning.context_length` set to the real HF max position embeddings, or the shorter window the decision runtime enforces
- [ ] Context probed per training type, H100 before H200, with real Modal runs
- [ ] `training_type.{full,lora}.context_length` + `validated_context_length` set from actual probe results
- [ ] `real_max_context_length` set to the release window training should reach, at or above each probed `training_type` context
- [ ] `tests/test_modelfam.py` passes, including `test_modal_real_max_context_length`
- [ ] `total_params_b` set correctly (drives auto-computed training cost — no manual rate needed)
- [ ] `pricing.train_from_usd` + `pricing.run_from_usd_per_1m_output` set for the model library display
- [ ] Frontend icon mapped if the family is new
- [ ] Benchmark artifact (`overbae/services/benchmarks/data/benchmark_results.json`) refreshed by a maintainer once the model is in `models.json`, so its benchmark results feed model recommendations; the sync runs outside this repo
- [ ] Thinking can be disabled: template gate plus one live completion whose `content` is the answer with `enable_thinking=false`
- [ ] Dedicated engine chosen from a pinned-image bake-off (vLLM, SGLang, then a vendor image only if both refuse). `inference.dedicated_engine` and `inference.serverless_engine` match the measured winners
- [ ] Speculative decoding recorded: native MTP, DFlash, or DFlash2 when a head or draft exists; otherwise left off
- [ ] `overbae/modal/serving_benchmarks.json` has a row per eligible GPU and serving shape (`lora_bf16`, `merged_fp8`, and `decision` where that contract exists), including H100 when the model fits in 80 GB. Leave a GPU out and the Console shows that speed as unmeasured. Nothing benches from the API process
- [ ] Existing pinned vLLM and SGLang images were booted when the architecture might already load. A miss is a new stack key and a new image, digest-pinned, not an edit to a live pin
- [ ] The finishing proof went through the running Docker Compose API, as an end user: a short LoRA, then serverless and dedicated completions of that adapter. Both servings selected the LoRA, and `content` is the answer with thinking off. An `experiments/` script is not that proof. Every fix the experiment needed is in platform code, redeployed, and exercised by that API run. MCP, when it is the user path, is a tool call on that same API
- [ ] Quick LoRA (`MAX_STEPS=2`) and a longer run went through Docker Compose, then serverless base and LoRA completions, then dedicated tokens/s on that adapter
- [ ] After that proof, `fetch_base_model` has sealed the base (and its draft, when the row has one) on `overmind-staging` and `overmind-prod` as well as `overmind-dev`
