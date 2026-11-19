import time

import torch
from pretok import normalize_openai_wire


def generate_tools(model, tokenizer, records, *, max_new_tokens, context_length, batch_size=8):
    device = model.get_input_embeddings().weight.device
    eos = model.generation_config.eos_token_id or tokenizer.eos_token_id
    eos = {eos} if isinstance(eos, int) else set(eos or [])
    pad = tokenizer.pad_token_id if tokenizer.pad_token_id is not None else tokenizer.eos_token_id
    for start in range(0, len(records), batch_size):
        batch = records[start : start + batch_size]
        prompts = [
            tokenizer.apply_chat_template(
                normalize_openai_wire(row["messages"]),
                tools=row.get("tools"),
                tokenize=True,
                add_generation_prompt=True,
                enable_thinking=False,
            )
            for row in batch
        ]
        if any(len(prompt) + max_new_tokens > context_length for prompt in prompts):
            raise ValueError("Tool generation exceeds the frozen context reservation")
        width = max(map(len, prompts))
        inputs = torch.tensor([[pad] * (width - len(p)) + p for p in prompts], device=device)
        masks = torch.tensor(
            [[0] * (width - len(p)) + [1] * len(p) for p in prompts], device=device
        )
        started = time.monotonic()
        with torch.inference_mode():
            predictions = model.generate(
                input_ids=inputs,
                attention_mask=masks,
                max_new_tokens=max_new_tokens,
                do_sample=False,
                use_cache=True,
                pad_token_id=pad,
            )
        elapsed = time.monotonic() - started
        for prompt, prediction in zip(prompts, predictions, strict=True):
            answer = prediction[width:].tolist()
            stop = next((i for i, token in enumerate(answer) if token in eos), None)
            yield {
                "input": tokenizer.decode(prompt),
                "input_tokens": len(prompt),
                "output": tokenizer.decode(answer[:stop], skip_special_tokens=False),
                "output_tokens": stop + 1 if stop is not None else len(answer),
                "finish_reason": "stop" if stop is not None else "length",
                "batch_seconds": elapsed,
                "batch_size": len(batch),
            }
