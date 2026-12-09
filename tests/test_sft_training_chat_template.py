from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overbae" / "services" / "sft_assets"))

from training_chat_template import (  # noqa: E402
    KNOWN_TEMPLATE_PATCHES,
    patch_known_training_template,
)

pytestmark = pytest.mark.covers("model-runtime")

_ASSETS = Path(__file__).resolve().parents[1] / "overbae" / "services" / "sft_assets"


class _Tok:
    def __init__(self, template: str):
        self.chat_template = template


def test_every_patch_pair_exists_and_training_has_markers() -> None:
    for base_rel, training_rel in KNOWN_TEMPLATE_PATCHES:
        base = (_ASSETS / base_rel).read_text(encoding="utf-8")
        training = (_ASSETS / training_rel).read_text(encoding="utf-8")
        assert "{%- generation" not in base
        assert "{% generation %}" not in base
        assert "{%- generation" in training or "{% generation %}" in training
        assert "{%- endgeneration" in training or "{% endgeneration" in training


def test_patch_swaps_known_llama32_template() -> None:
    live = (_ASSETS / "llama_templates/llama3_2.jinja").read_text(encoding="utf-8")
    tok = _Tok(live)
    assert patch_known_training_template(tok) is True
    expected = (_ASSETS / "llama_templates/llama3_2_training.jinja").read_text(encoding="utf-8")
    assert tok.chat_template == expected


def test_patch_swaps_unsloth_gemma4_e2b() -> None:
    live = (_ASSETS / "gemma_templates/gemma4_e2b.jinja").read_text(encoding="utf-8")
    tok = _Tok(live)
    assert patch_known_training_template(tok) is True
    assert "{%- generation -%}" in tok.chat_template


def test_patch_swaps_unsloth_qwen38() -> None:
    live = (_ASSETS / "qwen_templates/qwen38_unsloth.jinja").read_text(encoding="utf-8")
    tok = _Tok(live)
    assert patch_known_training_template(tok) is True
    assert "{%- generation %}" in tok.chat_template
    expected = (_ASSETS / "qwen_templates/qwen38_unsloth_training.jinja").read_text(
        encoding="utf-8"
    )
    assert tok.chat_template == expected


def _generation_env():
    from jinja2 import nodes
    from jinja2.ext import Extension
    from jinja2.sandbox import ImmutableSandboxedEnvironment

    class _Generation(Extension):
        tags = {"generation"}

        def parse(self, parser):
            lineno = next(parser.stream).lineno
            body = parser.parse_statements(["name:endgeneration"], drop_needle=True)
            return nodes.Scope(body).set_lineno(lineno)

    def _raise(msg):
        raise ValueError(msg)

    env = ImmutableSandboxedEnvironment(
        extensions=[_Generation],
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals["raise_exception"] = _raise
    env.globals["strftime_now"] = lambda pattern: "2026-11-05"
    return env


def test_every_training_template_compiles() -> None:
    env = _generation_env()
    for _base_rel, training_rel in KNOWN_TEMPLATE_PATCHES:
        src = (_ASSETS / training_rel).read_text(encoding="utf-8")
        env.from_string(src)


def test_ornith_training_templates_match_base() -> None:
    env = _generation_env()
    cases = [
        [
            {"role": "user", "content": "What is 2+2?"},
            {"role": "assistant", "content": "4"},
        ],
        [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "old", "reasoning_content": "kept"},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": "now"},
        ],
        [
            {"role": "user", "content": "lookup"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "lookup", "arguments": {"q": "2+2", "n": 1}}}],
            },
        ],
    ]
    for stem in ("ornith15_9b", "ornith15_35b"):
        base = env.from_string((_ASSETS / "qwen_templates" / f"{stem}.jinja").read_text())
        training = env.from_string(
            (_ASSETS / "qwen_templates" / f"{stem}_training.jinja").read_text()
        )
        for messages in cases:
            for prompt in (False, True):
                kwargs = {
                    "messages": messages,
                    "tools": None,
                    "add_generation_prompt": prompt,
                    "enable_thinking": False,
                }
                assert base.render(**kwargs) == training.render(**kwargs)


def test_qwen38_training_template_compiles_and_matches_base() -> None:
    env = _generation_env()
    base = (_ASSETS / "qwen_templates/qwen38_unsloth.jinja").read_text(encoding="utf-8")
    training = (_ASSETS / "qwen_templates/qwen38_unsloth_training.jinja").read_text(
        encoding="utf-8"
    )
    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "What is 2+2?"},
        {"role": "assistant", "content": "4"},
    ]
    kwargs = {"messages": messages, "tools": None, "add_generation_prompt": False}
    assert env.from_string(base).render(**kwargs) == env.from_string(training).render(**kwargs)


def test_bolt_e4b_training_matches_base() -> None:
    env = _generation_env()
    base = env.from_string((_ASSETS / "gemma_templates/bolt_e4b.jinja").read_text())
    training = env.from_string((_ASSETS / "gemma_templates/bolt_e4b_training.jinja").read_text())
    cases = [
        [
            {"role": "user", "content": "What is 2+2?"},
            {"role": "assistant", "content": "4"},
        ],
        [
            {"role": "user", "content": "lookup"},
            {
                "role": "assistant",
                "content": "checking",
                "tool_calls": [{"function": {"name": "lookup", "arguments": {"q": "2+2"}}}],
            },
            {"role": "tool", "name": "lookup", "content": "4"},
            {"role": "assistant", "content": "4"},
        ],
    ]
    for messages in cases:
        for prompt in (False, True):
            kwargs = {
                "messages": messages,
                "tools": None,
                "add_generation_prompt": prompt,
                "enable_thinking": False,
            }
            assert base.render(**kwargs) == training.render(**kwargs)


def test_gemma4_e2b_training_matches_base() -> None:
    env = _generation_env()
    base = (_ASSETS / "gemma_templates/gemma4_e2b.jinja").read_text(encoding="utf-8")
    training = (_ASSETS / "gemma_templates/gemma4_e2b_training.jinja").read_text(encoding="utf-8")
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]
    kwargs = {
        "messages": messages,
        "bos_token": "<bos>",
        "tools": None,
        "add_generation_prompt": False,
        "enable_thinking": False,
        "preserve_thinking": False,
    }
    assert env.from_string(base).render(**kwargs) == env.from_string(training).render(**kwargs)


def test_lfm25_12b_training_matches_base() -> None:
    env = _generation_env()
    base = env.from_string((_ASSETS / "lfm_templates/lfm25_12b_unsloth.jinja").read_text())
    training = env.from_string(
        (_ASSETS / "lfm_templates/lfm25_12b_unsloth_training.jinja").read_text()
    )
    cases = [
        [
            {"role": "user", "content": "What is 2+2?"},
            {"role": "assistant", "content": "4"},
        ],
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "<think>secret</think>old"},
            {"role": "user", "content": "again"},
            {"role": "assistant", "content": "now"},
        ],
    ]
    for messages in cases:
        kwargs = {
            "messages": messages,
            "tools": None,
            "add_generation_prompt": False,
            "bos_token": "<|startoftext|>",
        }
        assert base.render(**kwargs) == training.render(**kwargs)
    plain = training.render(
        messages=cases[0],
        tools=None,
        add_generation_prompt=False,
        bos_token="<|startoftext|>",
    )
    assert "<think>" not in plain


def test_qwen3_training_omits_empty_think_and_keeps_prefix() -> None:
    env = _generation_env()
    calls = [{"type": "function", "function": {"name": "dummy", "arguments": {}}}]
    tool_turn = [
        {"role": "user", "content": "dummy"},
        {"role": "assistant", "content": "", "tool_calls": calls},
    ]
    with_tool = tool_turn + [{"role": "tool", "name": "dummy", "content": "dummy"}]
    plain = [
        {"role": "user", "content": "What is 2+2?"},
        {"role": "assistant", "content": "4"},
    ]
    reasoned = [
        {"role": "user", "content": "What is 2+2?"},
        {"role": "assistant", "content": "<think>\nhalf\n</think>\n\n4"},
    ]
    for name in ("qwen3_unsloth_training.jinja", "qwen3_unsloth_06b_training.jinja"):
        template = env.from_string((_ASSETS / "qwen_templates" / name).read_text(encoding="utf-8"))
        first = template.render(messages=tool_turn, tools=None, add_generation_prompt=False)
        second = template.render(messages=with_tool, tools=None, add_generation_prompt=True)
        assert second.startswith(first)
        assert "<think>" not in first
        answer = template.render(messages=plain, tools=None, add_generation_prompt=False)
        assert "<think>" not in answer
        assert answer.endswith("4<|im_end|>\n")
        kept = template.render(messages=reasoned, tools=None, add_generation_prompt=False)
        assert "<think>\nhalf\n</think>" in kept


def test_nanbeige43_training_template_matches_base() -> None:
    env = _generation_env()
    base = env.from_string(
        (_ASSETS / "nanbeige_templates/nanbeige43.jinja").read_text(encoding="utf-8")
    )
    training = env.from_string(
        (_ASSETS / "nanbeige_templates/nanbeige43_training.jinja").read_text(encoding="utf-8")
    )
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {}}}]
    cases = [
        [
            {"role": "user", "content": "What is 2+2?"},
            {"role": "assistant", "content": "4"},
        ],
        [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello", "reasoning_content": "greet"},
        ],
        [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "old", "reasoning_content": "kept"},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": "now"},
        ],
        [
            {"role": "user", "content": "lookup"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "lookup", "arguments": {"q": "2+2"}}}],
            },
            {"role": "tool", "content": "4"},
            {"role": "assistant", "content": "4"},
        ],
    ]
    for messages in cases:
        for prompt in (False, True):
            for thinking in (False, True):
                for preserve in (False, True):
                    kwargs = {
                        "messages": messages,
                        "tools": tools,
                        "add_generation_prompt": prompt,
                        "enable_thinking": thinking,
                        "preserve_thinking": preserve,
                        "tool_call_format": "xml",
                    }
                    assert base.render(**kwargs) == training.render(**kwargs)


def test_unknown_template_is_left_alone() -> None:
    tok = _Tok("{{ messages }}")
    assert patch_known_training_template(tok) is False
    assert tok.chat_template == "{{ messages }}"


@pytest.mark.parametrize("count", [0, 1, 2])
def test_gpt_oss_never_silently_drops_parallel_tool_calls(count):
    template = _generation_env().from_string(
        (_ASSETS / "gpt_oss_templates/gpt_oss_unsloth_training.jinja").read_text()
    )
    messages = [
        {"role": "user", "content": "Look up both"},
        {
            "role": "assistant",
            "content": "Looking up",
            "tool_calls": [
                {"function": {"name": f"lookup_{i}", "arguments": {}}} for i in range(count)
            ],
        },
    ]
    if count > 1:
        with pytest.raises(ValueError, match="parallel tool calls"):
            template.render(messages=messages, tools=None, add_generation_prompt=False)
    else:
        rendered = template.render(messages=messages, tools=None, add_generation_prompt=False)
        assert "Looking up" in rendered
        if count:
            assert "functions.lookup_0" in rendered
