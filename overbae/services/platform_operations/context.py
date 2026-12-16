from typing import Literal

from pydantic import Field

from overbae.core.errors import InputValidationError
from overbae.core.utils import fingerprint
from overbae.services.agents import context, tasks
from overbae.services.platform_operations.catalogue import encoded_at
from overbae.services.platform_operations.contracts import Arguments, Operation, Result


class Read(Arguments):
    task_version: int = Field(ge=0)
    authority_revision: int = Field(ge=1)
    plan_revision: int = Field(ge=0)
    section: Literal[
        "goal",
        "authority",
        "assignment",
        "obligations",
        "inputs",
        "accepted_inputs",
        "pending_native",
        "procedures",
    ]
    value_path: str = Field(default="", max_length=600)
    offset: int = Field(default=0, ge=0)
    item_offset: int = Field(default=0, ge=0)
    item_limit: int = Field(default=50, ge=1, le=100)
    limit: int = Field(default=4000, ge=1, le=8000)
    fingerprint: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


class Page(Result):
    section: str
    fingerprint: str
    content: str
    offset: int
    next_offset: int | None
    selection: dict


def read(caller, args):
    if caller.task is None:
        raise InputValidationError("Context readback requires the current task")
    if args.offset and args.fingerprint is None:
        raise InputValidationError("Context continuation requires its content fingerprint")
    tasks.require_active(caller.task)
    versions = context.versions(caller.task)
    if any(getattr(args, key) != value for key, value in versions.items()):
        raise InputValidationError("The context revision changed; use the current decision handle")
    encoded = encoded_at(
        context.section(
            caller, args.section, item_offset=args.item_offset, item_limit=args.item_limit
        ),
        args.value_path,
    )
    stamp = fingerprint(encoded)
    if args.fingerprint is not None and args.fingerprint != stamp:
        raise InputValidationError("The context section changed; restart its readback")
    end = args.offset + args.limit
    return {
        "section": args.section,
        "fingerprint": stamp,
        "content": encoded[args.offset : end],
        "offset": args.offset,
        "next_offset": end if end < len(encoded) else None,
        "selection": args.model_copy(update={"fingerprint": stamp}).model_dump(mode="json"),
    }


def reopen(caller, result):
    return read(caller, Read.model_validate(result["selection"]))


OPERATIONS = (
    Operation(
        "inspect_task_context",
        "Reopen this task's current authority, assignment, obligations, inputs and pending effect identities. Use the revision-pinned continuation handle, JSON Pointer and offset; subsequent pages require the returned fingerprint.",
        Read,
        read,
        Page,
        audience="catalogue",
        source_evidence=False,
        project_saved_read=reopen,
    ),
)
