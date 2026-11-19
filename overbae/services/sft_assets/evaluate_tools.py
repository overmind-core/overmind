import json
import os
import sys
from pathlib import Path

from catalog import resolve
from families import load_hooks

request = json.loads(Path(sys.argv[1]).read_text())
hooks = load_hooks(resolve(request["model"]).hooks_module)
os.environ.update(hooks.env_overrides(use_lora=True))

from unsloth import FastLanguageModel, FastModel  # noqa: E402

# isort: split

from peft import PeftModel  # noqa: E402
from tool_generation import generate_tools  # noqa: E402
from transformers import AutoTokenizer  # noqa: E402

from modal_shared.chat_checkpoint import read_checkpoint  # noqa: E402
from modal_shared.serving.artifacts import read_base_manifest  # noqa: E402


def main():
    base = Path(request["base_path"])
    if read_base_manifest(base)["identity"] != request["base_identity"]:
        raise ValueError("Evaluation base identity changed")
    checkpoint = Path(request["checkpoint"]) if request.get("checkpoint") else None
    if checkpoint:
        if read_checkpoint(checkpoint)["identity"] != request["artifact_identity"]:
            raise ValueError("Evaluation checkpoint identity changed")
    elif (
        not request["base_only"]
        or request["artifact_identity"] != "base:" + request["base_identity"]
    ):
        raise ValueError("Foundation evaluation identity changed")
    loader = hooks.fast_model_cls(FastLanguageModel, FastModel)
    model, _ = loader.from_pretrained(
        model_name=str(base),
        max_seq_length=request["context_length"],
        dtype=None,
        load_in_4bit=False,
        full_finetuning=False,
        trust_remote_code=True,
        device_map="sequential",
        **hooks.load_kwargs(use_lora=True),
    )
    if not request["base_only"]:
        model = PeftModel.from_pretrained(model, checkpoint, is_trainable=False)
    tokenizer = AutoTokenizer.from_pretrained(checkpoint or base, local_files_only=True)
    tokenizer.padding_side = "left"
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token
    model.eval()
    records = [json.loads(line) for line in Path(request["inputs"]).read_text().splitlines()]
    predictions = generate_tools(
        model,
        tokenizer,
        [row["input"] for row in records],
        max_new_tokens=request["max_new_tokens"],
        context_length=request["context_length"],
        batch_size=request["batch_size"],
    )
    with Path(request["output"]).open("w") as output:
        for row, prediction in zip(records, predictions, strict=True):
            output.write(
                json.dumps({"key": row["key"], "input_sha256": row["input_sha256"], **prediction})
                + "\n"
            )
            output.flush()


if __name__ == "__main__":
    main()
