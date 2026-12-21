"""Per-family FamilySpec literals. Order of registration is in registry.py."""

from __future__ import annotations

from modal_shared.modelfam.spec import FamilySpec
from modal_shared.stacks import (
    SERVE_CLEF2,
    SERVE_GAVEL,
    SERVE_QEV,
    SERVE_SGLANG_INKLING,
    SERVE_SGLANG_KEV,
    SERVE_SGLANG_QWEN4,
    TRAIN_CLEF2_GDN,
    TRAIN_DECISION,
    TRAIN_DECISION_GDN,
    TRAIN_GAVEL_GDN,
    TRAIN_GDN,
    TRAIN_INKLING,
    TRAIN_KEV,
    TRAIN_QEV_GDN,
    TRAIN_QWEN4,
    TRAIN_QWEN4_GDN,
    TRAIN_U2026_8_GPOS,
    TRAIN_U2026_8_TF510,
    TRAIN_U2026_8_TF515,
    TRAIN_U2026_10_7,
    TRAIN_U2026_11_9,
)

# Gemma 4 parser refuses JSON guided decoding. The native call is the constraint.
_GEMMA_TOOL_REGEX = r"<\|tool_call>call:(?:{alt})\{[^{}]*\}<tool_call\|>"
_MUSE_TOOL_REGEX = (
    r" to=(?:{alt})<\|message\|><atem:function_calls>\n"
    r"<atem:invoke name=\"(?:{alt})\">\n"
    r"(?:<atem:parameter name=\"[A-Za-z_][A-Za-z0-9_]*\">[^<]*</atem:parameter>\n)*"
    r"</atem:invoke>\n</atem:function_calls><\|eot\|>"
)
_MUSE_PARALLEL_HINT = (
    "Put one atem:invoke for each item the user names, and separate assistant "
    "tool messages with <|eom|> rather than ending the turn after the first."
)

BASELABS = FamilySpec(
    key="baselabs",
    patterns=("baselabs/",),
    train_image=TRAIN_QEV_GDN,
    serve_image=SERVE_QEV,
    notes="slot_lm readout. Trains with OneJev train.sft and serves the merged checkpoint.",
)

KEV = FamilySpec(
    key="kev",
    patterns=("jaredpalmer/kev-",),
    train_image=TRAIN_KEV,
    serve_image=SERVE_SGLANG_KEV,
    notes="Pointer head. Trains with kev.train and serves on SGLang 0.5.23.",
)

CLEF2 = FamilySpec(
    key="clef2",
    patterns=("cloudflare/clef-2",),
    train_image=TRAIN_CLEF2_GDN,
    serve_image=SERVE_CLEF2,
    # 8,192 tokens OOM on H100 (70 GB at 2,048). 16,384 fits on one H200.
    max_train_gpus=1,
    train_gpu="H200",
    notes="Qwen4 joint schema head. Trains on the Qwen4 image and serves systemone itself.",
)

CLEF = FamilySpec(
    key="clef",
    patterns=(
        "cloudflare/clef",
        "overmindlab/qwen-3.5-0.8b-decision",
        "overmindlab/qwen-3.5-2b-decision",
    ),
    train_image=TRAIN_DECISION_GDN,
    notes="Typed decision head; only the qualified native decision runtime may train it.",
)

GAVEL = FamilySpec(
    key="gavel",
    patterns=("grafanalabs/gavel-1",),
    train_image=TRAIN_GAVEL_GDN,
    serve_image=SERVE_GAVEL,
    notes="Native pplx or d3 readout. LoRA on the language-model linears plus the readout head.",
)

D3 = FamilySpec(
    key="d3",
    patterns=("vllm-sr/d3",),
    train_image=TRAIN_DECISION_GDN,
    notes="Typed D3 runtime remains unavailable pending exact preparation and verified serving.",
)

D1 = FamilySpec(
    key="d1",
    patterns=("liquidai/d1-",),
    train_image=TRAIN_DECISION,
    trust_remote_code=True,
    notes="Typed D1 runtime remains unavailable pending exact preparation and verified serving.",
)

GPT_OSS = FamilySpec(
    key="gpt_oss",
    patterns=("gpt-oss",),
    train_image=TRAIN_U2026_8_GPOS,
    # Harmony rejects non-GptOss tool parsers (hermes → HTTP 500 on every request).
    tool_call_parser="openai",
    # Newer vLLM renamed GptOss → openai_gptoss (KeyError on GptOss).
    reasoning_parser="openai_gptoss",
    # Harmony has no "off" — low effort + hide CoT so answers land in content.
    suppress_reasoning_output=True,
    default_reasoning_effort="low",
    pretok_headers=(
        r"<\|start\|>(assistant)(?: to=[^<]+)?(?:<\|channel\|>[^<]+)?<\|message\|>",
        r"<\|start\|>(user|system|developer)<\|message\|>",
        r"<\|start\|>(functions\.[^|<]+)",
    ),
    notes=(
        "Param descriptions required; multi-header must match "
        "`<|start|>assistant to=functions...` and mask `<|start|>functions.*` tool results. "
        "Unsloth-only: dedicated u2026_8_gptoss image + QLoRA on "
        "unsloth/gpt-oss-*-unsloth-bnb-4bit (needs kernels>=0.12.0,<0.15; "
        "stock/BF16/MXFP4 start id skips BnB experts and breaks)."
    ),
    hooks_module="families.gpt_oss",
    lora_load_in_4bit=True,
)

PHI4 = FamilySpec(
    key="phi4",
    patterns=("phi-4", "phi4"),
    trust_remote_code=True,
    notes="Normalize tool rows: system.tools + assistant.content JSON (no tool_calls).",
    hooks_module="families.phi4",
)

GEMMA4 = FamilySpec(
    key="gemma4",
    patterns=("gemma-4", "gemma4"),
    train_image=TRAIN_U2026_11_9,
    # Native <|tool_call>call:…<tool_call|> — hermes never matches.
    tool_call_parser="gemma4",
    pretok_headers=(r"<\|turn>(\w+)\n",),
    force_mask_pairs=(("<|tool_response>", "<tool_response|>"),),
    natively_multimodal=True,
    multimodal_id_tokens=("gemma-4", "gemma4"),
    notes=(
        "Force-mask <|tool_response>...<tool_response|>; FastModel; GC off "
        "(Unsloth offload GC mismatches activations on Gemma4)."
    ),
    hooks_module="families.gemma4",
    packing=False,
    max_train_gpus=1,
    zero_lora_dropout_tokens=("a4b",),
    forced_tool_regex=_GEMMA_TOOL_REGEX,
)

MUSE_GLIMMER_15 = FamilySpec(
    key="muse_glimmer_15",
    patterns=("muse-glimmer-1.5", "muse_glimmer_1.5", "muse-glimmer-1-5"),
    train_image=TRAIN_U2026_8_TF515,
    tool_call_parser="muse_glimmer",
    reasoning_parser="muse_glimmer",
    # Template defaults to reasoning_effort=xhigh. low is the floor; hide CoT
    # so answers land in content.
    suppress_reasoning_output=True,
    default_chat_template_kwargs=(("reasoning_effort", "low"),),
    min_max_tokens=48,
    pretok_headers=(
        r"<\|start\|>(assistant)(?: to=[^<]+)?(?:<\|channel\|>[^<]+)?<\|message\|>",
        r"<\|start\|>(user|system|developer)<\|message\|>",
        r"<\|start\|>(tool) [^|<]+<\|message\|>",
    ),
    natively_multimodal=True,
    multimodal_id_tokens=("muse-glimmer-1.5", "muse_glimmer_1.5", "muse-glimmer-1-5"),
    notes=(
        "Meta Muse Glimmer 1.5; FastModel; LoRA-only; u2026_8_tf515 train image. "
        "Chat template already carries {% generation %} markers."
    ),
    hooks_module="families.muse_glimmer",
    packing=False,
    forced_tool_regex=_MUSE_TOOL_REGEX,
    parallel_tool_hint=_MUSE_PARALLEL_HINT,
)

MUSE_GLIMMER = FamilySpec(
    key="muse_glimmer",
    patterns=("muse-glimmer", "muse_glimmer"),
    train_image=TRAIN_U2026_8_TF515,
    tool_call_parser="muse_glimmer",
    reasoning_parser="muse_glimmer",
    # Template defaults to "Reasoning strength: high" and cannot be switched
    # off — low is the floor. Hide CoT so answers land in content.
    suppress_reasoning_output=True,
    default_chat_template_kwargs=(("reasoning_strength", "low"),),
    # Even at reasoning_strength=low the preamble runs ~28-30 tokens (restates
    # the question, second-guesses itself) before the final channel starts —
    # under this, content and reasoning both come back null (truncated mid-
    # preamble, nothing complete to parse into either field).
    min_max_tokens=48,
    pretok_headers=(
        r"<\|start\|>(assistant)(?: to=[^<]+)?(?:<\|channel\|>[^<]+)?<\|message\|>",
        r"<\|start\|>(user|system|developer)<\|message\|>",
        # Muse tool turns: <|start|>tool calc.add<|message|><tool_output …>
        r"<\|start\|>(tool) [^|<]+<\|message\|>",
    ),
    natively_multimodal=True,
    multimodal_id_tokens=("muse-glimmer", "muse_glimmer"),
    notes=(
        "Meta Muse Glimmer multimodal agentic; FastModel; LoRA-only; dedicated u2026_8_tf515 "
        "train image. Serves on the shared vLLM image — v0.33.0 has the LoRA "
        "multimodal-mapping fix (vLLM #53513)."
    ),
    hooks_module="families.muse_glimmer",
    packing=False,
    forced_tool_regex=_MUSE_TOOL_REGEX,
    parallel_tool_hint=_MUSE_PARALLEL_HINT,
)

LFM3 = FamilySpec(
    key="lfm3",
    patterns=("lfm3",),
    # vLLM 0.33 and SGLang v0.5.22 both refuse this architecture. vLLM 0.34
    # loads it, including a LoRA on the conv projections.
    serve_image="vllm_lfm3",
    train_image=TRAIN_U2026_10_7,
    trust_remote_code=True,
    # Attention out-proj is o_proj; conv out-proj stays out_proj. gate_proj is optional.
    lora_target_modules="q_proj,k_proj,v_proj,o_proj,in_proj,out_proj,w1,w2,w3",
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    tool_call_parser="qwen3_coder",
    reasoning_parser="qwen3",
    dtype_override="bfloat16",
    notes="Tri-hybrid conv + sliding + full attention. Custom code. Thinking closes when enable_thinking is false.",
    hooks_module="families.lfm3",
)

LFM2 = FamilySpec(
    key="lfm2",
    patterns=("lfm2", "liquidai/", "/lfm"),
    lora_target_modules="q_proj,k_proj,v_proj,out_proj,in_proj,w1,w2,w3",
    tool_call_parser="lfm2",
    # Liquid docs: extract <think> scratchpad (no-op when instruct templates omit it).
    reasoning_parser="qwen3",
    dtype_override="bfloat16",
    config_fixups=("lfm_layer_types",),
    notes="Hybrid conv+attn; LoRA targets q/k/v/out/in_proj + w1/w2/w3 (not all-linear).",
    hooks_module="families.lfm2",
)

MINISTRAL = FamilySpec(
    key="ministral",
    patterns=("ministral", "devstral", "mistral"),
    pretok_headers=(r"\[INST\]", r"\[/INST\]"),
    force_mask_pairs=(("[TOOL_RESULTS]", "[/TOOL_RESULTS]"),),
    tool_call_parser="mistral",
    emit_thinking_kwargs=False,
    natively_multimodal=True,
    multimodal_id_tokens=("ministral", "devstral"),
    string_content_as_parts=True,
    notes="Mistral3 vision checkpoints. [TOOL_CALLS]/[TOOL_RESULTS]; [/INST] starts the response.",
)

# Before ANTARES: "granite" would send Granite 4.2 dense checkpoints through the hybrid MoE hooks.
GRANITE42 = FamilySpec(
    key="granite42",
    patterns=("granite-4.2",),
    train_image=TRAIN_U2026_10_7,
    tool_call_parser="qwen3_coder",
    reasoning_parser="qwen3",
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    notes="Granite 4.2 dense. Qwen-style XML tools. Thinking off is enable_thinking=false.",
)

MINICPM5 = FamilySpec(
    key="minicpm5",
    patterns=("minicpm5",),
    # Pinned 2026.10.7 (transformers 5.17) has no minicpm5_moe. The Qwen4 image does.
    train_image=TRAIN_QWEN4,
    serve_image="vllm_minicpm",
    hooks_module="families.minicpm5",
    mixed_moe_lora_format=True,
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    notes="MiniCPM5 MoE. ChatML headers. enable_thinking=false still writes an empty think block.",
)

NORTH = FamilySpec(
    key="north",
    patterns=("north-mini",),
    train_image=TRAIN_U2026_10_7,
    pretok_headers=(r"<\|START_OF_TURN_TOKEN\|><\|(\w+)\|>",),
    emit_thinking_kwargs=False,
    default_reasoning_effort="none",
    default_chat_template_kwargs=(("reasoning_effort", "none"),),
    config_fixups=("cohere_channel_tokens",),
    notes="Cohere2 MoE coder. Thinking off is reasoning_effort=none. <|START_TEXT|> markers are stripped from the reply.",
)

MELLUM = FamilySpec(
    key="mellum",
    patterns=("mellum",),
    train_image=TRAIN_U2026_10_7,
    # SGLang's Mellum loader accepts these leaves. Expert and base_layer LoRA
    # names are not in that set, and the server exits when it sees one.
    lora_target_modules="o_proj,qkv_proj,gate_up_proj,down_proj",
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    notes="Mellum MoE coder. Hermes JSON tool calls. The template does not open a think block.",
)

ANTARES = FamilySpec(
    key="antares",
    patterns=("antares", "granite"),
    is_hybrid=True,
    pretok_headers=(r"<\|start_of_role\|>(\w+)<\|end_of_role\|>",),
    config_fixups=("granite_layer_types",),
    notes="Granite role headers <|start_of_role|>...; hybrid MoE.",
    hooks_module="families.antares",
)

# tf510 resolves transformers that refuse per-layer head_dim. Both Bolt sizes
# train on the capped Gemma 4 image, which loads that config.
BOLT_E2B = FamilySpec(
    key="bolt_e2b",
    patterns=("nemotron-3.5-bolt-e2b",),
    train_image=TRAIN_U2026_11_9,
    tool_call_parser="gemma4",
    pretok_headers=(r"<\|turn>(\w+)\n",),
    force_mask_pairs=(("<|tool_response>", "<tool_response|>"),),
    notes="Gemma 4 E2B finetune. Same hooks as Bolt E4B, on the capped Gemma 4 image.",
    hooks_module="families.bolt",
    forced_tool_regex=_GEMMA_TOOL_REGEX,
)

# Before NEMOTRON35: "nemotron-3.5" would send Bolt through the Nemotron-H hooks.
BOLT = FamilySpec(
    key="bolt",
    patterns=("nemotron-3.5-bolt",),
    train_image=TRAIN_U2026_11_9,
    tool_call_parser="gemma4",
    pretok_headers=(r"<\|turn>(\w+)\n",),
    force_mask_pairs=(("<|tool_response>", "<tool_response|>"),),
    notes="Gemma 4 E4B finetune. FastModel, SDPA, checkpointing off. 8192 LoRA fits one H100.",
    hooks_module="families.bolt",
    forced_tool_regex=_GEMMA_TOOL_REGEX,
)

# Before generic NEMOTRON — "nemotron-3.5" would otherwise inherit SPECIAL_N pretok.
NEMOTRON35 = FamilySpec(
    key="nemotron35",
    patterns=("nemotron-3.5", "nemotron_3.5"),
    train_image=TRAIN_U2026_8_TF510,
    trust_remote_code=True,
    is_hybrid=True,
    tool_call_parser="qwen3_coder",
    reasoning_parser="nemotron_v3",
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    config_fixups=("nemotron_h",),
    hooks_module="families.nemotron",
    notes=(
        "Nemotron 3.5 Lightning hybrid MoE (mamba+attn+experts); LoRA-only Unsloth "
        "on u2026_8_tf510; vLLM parsers nemotron_v3 / qwen3_coder."
    ),
    packing=False,
    vllm_process_env="modal_shared.serving.nemotron_lora",
)

NEMOTRON = FamilySpec(
    key="nemotron",
    patterns=("nemotron-nano-9b", "nemotron"),
    trust_remote_code=True,
    pretok_headers=(r"<SPECIAL_\d+>(System|User|Assistant)\n",),
    config_fixups=("nemotron_h",),
    hooks_module="families.nemotron",
    notes="Nemotron-H hybrid; trust_remote_code; SPECIAL_N headers.",
)

# Before llama: Nanbeige4.3-33B is LlamaForCausalLM, but the id and the chat
# template are not Llama. 4.3-3B is the looped NanbeigeForCausalLM.
NANBEIGE = FamilySpec(
    key="nanbeige",
    patterns=("nanbeige",),
    train_image=TRAIN_U2026_10_7,
    trust_remote_code=True,
    tool_call_parser="qwen3_coder",
    reasoning_parser="qwen3",
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    notes="Shared Qwen-style template. Thinking off is enable_thinking=false. 3B loops twice.",
)

LLAMA = FamilySpec(
    key="llama",
    patterns=("llama",),
    train_image=TRAIN_U2026_10_7,
    tool_call_parser="llama3_json",
    pretok_headers=(r"<\|start_header_id\|>(\w+)<\|end_header_id\|>\n\n",),
    llama31_patterns=("llama-3.1", "llama-3.2", "llama-3.3"),
    notes="Tool uses ipython role — multi-header fallback required for tool.",
    hooks_module="families.llama",
)

# XML <tool_call><function=…><parameter=…> — hermes json.loads falls back to raw leak.
# Must resolve before QWEN_MM / QWEN; qwen3_coder silently drops JSON hermes bodies.
# Qwen3.8 before Qwen3.5: Unsloth 2026.8.18 rejects Qwen3.8 (needs 2026.9.2).
QWEN38 = FamilySpec(
    key="qwen38",
    patterns=("qwen3.8",),
    train_image=TRAIN_GDN,
    tool_call_parser="qwen3_coder",
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    natively_multimodal=True,
    # "qwen3-8-" not "qwen3-8": after dot→dash, Qwen3-8B is "qwen3-8b".
    multimodal_id_tokens=("qwen3-8-",),
    config_fixups=("nest_qwen3_5_text",),
    notes="Qwen3.8 XML tool calls; natively multimodal. Gated-delta train image.",
    hooks_module="families.qwen35",
    string_content_as_parts=True,
)

QWEN35 = FamilySpec(
    key="qwen35",
    patterns=("qwen3.5", "qwen3.6", "ornith", "fara", "dr-tulu"),
    train_image=TRAIN_GDN,
    tool_call_parser="qwen3_coder",
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    natively_multimodal=True,
    multimodal_id_tokens=("qwen3-5", "qwen3-6", "dr-tulu"),
    config_fixups=("nest_qwen3_5_text",),
    notes="Qwen3.5/3.6 and their Ornith, Fara and DR-Tulu finetunes. XML tool calls; natively multimodal.",
    hooks_module="families.qwen35",
    string_content_as_parts=True,
)

QWEN3_CODER = FamilySpec(
    key="qwen3_coder",
    patterns=("qwen3-coder",),
    train_image=TRAIN_U2026_10_7,
    tool_call_parser="qwen3_coder",
    mixed_moe_lora_format=True,
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    notes="Qwen3-Coder XML tool calls (same parser as Qwen3.5).",
)

QWEN_MM = FamilySpec(
    key="qwen_mm",
    patterns=("qwen3-vl", "qwen2.5-vl", "qwen2-vl"),
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    natively_multimodal=True,
    multimodal_id_tokens=("qwen3-vl", "qwen2-5-vl", "qwen2-vl"),
    notes="Qwen-VL natively multimodal. JSON hermes tools.",
    hooks_module="families.qwen_mm",
    string_content_as_parts=True,
)

# Before the generic "qwen" pattern. qwen4 is not qwen3.5/3.6/3.8.
QWEN4 = FamilySpec(
    key="qwen4",
    patterns=("qwen4",),
    train_image=TRAIN_QWEN4_GDN,
    serve_image=SERVE_SGLANG_QWEN4,
    trust_remote_code=True,
    tool_call_parser="qwen4",
    reasoning_parser="qwen4",
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    natively_multimodal=True,
    multimodal_id_tokens=("qwen4",),
    hooks_module="families.qwen4",
    string_content_as_parts=True,
    sglang_args_module="modal_shared.serving.qwen4",
    sglang_process_env="modal_shared.serving.qwen4",
    lora_target_modules="o_proj",
    train_gpu="H200",
    notes="Hybrid GDN and sparse attention. Full-attention LoRA only. SGLang qwen4 image.",
)

QWEN = FamilySpec(
    key="qwen",
    patterns=("qwen",),
    train_image=TRAIN_U2026_10_7,
    pretok_headers=(r"<\|im_start\|>(\w+)\n",),
    notes="TRL training jinja Path A; JSON <tool_call> hermes; think tags native.",
)

OLMO = FamilySpec(
    key="olmo",
    patterns=("olmo",),
    notes="Olmo-3 training templates under olmo_templates/.",
)

INKLING = FamilySpec(
    key="inkling",
    patterns=("inkling-2", "inkling2"),
    train_image=TRAIN_INKLING,
    serve_image=SERVE_SGLANG_INKLING,
    tool_call_parser="inkling2",
    reasoning_parser="inkling",
    natively_multimodal=True,
    multimodal_id_tokens=("inkling",),
    string_content_as_parts=True,
    emit_thinking_kwargs=False,
    # NVIDIA: none is accepted and still reasons, often longer than minimal.
    default_reasoning_effort="minimal",
    default_chat_template_kwargs=(("reasoning_effort", "minimal"),),
    lora_target_modules="gate_up_proj,down_proj",
    sglang_args_module="modal_shared.serving.inkling",
    sglang_process_env="modal_shared.serving.inkling",
    sglang_runtime_lora=True,
    hooks_module="families.inkling",
    pretok_headers=(r"<\|message_(user|model|system|tool)\|>",),
    notes="Looped MoE. Expert LoRA stays on the released NVFP4 stacks. Thinking cannot fully turn off; minimal is the shortest effort.",
)

GLM = FamilySpec(
    key="glm",
    patterns=("glm-4", "glm4"),
    train_image=TRAIN_U2026_10_7,
    # vLLM 0.33 registers glm47 on glm47_moe, the GLM-4.7 XML parser.
    tool_call_parser="glm47",
    pretok_headers=(r"<\|(user|assistant|system|observation)\|>",),
    notes="GLM-4 MoE lite. Tool calls are GLM XML; the chat template gates thinking with enable_thinking.",
)

# Catch-all — must be last in registry order. patterns unused (always matches).
DEFAULT = FamilySpec(
    key="unknown",
    patterns=(),
    notes="Unclassified model — default hermes tool parser, default image.",
)

# Generic pipe-role header shared across families that use <|user|> style.
_GENERIC_PIPE_ROLE = r"<\|(user|assistant|system|tool|ipython)\|>"
# Gemma-3 style (non-gemma4) start_of_turn — kept as shared fallback header.
_GEMMA_TURN = r"<start_of_turn>(\w+)\n"

SHARED_PRETOK_HEADERS: tuple[str, ...] = (_GENERIC_PIPE_ROLE, _GEMMA_TURN)
