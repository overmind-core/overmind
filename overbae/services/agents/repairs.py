from overbae.models import AgentAction


def attempts(task):
    """Derive repair decisions from the ordered action journal so worker restarts retain the allowance."""
    outstanding = {}
    history = []
    for action in (
        AgentAction.objects.filter(run__task=task)
        .only("id", "operation", "state", "result")
        .order_by("run__step")
    ):
        result = action.result
        if action.state == "succeeded":
            outstanding = {k: v for k, v in outstanding.items() if k[0] != action.operation}
            if action.operation != "inspect_receipt" and (result.get("plan") or {}).get(
                "fingerprint"
            ):
                outstanding.pop(("finish", "missing_evidence", "proposal"), None)
            continue
        if action.state != "failed":
            continue
        code = result.get("code")
        field = result.get("field", "")
        detail = result.get("error", "")
        if action.operation == "finish" and detail in {
            f"Completion requires retained {kind} evidence"
            for kind in ("proposal", "artifact", "execution", "workflow inspection")
        }:
            code, field = (
                "missing_evidence",
                detail.removeprefix("Completion requires retained ").removesuffix(" evidence"),
            )
        # Older action receipts retained the Pydantic diagnostic without separate type and field.
        if not code and ": String should have at most " in detail:
            code, field = "string_too_long", detail.split(":", 1)[0]
        if not result.get("invalid_arguments") and code not in {
            "no_pending_work",
            "missing_evidence",
            "literal_error",
            "string_too_long",
            "too_long",
            "missing",
            "extra_forbidden",
        }:
            continue
        key = (
            (action.operation, "arguments", "")
            if result.get("invalid_arguments")
            else (action.operation, code, field)
        )
        previous = outstanding.get(key)
        history.append(
            {
                "action": str(action.pk),
                "operation": action.operation,
                "code": code,
                "field": field,
                "previous": previous,
                "disposition": "repeated" if previous else "repair",
                "diagnostic": detail,
            }
        )
        outstanding[key] = str(action.pk)
    return history
