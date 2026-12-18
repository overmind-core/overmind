"""Shared SFT entrypoint for the Modal training workers.

CRITICAL: do NOT import torch/transformers/trl/peft/datasets at this module's top
level. unsloth must be the process's first heavyweight import (see engine_unsloth.py),
and even a "harmless" import here can pull in trl/transformers first and silently
disable Unsloth's optimizations.
"""

from __future__ import annotations

import os

from modal_shared.decisions import DECISION_OBJECTIVES
from modal_shared.stacks import (
    TRAIN_CLEF2,
    TRAIN_CLEF2_GDN,
    TRAIN_GAVEL,
    TRAIN_GAVEL_GDN,
    TRAIN_KEV,
    TRAIN_QEV,
    TRAIN_QEV_GDN,
)
from modal_shared.training_telemetry import record_stage

if __name__ == "__main__":
    record_stage(os.environ.get("BT_RUN_DIR"), "initializing_training_runtime")
    print('BT_STAGE {"stage": "initializing_training_runtime"}', flush=True)
    if os.environ.get("TRAINING_OBJECTIVE") in DECISION_OBJECTIVES:
        if os.environ.get("UNSLOTH_IMAGE") == TRAIN_KEV:
            from kev_engine import main
        elif os.environ.get("UNSLOTH_IMAGE") in {TRAIN_QEV, TRAIN_QEV_GDN}:
            from qev_engine import main
        elif os.environ.get("UNSLOTH_IMAGE") in {TRAIN_CLEF2, TRAIN_CLEF2_GDN}:
            from clef2_engine import main
        elif os.environ.get("UNSLOTH_IMAGE") in {TRAIN_GAVEL, TRAIN_GAVEL_GDN}:
            from gavel_engine import main
        else:
            from decision_engine import main
    else:
        from engine_unsloth import main

    main()
