import hashlib
from pathlib import Path, PurePosixPath

from modal_shared.training_control import artifact_manifest


def seal(directory):
    directory = Path(directory).resolve()
    files = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("Artifacts cannot contain symbolic links")
        if path.is_file():
            with path.open("rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
            files[str(path.relative_to(directory))] = {
                "sha256": digest,
                "bytes": path.stat().st_size,
            }
    if not files:
        raise ValueError("An artifact must contain files")
    return {"files": files}


def verify(directory, manifest):
    artifact_manifest(manifest)
    directory = Path(directory).resolve()
    files = manifest.get("files")
    if not isinstance(files, dict) or not 1 <= len(files) <= 4096:
        raise ValueError("Artifact file manifest is empty or too large")
    for name, expected in files.items():
        relative = PurePosixPath(name)
        path = directory / name
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or str(relative) != name
            or path.is_symlink()
            or not path.resolve().is_relative_to(directory)
        ):
            raise ValueError("Artifact file escapes its output directory")
        if type(expected.get("bytes")) is not int or path.stat().st_size != expected["bytes"]:
            raise ValueError("Artifact file size changed")
        with path.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != expected.get("sha256"):
                raise ValueError("Artifact checksum changed")
    return manifest
