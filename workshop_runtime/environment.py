import hashlib
import importlib
import importlib.metadata
import json
import os
import platform
import shutil
import sys
import sysconfig
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path("/opt/overmind-runtime")
PYTHON = ROOT / "venv/bin/python"
LIB = ROOT / "lib"
FILES = (
    "agent_runtime/__init__.py",
    "agent_runtime/session.py",
    "sandbox/__init__.py",
    "sandbox/package_child.py",
    "sandbox/kernel.py",
    "sandbox/script_io.py",
    "workshop_runtime/__init__.py",
    "workshop_runtime/environment.py",
    "overbae/__init__.py",
    "overbae/core/__init__.py",
    "overbae/core/errors.py",
    "overbae/services/__init__.py",
    "overbae/services/datasets/__init__.py",
    "overbae/services/datasets/package_contract.py",
    "overbae/services/datasets/pipeline_graph.py",
    "modal_shared/__init__.py",
    "modal_shared/decisions.py",
)


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest():
    return {
        "version": 1,
        "interpreter": {
            "path": str(PYTHON),
            "implementation": platform.python_implementation(),
            "version": platform.python_version(),
            "abi": sysconfig.get_config_var("SOABI"),
            "platform": sys.platform,
            "machine": platform.machine(),
            "executable_sha256": file_hash(Path(sys.executable).resolve()),
        },
        "packages": dict(
            sorted(
                (distribution.metadata["Name"].lower().replace("_", "-"), distribution.version)
                for distribution in importlib.metadata.distributions()
            )
        ),
        "files": {name: file_hash(LIB / name) for name in FILES},
        "assets": {
            path.name: file_hash(path)
            for path in sorted((ROOT / "tokenizers").iterdir())
            if path.is_file()
        },
    }


def selected_manifest():
    path = Path(os.environ.get("OVERMIND_RUNTIME_MANIFEST", ROOT / "manifest.json"))
    try:
        value = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise RuntimeError("The selected execution runtime manifest is unavailable") from exc
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or not all(
            isinstance(value.get(key), dict) and value[key]
            for key in ("interpreter", "packages", "files", "assets")
        )
    ):
        raise RuntimeError("The selected execution runtime manifest is invalid")
    return value


def identity():
    value = json.dumps(selected_manifest(), sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(value.encode()).hexdigest()


def doctor(requirements=None):
    requirements = Path(requirements) if requirements else ROOT / "requirements.txt"
    mismatches = {}
    versions = {}
    for line in requirements.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        dependency = Requirement(line)
        if dependency.marker and not dependency.marker.evaluate():
            continue
        try:
            version = importlib.metadata.version(dependency.name)
        except importlib.metadata.PackageNotFoundError:
            version = None
        versions[dependency.name] = version
        if version is None or version not in dependency.specifier:
            mismatches[dependency.name] = {
                "expected": str(dependency.specifier),
                "installed": version,
            }
    if sys.version_info[:2] != (3, 13):
        mismatches["python"] = {"expected": "3.13", "installed": platform.python_version()}
    for module in (
        "pandas",
        "polars",
        "numpy",
        "pyarrow",
        "duckdb",
        "scipy",
        "sklearn",
        "matplotlib",
        "openpyxl",
        "rapidfuzz",
        "datasketch",
        "jsonschema",
        "ftfy",
        "regex",
        "tiktoken",
        "ipykernel",
        "jupyter_client",
    ):
        try:
            importlib.import_module(module)
        except Exception as exc:
            mismatches[module] = {"import_error": type(exc).__name__}
    try:
        if selected_manifest() != manifest():
            mismatches["manifest"] = {"error": "The installed profile differs from its manifest"}
        runtime = identity()
    except (OSError, RuntimeError) as exc:
        mismatches["manifest"] = {"error": str(exc)}
        runtime = None
    return {
        "ready": not mismatches,
        "identity": runtime,
        "python": platform.python_version(),
        "packages": versions,
        "mismatches": mismatches,
    }


if __name__ == "__main__":
    if sys.argv[1:2] == ["build"]:
        if len(sys.argv) == 3:
            source = Path(sys.argv[2])
            for name in FILES:
                destination = LIB / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / name, destination)
        (ROOT / "manifest.json").write_text(json.dumps(manifest(), sort_keys=True, indent=2) + "\n")
    report = doctor()
    print(json.dumps(report, sort_keys=True))
    sys.exit(0 if report["ready"] else 1)
