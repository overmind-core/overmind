import json
import sys
from pathlib import Path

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

if __name__ == "__main__":
    request, output = Path(sys.argv[1]), Path(sys.argv[2])
    payload = json.loads(request.read_text())
    if payload.get("objective") in DECISION_OBJECTIVES:
        if payload.get("stack") == TRAIN_KEV:
            from prepare_kev import prepare
        elif payload.get("stack") in {TRAIN_QEV, TRAIN_QEV_GDN}:
            from prepare_qev import prepare
        elif payload.get("stack") in {TRAIN_CLEF2, TRAIN_CLEF2_GDN}:
            from prepare_clef2 import prepare
        elif payload.get("stack") in {TRAIN_GAVEL, TRAIN_GAVEL_GDN}:
            from prepare_gavel import prepare
        else:
            from prepare_native_training import prepare

        prepare(request, output)
    else:
        from preprocess import run
        from pretok import pretok_row
        from transformers import AutoTokenizer

        run(request, output, AutoTokenizer.from_pretrained, pretok_row)
