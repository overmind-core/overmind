import hashlib
from pathlib import Path

from modal_shared.decisions import DECISION_OBJECTIVES
from modal_shared.training_release import identity
from overbae.core.errors import InputValidationError


class InputAccessChangedError(InputValidationError):
    reason = "input_access_changed"

    def __init__(self):
        super().__init__("Training and development inputs are no longer readable.")


def require_readable_inputs(project, cell_ids):
    from overbae.services.research_tools import (
        project_source_boundary,
    )  # Research dispatch imports Training services.

    identifiers = {str(identifier) for identifier in cell_ids if identifier is not None}
    if not identifiers:
        return
    _, denied, _, _ = project_source_boundary(project)
    if identifiers & denied:
        raise InputAccessChangedError()


def inspect_runtime(release, *, path=None, offset=0, limit=8000, query=None):
    root = Path(__file__).resolve().parents[2]
    if not release or identity(root)["release"] != release.get("release"):
        raise InputValidationError("The pinned runtime source is not available in this worker")
    files = {
        str(file.relative_to(root)): file
        for folder in (
            root / "overbae/services/sft_assets",
            root / "training_runtime",
            root / "modal_shared",
        )
        for file in folder.rglob("*.py")
        if file.is_file() and not file.is_symlink()
    }
    if (path is not None and path not in files) or offset < 0 or not 1 <= limit <= 8000:
        raise InputValidationError("Select a bounded source file from the pinned runtime catalogue")
    if query is not None:
        if not query.strip() or len(query) > 200:
            raise InputValidationError(
                "Use a literal runtime source query of at most 200 characters"
            )
        matches = []
        for name, file in sorted(files.items()):
            if path is not None and name != path:
                continue
            position = 0
            for number, line in enumerate(file.read_text().splitlines(keepends=True), start=1):
                if query.casefold() in line.casefold():
                    matches.append(
                        {
                            "path": name,
                            "line": number,
                            "offset": position,
                            "excerpt": line.strip()[:240],
                        }
                    )
                position += len(line)
        end = offset + min(limit, 20)
        return {
            "release": release["release"],
            "query": query,
            "matches": matches[offset:end],
            "next_offset": end if end < len(matches) else None,
        }
    if path is None:
        return {
            "release": release["release"],
            "files": {
                name: {
                    "bytes": file.stat().st_size,
                    "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
                }
                for name, file in sorted(files.items())
            },
        }
    source = files[path].read_text()
    end = offset + limit
    return {
        "release": release["release"],
        "path": path,
        "sha256": hashlib.sha256(source.encode()).hexdigest(),
        "source": source[offset:end],
        "offset": offset,
        "next_offset": end if end < len(source) else None,
    }


def authoring_sources(release, *, objective="decision_cross_entropy"):
    catalogue = inspect_runtime(release)
    root = Path(__file__).resolve().parents[2]
    files = {}
    names = (
        ("decision_engine.py", "decision_readout.py", "native_monitor.py")
        if objective in DECISION_OBJECTIVES
        else ("engine_unsloth.py", "pretok.py", "training_monitor.py", "tool_generation.py")
    )
    for name in names:
        path = "overbae/services/sft_assets/" + name
        source = (root / path).read_text()
        if hashlib.sha256(source.encode()).hexdigest() != catalogue["files"][path]["sha256"]:
            raise InputValidationError(
                "Runtime source changed while capturing the authoring context"
            )
        files[name] = source
    return {"release": release["release"], "files": files}
