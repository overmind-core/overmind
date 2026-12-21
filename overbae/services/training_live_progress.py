import json
import logging

import modal

logger = logging.getLogger(__name__)


class StepDecoder:
    def __init__(self):
        self.buffer = ""

    def feed(self, message):
        self.buffer += message
        lines = self.buffer.split("\n")
        self.buffer = lines.pop()[-65536:]
        for line in lines:
            # tqdm writes carriage-return updates without a newline before worker records.
            _, marker, payload = line.partition("BT_PROGRESS ")
            if not marker:
                continue
            try:
                record = json.loads(payload)
            except (ValueError, TypeError):
                continue
            if not isinstance(record, dict):
                continue
            step, total = record.get("step"), record.get("total_steps")
            if type(step) is int and type(total) is int and 0 <= step <= total and total > 0:
                yield {"step": step, "total_steps": total}


async def stream(call_id):
    decoder = StepDecoder()
    try:
        call = modal.FunctionCall.from_id(call_id)
        async for entry in call.logs.stream.aio(timeout=20):
            for progress in decoder.feed(entry.message):
                yield progress
    except Exception:
        logger.warning(
            "Live training progress unavailable for provider call %s", call_id, exc_info=True
        )
