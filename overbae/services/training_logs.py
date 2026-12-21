import asyncio
import logging

import modal

logger = logging.getLogger(__name__)
MAX_ENTRIES = 200
MAX_BYTES = 65536


def context(job):
    events = list(job.events.order_by("-created_at", "-id")[: MAX_ENTRIES + 1])
    output = "\n".join(event.message for event in reversed(events[:MAX_ENTRIES]) if event.message)
    call_id = job.remote_job_id.rsplit(":", 1)[-1] if job.remote_job_id else ""
    if not call_id and job.preparation_id:
        call_id = job.preparation.remote_id
    return {
        "output": output,
        "truncated": len(events) > MAX_ENTRIES,
        "status": job.status,
        "call_id": call_id if call_id.startswith("fc-") else "",
    }


async def snapshot(value):
    result = {key: value[key] for key in ("output", "truncated", "status")}
    result["unavailable"] = False
    if value["call_id"]:
        try:
            async with asyncio.timeout(10):
                call = modal.FunctionCall.from_id(value["call_id"])
                entries = [entry async for entry in call.logs.tail.aio(entries=MAX_ENTRIES + 1)]
            result["truncated"] |= len(entries) > MAX_ENTRIES
            worker = "".join(entry.message for entry in entries[-MAX_ENTRIES:])
            result["output"] = "\n".join(part for part in (result["output"], worker) if part)
        except Exception:
            logger.warning(
                "Training log read failed for provider call %s", value["call_id"], exc_info=True
            )
            result["unavailable"] = True
    encoded = result["output"].encode("utf-8")
    result["truncated"] |= len(encoded) > MAX_BYTES
    result["output"] = encoded[-MAX_BYTES:].decode("utf-8", errors="ignore")
    return result
