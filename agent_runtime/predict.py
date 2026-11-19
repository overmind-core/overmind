import importlib.util
import json
import os
import stat
import sys
import zipfile
from pathlib import Path


def run(root):
    root = Path(root)
    model = root / "model"
    model.mkdir(exist_ok=True)
    with zipfile.ZipFile(root / "bundle.zip") as bundle:
        members = bundle.infolist()
        if len(members) > 128 or sum(item.file_size for item in members) > 128 * 1024 * 1024:
            raise ValueError("Predictor bundle exceeds the extraction limit")
        for item in members:
            destination = model / item.filename
            if not destination.resolve().is_relative_to(model.resolve()) or stat.S_ISLNK(
                item.external_attr >> 16
            ):
                raise ValueError("Predictor bundle contains an unsafe path")
        bundle.extractall(model)
    for path in [*model.rglob("*"), model]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    if os.geteuid() == 0:
        os.setgroups([])
        os.setgid(10001)
        os.setuid(10001)
    os.chdir(model)
    sys.path.insert(0, str(model))
    spec = importlib.util.spec_from_file_location("research_predictor", model / "predict.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    inputs = json.loads((root / "inputs.json").read_text())
    predictions = module.predict(inputs)
    if hasattr(predictions, "tolist"):
        predictions = predictions.tolist()
    print("OVERMIND_PREDICTIONS=" + json.dumps(predictions, allow_nan=False), flush=True)


if __name__ == "__main__":
    run(sys.argv[1])
