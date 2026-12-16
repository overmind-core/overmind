import json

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
                for k in ("offset", "limit", "value_path", "value_offset")
                if k in params
            },
            **(
                {"value_path": "/rows/0"}
                if params.get("limit") == 1 and (result.get("page") or {}).get("rows")
                else {}
            ),
            **(
                {"value_path": ""}
                if isinstance(result.get("page"), dict)
                and not result["page"].get("rows")
                and size(result["page"]) > 4200
                else {}
            ),
            # A compacted page reopened at its original width produces the same preview.
            **({"limit": 1} if "next_receipt_offset" in (result.get("page") or result) else {}),
        }
    return {"action": identifier}


def row_observation(value, limit, reference, field):
    rows = value[field]
    preview = {
        "compacted": True,
        "returned_rows": len(rows),
        "inspect_receipt": {**reference, "limit": 1},
        field: [],
    }
    if size(preview) > limit:
        return None
    for row in rows:
        if not isinstance(row, dict):
            break
        if size({**preview, field: [*preview[field], row]}) <= limit:
            preview[field].append(row)
            continue
        if preview[field]:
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
        "fingerprint",
        "has_more",
        "columns",
        "omitted_values",
        "projection_notice",
    ):
        if key in value and size({**preview, key: value[key]}) <= limit:
            preview[key] = value[key]
    return preview


def observed(value, limit, reference=None):
    if size(value) <= limit:
        return value
    if isinstance(reference, dict) and isinstance(value, dict):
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
    request = fingerprint(
        [version, action.operation, action.arguments.get("validated_parameters", parameters)]
    )
    signature = fingerprint(evidence)
    history = type(action).objects.filter(
        run__task_id=action.run.task_id, state="succeeded", run__step__lt=action.run.step
    )
    previous = (
        history.filter(retained__observation__request=request)
        .order_by("-run__step")
        .values("pk", "run__step", "retained__observation__signature")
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
        "request": request,
        "signature": signature,
        "consecutive": last.get("consecutive", 1) + 1
        if unchanged and previous["run__step"] == action.run.step - 1
        else 1,
        "unchanged_reads": streak + 1 if unchanged else 0,
        "recent_revisits": [*recent[-5:], unchanged],
    }
    if unchanged:
        progress.update(
            previous=str(previous["pk"]),
            next_action="This read returned the same evidence as its previous receipt.",
        )
    action.retained = {**action.retained, "observation": progress}
    action.save(update_fields=["retained"])
    return progress


def compact_operations(descriptors, budget):
    if size(descriptors) <= budget:
        return descriptors
    entries = []
    for descriptor in descriptors:
        required = descriptor.get("required", [])
        optional = descriptor.get(
            "optional", [key for key in descriptor.get("parameters", {}) if key not in required]
        )
        entry = {"name": descriptor["name"], "required": required}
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
    result = {k: outcome[k] for k in ("state", "reason", "handoff_read") if k in outcome}
    row = {k: item[k] for k in ("id", "state", "agent") if k in item}
    row["result"] = result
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
            for key in ("key", "revision", "state", "required", "output_kind")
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


def compact_packet(context, limit=PACKET_BYTES):
    if size(context) <= limit:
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
        elif key in {"read_recovery", "selected_tool"}:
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
        and not latest["result"].get("unavailable")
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
                    or prior.get("result", {}).get("unavailable")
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
        "children": 2,
        "predecessors": 4,
        "messages": 2,
    }
    shares = sum(priorities.get(k, 1) for k in keys)
    for key in keys:
        budget = remaining * priorities.get(key, 1) // max(1, shares)
        values = context[key]
        items = []
        for item in reversed(values):
            row_limit = min(budget, max(256, budget // 3))
            if key == "actions" and not items:
                row_limit = min(budget, max(row_limit, 4600))
            if key in {"children", "predecessors"}:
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


def packet(context, limit=PACKET_BYTES):
    if size(context) <= limit:
        return context
    continuation = context.get("continuation")
    if continuation is None:
        return compact_packet(context, limit)
    inputs = context.get("inputs", {})
    protected_inputs = {key: inputs[key] for key in ("offered_ids", "high_water", "has_more")}
    protected = {"continuation": continuation, "inputs": protected_inputs}
    if context.get("read_recovery"):
        protected["read_recovery"] = context["read_recovery"]
    if context.get("shared_plan"):
        protected["shared_plan"] = compact_plan(context["shared_plan"], min(450, limit // 4))
    actions = context.get("actions", [])
    latest = actions[-1] if actions else {}
    if (
        latest.get("operation") in {"search_tools", "describe_operation"}
        and latest.get("state") == "succeeded"
        and not latest["result"].get("unavailable")
    ):
        page = latest["result"]
        if latest["operation"] == "describe_operation":
            page = {
                "tools": [{"id": f"native:{page['name']}", "input_schema": page["input_schema"]}]
            }
        protected["actions"] = [
            {
                "operation": latest["operation"],
                "result": tool_lookup(page, min(limit // 3, limit - size(protected) - 400)),
            }
        ]
        callable_names = {op["name"] for op in context.get("operations", [])}
        if "inspect_receipt" in callable_names:
            prior = next(
                (
                    row
                    for row in reversed(actions[:-1])
                    if row.get("operation") in callable_names
                    and row.get("operation") not in {"search_tools", "describe_operation"}
                    and row.get("state") == "succeeded"
                    and not row.get("result", {}).get("unavailable")
                ),
                None,
            )
            if prior:
                protected["actions"].insert(0, {"id": prior["id"], "operation": prior["operation"]})
    reserved = size(protected)
    if reserved + 300 > limit:
        raise ValueError("Decision context limit cannot fit its protected continuation")
    preview = {key: value for key, value in context.items() if key not in protected}
    preview["input_previews"] = inputs.get("items", [])
    result = compact_packet(preview, limit - reserved - 4)
    result.update(protected)
    result["compacted"] = True
    for key in sorted(
        (key for key in result if key not in protected and key not in {"objective", "compacted"}),
        key=lambda key: size(result[key]),
        reverse=True,
    ):
        if size(result) <= limit:
            break
        result.pop(key)
    if size(result) > limit:
        result.pop("objective", None)
    if size(result) > limit:
        raise ValueError("Decision context limit cannot fit its protected continuation")
    return result
