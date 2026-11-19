import json
import tempfile
import time
from pathlib import Path

import httpx
from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone

from sandbox import packages
from sandbox.protocol import FramingError, HeaderReader, header_bytes


class RuntimeUnavailableError(ValueError):
    pass


def execute_jsonl(
    *, manifest, records, directory, entrypoint, files, parameters, receipt, progress
):
    if not settings.SANDBOX_URL or not settings.SANDBOX_TOKEN:
        raise RuntimeUnavailableError("The isolated sandbox is not configured.")
    if manifest["runtime"] != packages.runtime_id():
        raise RuntimeUnavailableError(
            "The pinned runtime is unavailable. Save a new package revision with the advertised sandbox runtime identity."
        )
    started, checkpoint, stage = time.monotonic(), time.monotonic(), None
    timings = {}

    def phase(next_stage):
        nonlocal stage, checkpoint
        now = time.monotonic()
        if stage:
            timings[stage] = round(timings.get(stage, 0) + now - checkpoint, 4)
        checkpoint, stage = now, next_stage
        receipt["runtime"] = {
            **receipt.get("runtime", {}),
            "backend": "sandbox",
            "identity": manifest["runtime"],
            "stage": stage,
            "stage_seconds": dict(timings),
            "seconds": round(now - started, 4),
        }
        if not progress():
            raise RuntimeUnavailableError(
                "Publication was cancelled; the sandbox request is closing."
            )

    with tempfile.TemporaryDirectory(dir=directory, prefix="script-") as scratch:
        root = Path(scratch)
        payload = root / "package.json"
        payload.write_text(json.dumps(files, ensure_ascii=False))
        if payload.stat().st_size > packages.MAX_PACKAGE_BYTES:
            raise RuntimeUnavailableError("The encoded package exceeds 20 MiB.")
        incoming, output = root / "input.jsonl", root / "output.jsonl"
        phase("input_transfer")
        with incoming.open("wb") as stream:
            for row in records:
                stream.write(
                    (
                        json.dumps(row, ensure_ascii=False, allow_nan=False, cls=DjangoJSONEncoder)
                        + "\n"
                    ).encode()
                )
                if stream.tell() > packages.MAX_OUTPUT_BYTES:
                    raise RuntimeUnavailableError(
                        "The input exceeds 2 GiB. Declare batch_rows for independent rows."
                    )
        header = {
            "mode": "package",
            "input_bytes": incoming.stat().st_size,
            "package_bytes": payload.stat().st_size,
            "runtime": manifest["runtime"],
            "entrypoint": entrypoint,
            "parameters": parameters,
            "limits": manifest.get("limits", {}),
        }

        def body():
            yield header_bytes(header)
            for path in (payload, incoming):
                with path.open("rb") as stream:
                    while chunk := stream.read(64 * 1024):
                        yield chunk

        reader = HeaderReader()
        try:
            receipt["submission_started_at"] = timezone.now().isoformat()
            if not progress():
                raise RuntimeUnavailableError(
                    "Publication was cancelled before sandbox submission."
                )
            with (
                httpx.stream(
                    "POST",
                    f"{settings.SANDBOX_URL}/v1/run",
                    content=body(),
                    headers={"Authorization": f"Bearer {settings.SANDBOX_TOKEN}"},
                    timeout=httpx.Timeout(1350, connect=5),
                    follow_redirects=False,
                ) as response,
                output.open("wb") as stream,
            ):
                if response.status_code != 200:
                    detail = ""
                    if response.status_code == 400:
                        body = bytearray()
                        for chunk in response.iter_bytes():
                            body.extend(chunk)
                            if len(body) > 4096:
                                break
                        if len(body) <= 4096:
                            try:
                                message = json.loads(body).get("error")
                                if isinstance(message, str):
                                    detail = " " + message[:1000]
                            except (ValueError, AttributeError):
                                pass
                    raise RuntimeUnavailableError(
                        f"The sandbox returned HTTP {response.status_code}.{detail} No script was replayed."
                    )
                for chunk in response.iter_bytes():
                    pending = reader.feed(chunk)
                    while reader.header is not None and "progress" in reader.header:
                        phase("script_execution")
                        reader = HeaderReader()
                        pending = reader.feed(pending)
                    if stream.tell() + len(pending) > packages.MAX_OUTPUT_BYTES:
                        raise RuntimeUnavailableError("The sandbox output exceeds 2 GiB.")
                    stream.write(pending)
                result = reader.finish()
            receipt["exit_code"] = result.get("exit_code")
            receipt["runtime"].update(result.get("runtime") or {})
            receipt["runtime"]["execution_seconds"] = result.get("seconds")
            (directory / "stdout.log").write_text(result.get("stdout", ""))
            (directory / "stderr.log").write_text(result.get("error", ""))
            if not result.get("ok"):
                progress()
                raise RuntimeUnavailableError(result.get("error") or "The sandbox package failed.")
            phase("output_reading")
            with output.open("rb") as rows:
                for line in iter(lambda: rows.readline(4 * 1024 * 1024 + 1), b""):
                    if len(line) > 4 * 1024 * 1024:
                        raise RuntimeUnavailableError("An output row exceeds 4 MiB.")
                    row = json.loads(line)
                    if not isinstance(row, dict) or len(row) > 200:
                        raise RuntimeUnavailableError(
                            "Every output line must be an object with at most 200 columns."
                        )
                    json.dumps(row, allow_nan=False)
                    yield row
            phase("completed")
        except (httpx.TransportError, FramingError) as exc:
            raise RuntimeUnavailableError(
                "The sandbox result is unconfirmed. No script was replayed."
            ) from exc
