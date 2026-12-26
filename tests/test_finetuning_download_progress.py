"""Wire contract: train.py emits BT_STAGE / BT_DOWNLOAD lines during the
otherwise-silent HF weight download; the runner parses them into PollSnapshot.
"""

from __future__ import annotations

import pytest

from overbae.services.finetuning_runner import (
    PollSnapshot,
    progress_from_snapshot,
)

pytestmark = pytest.mark.covers("measured-facts")


def _logs(*messages: str) -> list[dict]:
    return [{"message": m, "timestamp": str(1_000_000 + i)} for i, m in enumerate(messages)]


def test_progress_from_snapshot_threads_stage_and_download():
    snap = PollSnapshot(
        state="running",
        phase="training",
        stage="downloading_base_model",
        download={"pct": 42, "downloaded_gb": 11.8, "total_gb": 28.0},
    )
    progress = progress_from_snapshot(snap)
    assert progress["stage"] == "downloading_base_model"
    assert progress["download"] == {"pct": 42, "downloaded_gb": 11.8, "total_gb": 28.0}

    plain = progress_from_snapshot(PollSnapshot(state="running", phase="training"))
    assert plain["stage"] == ""
    assert plain["download"] is None
