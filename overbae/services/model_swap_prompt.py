"""Copy-paste prompt that points a capability's code at a newly fine-tuned model."""

from __future__ import annotations

from collections import Counter

from overbae.models import Capability, DeployedModel, FinetuningJob
from overbae.services import otel_collector

CAPABILITY_ALIAS_PREFIX = "overmind/"
OBSERVED_MODEL_WINDOW = 500
OVERMIND_API_KEY_ENV = "OVERMIND_API_KEY"


def _job_deployed_model(job: FinetuningJob) -> DeployedModel | None:
    try:
        return job.deployed_model
    except DeployedModel.DoesNotExist:
        return None


def capability_alias(capability_id) -> str:
    return f"{CAPABILITY_ALIAS_PREFIX}{capability_id}"


def observed_capability_model(capability: Capability) -> str:
    """The model most often seen in this capability's LLM spans, or ``""`` when none is known."""
    try:
        page = otel_collector.list_trace_page(
            capability.project_id,
            filters={"capability": str(capability.pk), "has_model": "true"},
            page_size=OBSERVED_MODEL_WINDOW,
            all_spans=True,
        )
    except otel_collector.CollectorError:
        return ""
    recent = [
        model.strip()
        for row in page.get("rows", [])
        if (model := (row.get("usage") or {}).get("model", "")).strip()
    ]
    if not recent:
        return ""
    aliased = next((model for model in recent if model.startswith(CAPABILITY_ALIAS_PREFIX)), "")
    return aliased or Counter(recent).most_common(1)[0][0]


def current_capability_model(job: FinetuningJob, capability: Capability | None = None) -> str:
    capability = capability or (job.capability if job.capability_id else None)
    if capability is None:
        return job.base_model
    return observed_capability_model(capability) or capability.model or job.base_model


def resolve_swap_capability(job: FinetuningJob) -> Capability | None:
    """The run's capability, else the project's only one."""
    if job.capability_id:
        return job.capability

    candidates = list(Capability.objects.filter(project_id=job.project_id).current()[:2])
    return candidates[0] if len(candidates) == 1 else None


def target_deployment(
    job: FinetuningJob, capability: Capability | None
) -> tuple[DeployedModel | None, str | None]:
    deployed = _job_deployed_model(job)
    if deployed is None:
        return None, "This training run has no deployed model."
    if deployed.status != DeployedModel.Status.READY:
        return None, f"{deployed.model_id} is not ready to serve (status: {deployed.status})."
    project_id = capability.project_id if capability else job.project_id
    if str(deployed.project_id) != str(project_id):
        return None, "The deployed model belongs to a different project."
    if deployed.inference_contract != "chat":
        return None, "Decision models use typed inference, not an OpenAI chat model swap."
    return deployed, None


def build_model_swap_prompt(
    *,
    base_url: str,
    capability_name: str,
    source_path: str,
    old_model: str,
    new_model: str,
    is_alias: bool = True,
) -> str:
    """Instructions a coding agent pastes locally to retarget the capability."""
    if is_alias:
        headline = (
            f"You are pointing the AI agent '{capability_name}' in this repository at its "
            f"permanent Overmind model alias, served by Overmind's OpenAI-compatible "
            f"inference API."
        )
        identifier_note = (
            f'Permanent model identifier: "{new_model}"\n'
            f"This identifier is STABLE AND PERMANENT. It names the capability, not a model: "
            f"Overmind resolves it server-side to whichever fine-tuned model is live for "
            f"'{capability_name}' right now, and it will NOT change when new models are "
            f"fine-tuned. This is a one-time change to the model line — it never needs "
            f"updating again.\n"
        )
        stability_rules = (
            f"6. Because the identifier never changes, write it as a plain value. Do NOT "
            f"name a specific fine-tune, model version, training run, or date in a "
            f"comment beside it, and do NOT introduce a constant whose name implies it "
            f"needs future maintenance (no LATEST_MODEL, CURRENT_MODEL, MODEL_VERSION, "
            f"or similar). A short comment naming the capability — e.g. "
            f"`# {capability_name} — Overmind alias, retargeted from the dashboard` — is "
            f'welcome; anything that reads as "update me later" is wrong.\n'
        )
    else:
        target = f"AI agent '{capability_name}'" if capability_name else "application's LLM calls"
        headline = (
            f"You are pinning the {target} in this repository to one exact "
            f"fine-tuned model served by Overmind's OpenAI-compatible inference API."
        )
        identifier_note = (
            f'Exact model identifier to pin: "{new_model}"\n'
            f"This names one specific deployment. It is a deliberate hard pin, so it will "
            f"need a new change to use a different model.\n"
        )
        stability_rules = (
            "6. This is an intentional pin to one exact model, so a comment naming the "
            "model or the training run is appropriate here.\n"
        )

    find_step = (
        "1. Find where this capability configures its LLM client and model (model name "
        "string, config value, or env-var default).\n"
        if capability_name
        else "1. Find the LLM call this model replaces (model name string, config value, or "
        "env-var default). If several call sites configure a model and the user has not "
        "named one, stop and ask which call to change.\n"
    )
    call_target = "the capability's LLM calls" if capability_name else "that LLM call"
    model_hint_label = (
        "Model identifier currently in the code" if capability_name else "Training base model hint"
    )
    model_origin = (
        "derived from this capability's observed traffic and may be stale or missing"
        if capability_name
        else "the training run's base model and may differ from the application's current model"
    )
    return (
        f"{headline}\n\n"
        f"Source location hint: {source_path or '(unknown — search the repo)'}\n"
        f'{model_hint_label}: "{old_model}"\n'
        f"{identifier_note}"
        f"Overmind inference base URL: {base_url}\n"
        f"Overmind API key env var: {OVERMIND_API_KEY_ENV} (an 'ovr_...' key, sent as "
        f"'Authorization: Bearer')\n\n"
        "Task — make these LLM calls run through Overmind:\n"
        f"{find_step}"
        f'2. Set the model parameter of {call_target} to "{new_model}".\n'
        f"3. The model identifier above is {model_origin}. Whatever model string you "
        f"actually find at that call site is the one to replace — do not stop because "
        f'"{old_model}" is not present verbatim.\n'
        f"4. Point the OpenAI(-compatible) client at Overmind: in Python, "
        f'OpenAI(base_url="{base_url}", '
        f'api_key=os.environ["{OVERMIND_API_KEY_ENV}"]); in TypeScript, '
        f'new OpenAI({{ baseURL: "{base_url}", '
        f"apiKey: process.env.{OVERMIND_API_KEY_ENV} }}); or the equivalent for the "
        f"client this codebase uses.\n"
        f"5. Authenticate with the Overmind API key read from the "
        f"{OVERMIND_API_KEY_ENV} environment variable (reuse it if the codebase "
        f"already reads it, e.g. for Overmind tracing — it is the same key). Never "
        f"hardcode a key.\n"
        f"{stability_rules}"
        f"7. If the codebase calls Overmind's tracing SDK (overmind.init), leave that "
        f"intact — only the inference client changes.\n"
        f"8. If the call site uses a non-OpenAI provider SDK (e.g. an Anthropic "
        f"client), convert that call site to the OpenAI SDK pointed at Overmind, "
        f"preserving the existing message construction and behavior.\n"
        f"9. The endpoint is OpenAI-compatible (POST /api/v1/chat/completions): "
        f"streaming and standard parameters (temperature, max_tokens, top_p, "
        f"frequency_penalty, presence_penalty) work unchanged, so preserve all "
        f"existing call parameters — only the model, base URL, and API key source "
        f"change.\n"
        f"10. Update any model-name constants, config files, or env samples (e.g. "
        f".env.example) that still carry the old model identifier, and add "
        f"{OVERMIND_API_KEY_ENV} to the env sample if one exists and it is missing.\n"
        f"11. Keep the diff minimal and focused (client config + model id). Do not "
        f"refactor, rename, reformat, or touch unrelated code, and do not create new "
        f"files."
    )


def model_swap_prompt_for_job(
    job: FinetuningJob, *, base_url: str, pin: bool = False
) -> tuple[dict | None, str | None]:
    """Build the copy-paste prompt for a succeeded finetune. ``(payload, error)``."""
    if job.status != job.Status.SUCCEEDED:
        return None, "Only successfully trained models can be shipped to the codebase."

    capability = resolve_swap_capability(job)
    # Only a capability has an alias; without one the prompt pins the deployment.
    pin = pin or capability is None

    deployed, deployed_error = target_deployment(job, capability)
    if deployed is None:
        return None, deployed_error

    new_model = deployed.model_id if pin else capability_alias(capability.id)

    old_model = current_capability_model(job, capability)
    prompt = build_model_swap_prompt(
        base_url=base_url,
        capability_name=capability.name if capability else "",
        source_path=(capability.source_path or "") if capability else "",
        old_model=old_model,
        new_model=new_model,
        is_alias=not pin,
    )
    return {
        "prompt": prompt,
        "pin": pin,
        "capability_id": str(capability.id) if capability else None,
        "capability_name": capability.name if capability else "",
        "old_model": old_model,
        "new_model": new_model,
    }, None
