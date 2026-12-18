import json

from agent_runtime.hermes import stall_guards
from agent_runtime.observations import compact
from agent_runtime.tool_contract import argument_limits
from overbae.core.utils import fingerprint

PACKET_BYTES = 56_000


def size(value):
    return len(json.dumps(value, default=str, ensure_ascii=True).encode())


def readback(operation, identifier, result, arguments):
    if result.get("unavailable"):
        return None
    if operation == "inspect_receipt" and result.get("id"):
        params = arguments.get("validated_parameters") or arguments.get("parameters") or {}
        return {
            "action": result["id"],
            **{
                k: params[k]
                for k in ("offset", "limit", "value_path", "value_offset", "output_reference")
                if params.get(k) is not None
            },
            **(
                {"output_reference": result["inspection"]["reference"]}
                if result.get("inspection", {}).get("reference")
                else {}
            ),
            **(
                {"value_path": "/rows/0"}
                if params.get("limit") == 1 and (result.get("page") or {}).get("rows")
                else {}
            ),
            **(
                {"value_path": ""}
                if isinstance(result.get("page"), dict)
                and not result["page"].get("rows")
                and "next_receipt_offset" not in result["page"]
                and size(result["page"]) > 4200
                else {}
            ),
            # A compacted page reopened at its original width produces the same preview.
            **({"limit": 1} if "next_receipt_offset" in (result.get("page") or result) else {}),
        }
    return {"action": identifier}


def row_observation(value, limit, reference, field):
    rows = value[field]
    start = reference.get("offset", 0)
    preview = {
        "compacted": True,
        "returned_rows": value.get("returned_rows", len(rows)),
        "inspect_receipt": {**reference, "limit": 1},
        field: [],
    }
    for key, cursor in value.items():
        if key.startswith("next_") and key != "next_receipt_offset":
            preview[key] = cursor
    if size(preview) > limit:
        return None
    for row in rows:
        seen = [*preview[field], row]
        candidate = {**preview, field: seen}
        offset = (
            start + len(seen)
            if len(seen) < preview["returned_rows"]
            else value.get("next_receipt_offset")
        )
        if offset is not None:
            candidate["inspect_receipt"] = {
                "action": reference["action"],
                "offset": offset,
                "limit": len(seen),
            }
        else:
            candidate["inspect_receipt"] = reference
        if size(candidate) <= limit:
            preview = candidate
            continue
        if preview[field] or not isinstance(row, dict):
            break
        fields = {}
        for key, item in sorted(row.items(), key=lambda pair: size(pair[1])):
            if size({**preview, field: [{**fields, key: item}]}) <= limit:
                fields[key] = item
                continue
            path = f"/{field}/0/" + key.replace("~", "~0").replace("/", "~1")
            pointer = {"value_path": path}
            if isinstance(item, dict):
                pointer["keys"] = list(item)[:12]
            elif isinstance(item, list):
                pointer["items"] = len(item)
            if size({**preview, field: [{**fields, key: pointer}]}) <= limit:
                fields[key] = pointer
        preview[field].append(fields)
        break
    for key in (
        "cell",
        "trace_id",
        "total",
        "score_count",
        "fingerprint",
        "has_more",
        "columns",
        "omitted_values",
        "projection_notice",
    ):
        if key in value and size({**preview, key: value[key]}) <= limit:
            preview[key] = value[key]
    return preview


def fit_text(text, limit, render):
    # A character cursor must advance by exactly the prefix that survived JSON escaping.
    low, high = 0, min(len(text), limit)
    while low < high:
        end = (low + high + 1) // 2
        if size(render(text[:end])) <= limit:
            low = end
        else:
            high = end - 1
    return render(text[:low]) if low else None


def content_observation(value, limit):
    content = value.get("content")
    if not isinstance(content, dict) or not isinstance(content.get("text"), str):
        for field in ("result", "page", "current_resource"):
            if isinstance(value.get(field), dict):
                envelope = {key: value[key] for key in ("id", "operation", "state") if key in value}
                envelope.update({field: {}, "compacted": True})
                reduced = content_observation(value[field], limit - size(envelope))
                if reduced is not None:
                    return {**envelope, field: reduced}
        return None
    if not all(key in content for key in ("offset", "next_offset", "total_chars", "readback")):
        return None
    content = {
        **content,
        "readback": {**content["readback"], "parameters": dict(content["readback"]["parameters"])},
    }
    reduced = {
        key: value[key]
        for key in (
            "reference",
            "action",
            "sha256",
            "size",
            "kind",
            "name",
            "state",
            "media_type",
            "execution",
            "error",
            "reason",
            "code",
        )
        if key in value
    }
    reduced.update(content=content, compacted=True)
    if size(reduced) <= limit:
        return reduced

    original = dict(content["readback"]["parameters"])

    def render(prefix):
        content["text"] = prefix
        content["next_offset"] = content["offset"] + len(prefix)
        params = content["readback"]["parameters"]
        reduced["continue_read"] = {
            "operation": content["readback"]["operation"],
            "parameters": {**original, "offset": content["next_offset"]},
        }
        params["limit"] = len(prefix)
        return reduced

    if fitted := fit_text(content["text"], limit, render):
        return fitted
    content["readback"]["parameters"] = original
    handle = {"compacted": True, "readback": content["readback"]}
    for key in ("state", "error", "reason", "execution"):
        if key in reduced:
            item = compact(reduced[key], text_limit=240, items=2)
            if size({**handle, key: item}) <= limit:
                handle[key] = item
    return handle if size(handle) <= limit else {"compacted": True}


def observed(value, limit, reference=None, *, operation=None):
    if (
        operation == "inspect_task_context"
        and isinstance(value.get("content"), str)
        and size(value) > limit
    ):

        def section(prefix):
            return {
                **value,
                "content": prefix,
                "next_offset": value["offset"] + len(prefix),
                "compacted": True,
            }

        if part := fit_text(value["content"], limit, section):
            return part
    if (
        operation == "inspect_receipt"
        and isinstance(reference, dict)
        and isinstance(value, dict)
        and isinstance(value.get("value_chunk"), str)
    ):
        selected = {
            k: v
            for k, v in value.items()
            if k not in {"page", "current_resource", "inspect_receipt"}
        }
        if size(selected) <= limit:
            return selected

        def fragment(prefix):
            offset = selected["value_offset"] + len(prefix)
            return {
                **selected,
                "value_chunk": prefix,
                "next_value_offset": offset,
                "inspect_receipt": {
                    **reference,
                    "value_path": selected["value_path"],
                    "value_offset": offset,
                },
                "compacted": True,
            }

        if fitted := fit_text(selected["value_chunk"], limit, fragment):
            return fitted
        value = selected
    if size(value) <= limit:
        return value
    if isinstance(value, dict):
        reduced = content_observation(value, limit)
        if reduced is not None:
            return reduced
    if isinstance(reference, dict) and isinstance(value, dict):
        from overbae.services.platform_operations import (
            OPERATIONS,
        )  # Native readers use these projections.

        name = value.get("operation") if operation == "inspect_receipt" else operation
        reader = OPERATIONS.get(name)
        collection = reader.receipt_collection if reader else None
        page = value.get("page", value)
        if (
            collection
            and isinstance(page, dict)
            and page.get(collection)
            and isinstance(page[collection], list)
        ):
            envelope = (
                {k: value[k] for k in ("id", "operation", "state") if k in value}
                if page is not value
                else {}
            )
            budget = limit - size({**envelope, "page": {}}) if envelope else limit
            preview = row_observation(page, budget, reference, collection)
            if preview is not None:
                if envelope:
                    handle = preview.pop("inspect_receipt")
                    return {**envelope, "page": preview, "inspect_receipt": handle}
                return preview
        for field in ("rows", "preview_rows"):
            if isinstance(value.get(field), list):
                preview = row_observation(value, limit, reference, field)
                if preview is not None:
                    return preview
    result = compact(value, text_limit=240, items=5)
    if size(result) > limit:
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                candidate = compact(item, text_limit=120, items=2)
                if size({**result, key: candidate}) < limit - 150:
                    result[key] = candidate
        else:
            result = {"items": len(value)} if isinstance(value, list) else {}
    if not isinstance(result, dict):
        result = {"preview": result}
    marker = {"compacted": True}
    if isinstance(reference, str) and len(reference) <= 128:
        marker["inspect_receipt"] = {"action": reference}
    elif isinstance(reference, dict):
        marker["inspect_receipt"] = reference
    if reference and isinstance(value, dict):
        source = value.get("result", value)
        if isinstance(source, dict):
            page = source.get("page", source)
            capture = page.get("capture") if isinstance(page, dict) else None
            if isinstance(capture, dict) and capture.get("operation") == "capture_selection":
                params = capture.get("parameters") or {}
                if params.get("selection") and params.get("model_actions"):
                    next_call = {
                        "operation": "capture_selection",
                        "parameters": {"selection": params["selection"]},
                    }
                    if size({**marker, "capture": next_call}) <= limit:
                        marker["capture"] = next_call
    return {**result, **marker} if size({**result, **marker}) <= limit else marker


def tool_lookup(page, budget):
    if size(page) <= budget:
        return page
    if "ids" in page:
        tools = [{"id": identifier} for identifier in page["ids"]]
    else:
        tools = page.get("tools", [])
    if len(tools) == 1 and "schema_chunk" in tools[0]:
        excerpt = dict(tools[0])
        while len(excerpt["schema_chunk"]) > 1 and size({"tools": [excerpt]}) > budget:
            excerpt["schema_chunk"] = excerpt["schema_chunk"][
                : (len(excerpt["schema_chunk"]) + 1) // 2
            ]
            excerpt["next_schema_offset"] = excerpt["schema_offset"] + len(excerpt["schema_chunk"])
        return {"tools": [excerpt]}
    if len(tools) == 1 and "input_schema" in tools[0]:
        target = tools[0]
        schema = target["input_schema"]
        exact = {"tools": [{"id": target["id"], "input_schema": schema}]}
        if size(exact) <= budget:
            return exact
        required = schema.get("required", [])
        properties = schema.get("properties", {})
        summary = {
            "required": required,
            "optional": [name for name in properties if name not in required],
            "lookup": {"tool_id": target["id"], "schema_path": "/input_schema"},
        }
        if size(summary) > budget:
            summary.pop("optional")
        if size(summary) > budget:
            return {"lookup": {"tool_id": target["id"], "schema_path": "/input_schema/required"}}
        limits = {
            key: constraints
            for key, value in properties.items()
            if (constraints := argument_limits(value, schema.get("$defs")))
        }
        if limits and size({**summary, "constraints": limits}) <= budget:
            summary["constraints"] = limits
        return summary
    ids = []
    for tool in tools:
        if size(ids + [tool["id"]]) > budget - 120:
            break
        ids.append(tool["id"])
    omitted = len(tools) - len(ids)
    end = page.get("next_offset")
    if end is None:
        end = page.get("total", 0)
    return {
        "ids": ids,
        "total": page.get("total", 0),
        "next_offset": end - omitted if omitted else page.get("next_offset"),
    }


def discovery_index(result, offset=0, limit=10):
    collection = result.get("collection")
    if collection in {"bots", "dataset_versions", "evaluation_sets", "models"}:
        entries = result.get(collection, [])
        end = offset + limit
        return {
            "collection": collection,
            "offset": result.get("offset", 0),
            "next_offset": result.get("next_offset"),
            collection: entries[offset:end],
            "next_receipt_offset": end if end < len(entries) else None,
        }
    return {
        **{key: result[key] for key in ("collection", "offset", "next_offset") if key in result},
        "lookup": "Call discover with collection and offset to read exact IDs for bots, dataset_versions, evaluation_sets or models.",
        "bots": [
            {"id": b["id"], "name": b["name"], "goal": b.get("goal", "")[:500]}
            for b in result.get("bots", [])
        ],
        "dataset_versions_returned": len(result.get("dataset_versions", [])),
        "evaluation_sets_returned": len(result.get("evaluation_sets", [])),
        "model_entries_returned": len(result.get("models", [])),
    }


def call_signature(arguments):
    return fingerprint(
        {
            key: value
            for key, value in arguments.items()
            if key not in {"handled_inputs", "validated_parameters"}
        }
    )


def read_progress(action, parameters, result):
    # Observation times and receipt identifiers change even when source evidence is identical.
    evidence = {k: v for k, v in result.items() if k not in {"observed_at", "selection", "receipt"}}
    capture = evidence.get("capture", {})
    params = capture.get("parameters") if isinstance(capture, dict) else None
    if isinstance(params, dict) and params.get("selection") == str(action.pk):
        evidence["capture"] = {
            **capture,
            "parameters": {k: v for k, v in capture["parameters"].items() if k != "selection"},
        }
    version = action.run.packet["version"]
    selected = action.arguments.get("validated_parameters", parameters)
    if action.operation in {"inspect_task_context", "inspect_handoff"}:
        transport = {"limit"}
        if action.operation == "inspect_task_context":
            transport.update(
                {"fingerprint", "task_version", "authority_revision", "plan_revision", "item_limit"}
            )
        selected = {key: value for key, value in selected.items() if key not in transport}
        if action.operation == "inspect_handoff" and evidence.get("next_read"):
            handle = evidence["next_read"]
            evidence["next_read"] = {
                **handle,
                "parameters": {
                    key: value for key, value in handle["parameters"].items() if key != "limit"
                },
            }
    request = fingerprint([version, action.operation, selected])
    signature = fingerprint(evidence)
    history = type(action).objects.filter(
        run__task_id=action.run.task_id, state="succeeded", run__step__lt=action.run.step
    )
    previous = (
        history.filter(retained__observation__request=request)
        .order_by("-run__step")
        .values("pk", "retained__observation__signature", "retained__observation__count")
        .first()
    )
    unchanged = previous is not None and previous["retained__observation__signature"] == signature
    last = (
        history.filter(run__step=action.run.step - 1)
        .values_list("retained__observation", flat=True)
        .first()
        or {}
    )
    streak = last.get("unchanged_reads", 0) if last.get("version") == version else 0
    recent = last.get("recent_revisits", []) if last.get("version") == version else []
    progress = {
        "version": version,
        "call": call_signature(action.arguments),
        "batch_unchanged": unchanged and streak >= action.run.call_metrics.get("call_index", 0),
        "request": request,
        "signature": signature,
        "unchanged_reads": streak + 1 if unchanged else 0,
        "recent_revisits": [*recent[-5:], unchanged],
    }
    if unchanged:
        progress.update(
            count=(previous["retained__observation__count"] or 1) + 1,
            previous=str(previous["pk"]),
            next_action="This read returned the same evidence as its previous receipt.",
        )
    action.retained = {**action.retained, "observation": progress}
    action.save(update_fields=["retained"])
    return progress


def repeated_calls(history, version, available):
    repeats = {}
    seen = set()
    for action in reversed(history):
        if action.result.get("code") in {"unchanged_read", "repeated_failure"}:
            break
        if entry := action.retained.get("observation"):
            seen.add(entry.get("call"))
            key, group, count = entry["request"], "repeated_reads", entry.get("count", 1)
        elif entry := action.retained.get("failure"):
            key, group, count = entry["signature"], "repeated_failures", entry["exact"]
        else:
            break
        if entry.get("version") != version:
            break
        if key in seen:
            continue
        seen.add(key)
        if count < stall_guards.NO_PROGRESS_WARN_AFTER or action.operation not in available:
            continue
        entries = repeats.setdefault(group, [])
        if len(entries) < 5:
            entries.append(
                {"operation": action.operation, "action": str(action.pk), "count": count}
            )
    return repeats


def compact_operations(descriptors, budget):
    if size(descriptors) <= budget:
        return descriptors
    entries = []
    for descriptor in descriptors:
        required = descriptor.get("required", [])
        optional = descriptor.get(
            "optional", [key for key in descriptor.get("parameters", {}) if key not in required]
        )
        entry = {"name": descriptor["name"]}
        if "required" in descriptor or "parameters" in descriptor:
            entry["required"] = required
        if optional:
            entry["optional"] = optional
        entries.append(entry)
    remaining = budget - size(entries)
    if remaining >= 0:
        for entry, descriptor in zip(entries, descriptors, strict=True):
            constraints = descriptor.get("constraints") or {
                name: limits
                for name, schema in descriptor.get("parameters", {}).items()
                if (limits := argument_limits(schema))
            }
            if constraints:
                cost = size({**entry, "constraints": constraints}) - size(entry)
                if cost <= remaining:
                    entry["constraints"] = constraints
                    remaining -= cost
        return entries
    result = []
    for entry in entries:
        entry.pop("optional", None)
        if size([*result, entry]) <= budget:
            result.append(entry)
    return result


def compact_handoff(item, budget):
    if size(item) <= budget:
        return item
    outcome = item.get("result", {})
    result = {
        k: outcome[k]
        for k in ("state", "reason", "handoff_read", "completion", "model_calls")
        if k in outcome
    }
    row = {k: item[k] for k in ("id", "state", "agent") if k in item}
    row["result"] = result
    if produced := outcome.get("produced"):
        result["produced"] = []
        result["omitted_outputs"] = len(produced)
        for item in reversed(produced):
            handle = {k: item[k] for k in ("action", "operation", "evidence")}
            result["produced"].insert(0, handle)
            if size(row) > budget:
                result["produced"].pop(0)
                break
            result["omitted_outputs"] -= 1
    if records := outcome.get("cited_records"):
        result["cited_records"] = []
        result["omitted_records"] = len(records)
        for record in records:
            result["cited_records"].append(record)
            if size(row) > budget:
                result["cited_records"].pop()
                break
            result["omitted_records"] -= 1
    sources = outcome.get("sources", [])
    if sources:
        result.update(sources=[], omitted_sources=len(sources))
        for source in sources:
            handle = {k: source[k] for k in ("operation", "action", "cited") if k in source}
            if "evidence" in source:
                handle["evidence"] = observed(source["evidence"], max(100, budget // 3))
            result["sources"].append(handle)
            if size(row) > budget:
                handle.pop("evidence", None)
            if size(row) > budget:
                result["sources"].pop()
                break
            result["omitted_sources"] -= 1
        if outcome.get("summary") and (space := budget - size(row) - 20) > 32:
            excerpt = compact(outcome["summary"], text_limit=space // 6)
            if size(excerpt) <= space:
                result["summary"] = excerpt
        return row
    finding = outcome.get("finding") or {}
    citations = outcome.get("evidence") or (
        [f"action:{finding['action']}"] if finding.get("action") else []
    )
    if not citations:
        citations = [
            f"action:{s['action']}" for s in outcome.get("source_evidence", []) if s.get("action")
        ]
    if citations:
        result["evidence"] = []
        for citation in citations:
            result["evidence"].append(citation)
            if size(row) + 32 > budget:
                result["evidence"].pop()
                break
        result["omitted_evidence"] = len(citations) - len(result["evidence"])
        if outcome.get("summary") and (space := budget - size(row) - 20) > 32:
            preview = compact(outcome["summary"], text_limit=space // 6)
            if size(preview) <= space:
                result["summary"] = preview
        return row
    # Preserve completed findings and artifact references within the owning task's envelope.
    if "handoff_read" not in result:
        row["result"] = observed(outcome, max(64, budget - size(row)))
    return row


def compact_plan(plan, budget):
    own = next(
        (item for item in plan["assignments"] if item["key"] == plan["your_assignment"]), None
    )
    owned = {item["key"] for item in own.get("obligation_ids", [])} if own else set()
    result = {
        "revision": plan["revision"],
        "your_assignment": plan["your_assignment"],
        "inspect_plan": {"operation": "inspect_plan"},
        "assignments": [],
        "obligations": [],
    }
    for field in ("controlled_assignments", "accepted_prerequisites"):
        values = plan[field]
        if values:
            result[f"omitted_{field}"] = len(values)
    entries = [(field, item) for field in ("assignments", "obligations") for item in plan[field]]
    entries.sort(
        key=lambda pair: (
            pair[1]["key"] != plan["your_assignment"]
            if pair[0] == "assignments"
            else pair[1]["key"] not in owned
        )
    )
    for field in ("assignments", "obligations"):
        result[f"omitted_{field}"] = len(plan[field])
    for field, item in entries:
        minimal = {
            key: item[key]
            for key in (
                "key",
                "revision",
                "state",
                "required",
                "output_kind",
                "dependency",
                "last_validation",
            )
            if key in item
        }
        result[field].append(minimal)
        result[f"omitted_{field}"] -= 1
        if size(result) > budget:
            result[field].pop()
            result[f"omitted_{field}"] += 1
    for field, item in entries:
        for index, retained in enumerate(result[field]):
            if retained["key"] == item["key"]:
                result[field][index] = item
                if size(result) > budget:
                    result[field][index] = retained
                break
    return result


def resolve_action(row, expand):
    if expand is not None and "result" not in row:
        row["result"] = expand(row["id"])
    return row


def fits(context, limit, expand):
    total = size(context)
    if expand is None or total > limit:
        return total <= limit
    for row in reversed(context.get("actions", ())):
        if "result" not in row:
            resolve_action(row, expand)
            # On a nonempty JSON object the member separator replaces the two braces.
            total += size({"result": row["result"]})
            if total > limit:
                return False
    return True


def compact_packet(context, limit=PACKET_BYTES, *, expand=None):
    if fits(context, limit, expand):
        return context
    # Protect the control fields and available tools while shrinking each independent history.
    result = {}
    for key, value in context.items():
        if key == "objective" and isinstance(value, str):
            budget = min(4000, limit // 4)
            length = min(len(value), budget)
            goal = compact(value, text_limit=length)
            while size(goal) > budget and length > 1:
                length //= 2
                goal = compact(value, text_limit=length)
            result[key] = goal
        elif key in {"prior_artifacts", "source_bindings"}:
            result[key] = value if size(value) <= limit // 12 else value[:1]
        elif key == "available_bots":
            roster = []
            for bot in value:
                identity = {k: bot[k] for k in ("id", "name", "specialty", "writes") if k in bot}
                if size([*roster, identity]) > limit // 8:
                    break
                roster.append(identity)
            result[key] = roster
        elif key == "shared_plan":
            result[key] = compact_plan(value, limit // 4)
        elif key in {"read_recovery", "selected_tool", "execution_limits", "blocked_operation"}:
            result[key] = value
        elif isinstance(value, list):
            result[key] = []
        else:
            result[key] = observed(value, min(1800, limit // max(16, 2 * len(context))))
    callable_names = {op["name"] for op in context.get("operations", [])}
    actions = context.get("actions", [])
    latest = actions[-1] if actions else {}
    if (
        latest.get("operation") in {"search_tools", "describe_operation"}
        and latest.get("state") == "succeeded"
        and not resolve_action(latest, expand)["result"].get("unavailable")
        # The last item in older history can already be a shortened description.
        and (latest["operation"] == "search_tools" or "input_schema" in latest["result"])
    ):
        # A schema excerpt is already paged. Keep its cursor and bytes together on a retry.
        page = latest["result"]
        if latest["operation"] == "describe_operation":
            page = {
                "tools": [{"id": f"native:{page['name']}", "input_schema": page["input_schema"]}]
            }
        page_budget = min(limit // 3, max(0, limit - size(result) - 120))
        row = {"operation": latest["operation"], "result": tool_lookup(page, page_budget)}
        if size(result) + size(row) + 32 <= limit:
            result["actions"] = [row]
            for prior in reversed(actions[:-1]) if "inspect_receipt" in callable_names else ():
                if (
                    prior.get("operation") not in callable_names
                    or prior.get("operation") == "search_tools"
                    or prior.get("state") != "succeeded"
                    or resolve_action(prior, expand).get("result", {}).get("unavailable")
                ):
                    continue
                handle = {"operation": prior["operation"], "id": prior["id"]}
                if size(result) + size(handle) + 32 <= limit:
                    budget = min(1200, (limit - size(result)) // 3)
                    preview = {**handle, "result": observed(prior["result"], budget, prior["id"])}
                    result["actions"].insert(0, preview if size(preview) <= budget else handle)
                break
    if "operations" in context:
        descriptors = context["operations"]
        ceiling = min(limit // 3, max(0, limit - size(result) - 100))
        entries = compact_operations(descriptors, ceiling)
        result["operations"] = entries
        if len(entries) < len(descriptors):
            result["omitted_operations"] = len(descriptors) - len(entries)
    keys = [
        k
        for k, v in context.items()
        if isinstance(v, list) and v and k != "operations" and not result[k]
    ]
    remaining = max(0, limit - size(result) - len(keys) * 32)
    priorities = {
        "completed_work": 4,
        "source_evidence": 4,
        "shared_sources": 4,
        "operations": 4,
        "actions": 4,
        "children": 5,
        "predecessors": 4,
        "messages": 2,
    }
    shares = sum(priorities.get(k, 1) for k in keys)
    for key in keys:
        budget = remaining * priorities.get(key, 1) // max(1, shares)
        values = context[key]
        items = []
        for item in reversed(values):
            if key == "actions":
                resolve_action(item, expand)
            row_limit = min(budget, max(256, budget // 3))
            if key == "actions" and not items:
                row_limit = min(budget, max(row_limit, 4600))
            if key in {"children", "predecessors"}:
                if not items and item.get("result", {}).get("produced"):
                    row_limit = min(budget, max(row_limit, 2400))
                row = compact_handoff(item, row_limit)
            else:
                reference = (
                    (
                        item.get("result", {}).get("inspect_receipt")
                        or readback(
                            item.get("operation"),
                            item.get("id"),
                            item.get("result", {}),
                            {"parameters": item.get("parameters") or {}},
                        )
                    )
                    if key == "actions"
                    and item.get("state") == "succeeded"
                    and item.get("operation") in callable_names
                    and "inspect_receipt" in callable_names
                    else None
                )
                if reference and size(item) > row_limit:
                    identity = {k: item[k] for k in ("id", "operation", "state") if k in item}
                    start = readback(
                        item["operation"],
                        item["id"],
                        item["result"],
                        {"parameters": item.get("parameters") or {}},
                    )
                    reduced = observed(
                        item["result"],
                        row_limit - size({**identity, "result": {}}),
                        start,
                        operation=item["operation"],
                    )
                    row = {**identity, "result": reduced}
                    if size(row) > row_limit:
                        row = {**identity, "inspect_receipt": start}
                else:
                    row = observed(item, row_limit, reference)
            if (
                key == "actions"
                and item.get("operation") == "discover"
                and "next_offset" in item["result"]
            ):
                page = item["result"]
                # Keep the continuation and receipt together even when the page itself is omitted.
                continuation = {
                    k: page[k]
                    for k in ("collection", "offset", "next_offset", "next_receipt_offset")
                    if k in page
                }
                if (
                    page.get("collection")
                    and row.get("compacted")
                    and "inspect_receipt" in callable_names
                ):
                    # Reopen this saved page at zero; the inventory cursor starts the next page.
                    continuation["read_page"] = {"action": item["id"], "offset": 0}
                row = {
                    **row,
                    "id": item["id"],
                    "operation": "discover",
                    "result": {**(row.get("result") or {}), **continuation},
                }
                if size(row) > budget and not items:
                    row = {"id": item["id"], "operation": "discover", "result": continuation}
            if size([row, *items]) > budget:
                break
            items.insert(0, row)
        result[key] = items
    return result


class ContextCapacityError(ValueError):
    def __init__(self, required, limit, round_id):
        self.required = required
        self.limit = limit
        self.round_id = round_id
        super().__init__(f"Decision context requires {required} bytes, {limit} available")


def distinct_results(rows):
    seen = {}
    entries = []
    for row in reversed(rows):
        key = fingerprint([row["operation"], row.get("parameters"), row["state"], row["result"]])
        if key in seen:
            row = {**row, "result": {"same_result_as": seen[key]}}
        else:
            seen[key] = row["id"]
        entries.append(row)
    return entries[::-1]


def round_preview(rows, budget, names):
    # Spend the cheapest shares first. Unused bytes then go to the larger siblings.
    projected = [{**row, "result": {}} for row in rows]
    remaining = budget - size(projected)
    for count, index in enumerate(sorted(range(len(rows)), key=lambda i: size(rows[i]["result"]))):
        row = rows[index]
        allowance = remaining // (len(rows) - count) + 2
        result, operation = row["result"], row["operation"]
        if size(result) > allowance:
            if operation in {"search_tools", "describe_operation"} and "input_schema" in result:
                result = {
                    "tools": [
                        {"id": f"native:{result['name']}", "input_schema": result["input_schema"]}
                    ]
                }
            if operation in {"search_tools", "describe_operation"} and "tools" in result:
                result = tool_lookup(result, allowance)
            else:
                handle = None
                if (
                    operation in names
                    and "inspect_receipt" in names
                    and row["state"] == "succeeded"
                ):
                    handle = readback(operation, row["id"], result, row)
                result = observed(result, allowance, handle, operation=operation)
            if not result or set(result) == {"compacted"}:
                return None
        projected[index]["result"] = result
        remaining -= size(result) - 2
    return projected if remaining >= 0 else None


def record_page(page):
    rows = page.get("records")
    if not rows or len(rows) < 2 or "row_schema" in page:
        return page
    first = rows[0]
    if not isinstance(first, dict) or not first.get("reference") or not first.get("resource_type"):
        return page
    schema = {"resource_type": first["resource_type"]}
    if "id" in first:
        schema["id"] = "suffix of reference"
    if first.get("manifest_read"):
        read = first["manifest_read"]
        schema["manifest_read"] = {
            **read,
            "parameters": {**read["parameters"], "reference": "<row.reference>"},
        }
    if "related" in first:
        schema["related"] = {}
        for field, ref in first["related"].items():
            if not isinstance(ref, str) or ":" not in ref:
                return page
            schema["related"][field] = ref.partition(":")[0] + ":<facts." + field + ">"
    items = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("reference"), str):
            return page
        item = {key: value for key, value in row.items() if key not in schema}
        if expand_record(item, schema) != row:
            return page
        items.append(item)
    reduced = {**page, "row_schema": schema, "records": items}
    return reduced if size(reduced) < size(page) else page


def expand_record(item, schema):
    row = {**item, "resource_type": schema["resource_type"]}
    if "id" in schema:
        row["id"] = item["reference"].partition(":")[2]
    if "manifest_read" in schema:
        read = schema["manifest_read"]
        row["manifest_read"] = {
            **read,
            "parameters": {**read["parameters"], "reference": item["reference"]},
        }
    if "related" in schema:
        facts = item.get("facts") or {}
        if any(key not in facts for key in schema["related"]):
            return None
        row["related"] = {
            key: ref.partition(":")[0] + ":" + str(facts[key])
            for key, ref in schema["related"].items()
        }
    return row


def restore_pages(rows, history, available):
    # A shortened page advertises another read. Reuse spare space after all sections have had a share.
    sources = {row["id"]: row.get("result") for row in history if "id" in row}
    seen = set()
    for row in reversed(rows):
        preview = row.get("result")
        if not isinstance(preview, dict) or not isinstance(preview.get("content"), dict):
            continue
        identity = preview.get("reference") or preview.get("action")
        if identity:
            if identity in seen:
                continue
            seen.add(identity)
        source = sources.get(row.get("id"))
        if not preview.get("continue_read") or not source:
            continue
        delta = size(source) - size(preview)
        if 0 < delta <= available:
            row["result"] = source
            available -= delta


def packet(context, limit=PACKET_BYTES, *, expand=None):
    inputs = context.get("inputs", {})
    if "continuation" in context:
        inputs = {**inputs, "delivered_ids": [item["id"] for item in inputs.get("items", [])]}
        context = {**context, "inputs": inputs}
    if fits(context, limit, expand):
        return context
    if "continuation" not in context:
        return compact_packet(context, limit, expand=expand)

    actions = context.get("actions", [])
    last = actions[-1].get("round") if actions else None
    tail = [resolve_action(row, expand) for row in actions if last and row.get("round") == last]
    background = {**context, "actions": actions[: -len(tail)] if tail else actions}
    offered = {key: inputs[key] for key in ("offered_ids", "high_water", "has_more")}
    offered.update(delivered_ids=[], items=[])
    protected = {"continuation": context["continuation"], "inputs": offered, "compacted": True}
    if context.get("objective"):
        protected["objective"] = observed(context["objective"], max(100, min(4000, limit // 6)))
    if direction := context.get("latest_direction"):
        protected["latest_direction"] = {
            **direction,
            "text": compact(direction["text"], text_limit=min(4000, limit // 6)),
        }
    for key in (
        "actor",
        "remaining_calls",
        "dataset_versions",
        "decision_feedback",
        "execution_limits",
        "blocked_operation",
        "read_recovery",
        "repeated_reads",
        "repeated_failures",
        "result_readbacks",
    ):
        if context.get(key) and size({**protected, key: context[key]}) <= limit * 0.6:
            protected[key] = context[key]
    for item in inputs.get("items", []):
        if size(protected) + size(item) + 32 <= limit * 0.65:
            offered["items"].append(item)
            offered["delivered_ids"].append(item["id"])
    if context.get("shared_plan"):
        plan = compact_plan(context["shared_plan"], limit // 5)
        if plan and size({**protected, "shared_plan": plan}) <= limit * 0.75:
            protected["shared_plan"] = plan

    if tail:
        budget = limit - size(protected) - 16
        names = {op["name"] for op in context.get("operations", [])}
        if size(tail) > budget:
            tail = distinct_results(tail)
        if (
            len(tail) == 1
            and tail[0]["operation"] == "search_tools"
            and size(tail) + 120 > budget
            and tail[0]["result"].get("tools")
        ):
            # Keep an already-paged schema and the preceding source handle on a small retry.
            excerpt = {"tools": tail[0]["result"]["tools"]}
            if len(excerpt["tools"]) == 1 and "schema_chunk" in excerpt["tools"][0]:
                protected.pop("shared_plan", None)
                protected.pop("actor", None)
                source = next(
                    (
                        row
                        for row in reversed(background["actions"])
                        if row["state"] == "succeeded"
                        and row["operation"] in names
                        and row["operation"] != "search_tools"
                    ),
                    None,
                )
                if source and "inspect_receipt" in names:
                    tail = [
                        {"id": source["id"], "operation": source["operation"]},
                        {**tail[0], "result": excerpt},
                    ]
                    if size(tail) + size(protected) + 16 <= limit:
                        return {**protected, "actions": tail}
                    excerpt_row = {
                        k: v
                        for k, v in tail[-1].items()
                        if k not in {"parameters", "read_progress"}
                    }
                    minimal = {**protected, "actions": [tail[0], excerpt_row]}
                    if size(minimal) <= limit:
                        return minimal
                    tail = tail[1:]
                budget = limit - size(protected) - 16
        batch = tail if size(tail) <= budget else round_preview(tail, budget, names)
        if (
            batch is None
            and len(tail) == 1
            and tail[0]["operation"] == "inspect_task_context"
            and tail[0]["result"].get("selection")
        ):
            page = tail[0]["result"]
            row = {key: tail[0][key] for key in ("id", "operation", "state")}
            row["result"] = observed(
                page, budget - size([row]) - 14, operation="inspect_task_context"
            )
            if row["result"].get("content") and row["result"].get("selection"):
                batch = [row]
        if batch is None:
            reader = context["continuation"]["readback"]
            protected["result_index"] = {
                "count": len(tail),
                "failed": sum(row["state"] == "failed" for row in tail),
                "round_id": last,
                "readback": {
                    "operation": reader["operation"],
                    "parameters": {
                        **reader["parameters"],
                        "section": "results",
                        "round_id": last,
                        "item_limit": 1,
                    },
                },
            }
            batch = []
        protected["actions"] = batch
    reserved = size(protected)
    if reserved > limit:
        raise ContextCapacityError(reserved, limit, last)
    if limit - reserved < 300:
        return protected
    preview = {
        key: value for key, value in background.items() if key not in protected or key == "actions"
    }
    result = compact_packet(preview, limit - reserved - 4, expand=expand)
    older = result.get("actions", [])
    result.update(protected)
    if tail and older:
        result["actions"] = [*older, *protected["actions"]]
    if size(result) > limit and tail:
        result["actions"] = protected["actions"]
    for key in sorted(set(result) - set(protected), key=lambda k: size(result[k]), reverse=True):
        if size(result) <= limit:
            break
        del result[key]
    if available := limit - size(result):
        restore_pages(result.get("actions", []), background["actions"], available)
    return result
