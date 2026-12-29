from __future__ import annotations

from pathlib import Path
from typing import Any


def media_root() -> Path:
    from django.conf import settings

    return Path(settings.MEDIA_ROOT)


def dataset_dir(dataset_id: Any) -> Path:
    return media_root() / "datasets" / str(dataset_id)


def parts_dir(dataset_id: Any) -> Path:
    return dataset_dir(dataset_id) / "parts"


def keys_path(part: Path) -> Path:
    return part.with_suffix(".keys.parquet")


def numbers_path(part: Path) -> Path:
    return part.with_suffix(".numbers.json")


def source_path(dataset_id: Any, artifact_id: str) -> Path:
    return dataset_dir(dataset_id) / "sources" / artifact_id


def training_dir(job_id: Any) -> Path:
    """Where a fine-tune's row selections wait for its submission."""
    return media_root() / "training" / str(job_id)
