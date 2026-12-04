"""An experiment's flow document: its parameters, the outputs a run retains, and its stages.

    {"parameters": [{"name", "type", "default"?, "description"?}],
     "outputs": [{"node", "port"}],
     "nodes": [{"id", "kind", "title", "settings", "inputs": {port: ["node.port", ...]},
                "notes"}]}

A saved revision may be unfinished; ``problems`` lists what a run needs first."""

import math
import re
import uuid
from copy import deepcopy

from overbae.core.errors import InputValidationError
from overbae.services.experiments.catalog import FLOWS, KINDS, PARAMETER_TYPES, SELECTING

MAX_NODES = 100
MAX_PARAMETERS = 50
MAX_OUTPUTS = 30
NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
PARAMETER = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
EMPTY = {"parameters": [], "outputs": [], "nodes": []}


def _refuse(message: str):
    raise InputValidationError(message)


def _storable(value) -> None:
    """jsonb holds no NUL in text and no infinite or NaN number; a JSON body can carry both."""
    if isinstance(value, str) and "\x00" in value:
        _refuse("Text cannot contain the NUL character.")
    if isinstance(value, float) and not math.isfinite(value):
        _refuse("Numbers must be finite.")
    if isinstance(value, dict):
        for key, item in value.items():
            _storable(key)
            _storable(item)
    elif isinstance(value, list):
        for item in value:
            _storable(item)


def binding(text) -> tuple[str, str]:
    node, _, port = str(text).partition(".")
    return node, port


def normalize(document) -> dict:
    """The document with every field present, or a refusal naming its first structural
    error: an unknown stage kind or port, a binding between different types, a cycle, or a
    read of the final holdout by a stage that is not its one, last evaluation."""
    if not isinstance(document, dict):
        _refuse("The flow document is a JSON object.")
    _storable(document)
    unknown = set(document) - set(EMPTY)
    if unknown:
        _refuse(f"The flow document has no field {sorted(unknown)[0]}.")
    parameters = _parameters(document.get("parameters") or [])
    nodes = [_node(raw) for raw in _list(document, "nodes")]
    if len(nodes) > MAX_NODES:
        _refuse(f"A flow has at most {MAX_NODES} stages.")
    by_id = {}
    for node in nodes:
        if node["id"] in by_id:
            _refuse(f"Two stages are named {node['id']}.")
        by_id[node["id"]] = node
    for node in nodes:
        kind = KINDS[node["kind"]]
        for port, sources in node["inputs"].items():
            target = kind.port("inputs", port)
            if target is None:
                _refuse(f"{node['id']}: {kind.label} has no input {port}.")
            if len(sources) > 1 and not target.many:
                _refuse(f"{node['id']}: input {port} takes one binding.")
            for source in sources:
                source_id, source_port = binding(source)
                upstream = by_id.get(source_id)
                if upstream is None:
                    _refuse(f"{node['id']}: input {port} names no stage {source_id}.")
                output = KINDS[upstream["kind"]].port("outputs", source_port)
                if output is None:
                    _refuse(f"{node['id']}: {source_id} has no output {source_port}.")
                if output.type != target.type:
                    _refuse(f"{node['id']}: input {port} takes {target.type}, not {output.type}.")
    order(nodes)
    _holdout(nodes, by_id)
    outputs = []
    for raw in _list(document, "outputs"):
        node, port = (raw.get("node"), raw.get("port")) if isinstance(raw, dict) else (None, None)
        if not isinstance(node, str) or not isinstance(port, str):
            _refuse("Each retained output names a stage and its port.")
        if node not in by_id or KINDS[by_id[node]["kind"]].port("outputs", port) is None:
            _refuse(f"No stage output {node}.{port} to retain.")
        outputs.append({"node": node, "port": port})
    if len(outputs) > MAX_OUTPUTS:
        _refuse(f"A flow retains at most {MAX_OUTPUTS} outputs.")
    return {"parameters": parameters, "outputs": outputs, "nodes": nodes}


def _list(document: dict, name: str) -> list:
    value = document.get(name) or []
    if not isinstance(value, list):
        _refuse(f"{name} is a list.")
    return value


def _parameters(raw) -> list[dict]:
    if not isinstance(raw, list) or len(raw) > MAX_PARAMETERS:
        _refuse(f"parameters lists at most {MAX_PARAMETERS} parameters.")
    out, seen = [], set()
    for item in raw:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not PARAMETER.match(name):
            _refuse("Use a parameter name beginning with a letter.")
        if name in seen:
            _refuse(f"Two parameters are named {name}.")
        seen.add(name)
        if item.get("type") not in PARAMETER_TYPES:
            _refuse(f"Parameter {name} has no type {item.get('type')!r}.")
        parameter = {"name": name, "type": item["type"]}
        if "default" in item:
            _typed(item["default"], item["type"], name)
            parameter["default"] = item["default"]
        if item.get("description"):
            parameter["description"] = str(item["description"])[:500]
        out.append(parameter)
    return out


def _node(raw) -> dict:
    if not isinstance(raw, dict):
        _refuse("Each stage is a JSON object.")
    node_id, kind = raw.get("id"), raw.get("kind")
    if not isinstance(node_id, str) or not NAME.match(node_id):
        _refuse("A stage id is lowercase letters, digits and underscores, starting with a letter.")
    if not isinstance(kind, str) or kind not in KINDS:
        _refuse(f"{node_id}: there is no stage kind {kind!r}.")
    settings = raw.get("settings") or {}
    inputs = raw.get("inputs") or {}
    if not isinstance(settings, dict) or not isinstance(inputs, dict):
        _refuse(f"{node_id}: settings and inputs are JSON objects.")
    _settings(node_id, KINDS[kind], settings)
    bound = {}
    for port, sources in inputs.items():
        sources = [sources] if isinstance(sources, str) else sources
        if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
            _refuse(f"{node_id}: input {port} lists stage outputs as stage.port.")
        if sources:
            bound[port] = sources
    return {
        "id": node_id,
        "kind": kind,
        "title": str(raw.get("title") or KINDS[kind].label)[:120],
        "settings": settings,
        "inputs": bound,
        "notes": str(raw.get("notes") or "")[:4000],
        # The settings a person set: the agent proposes changes to them, a person applies.
        "protected": sorted(
            {
                key
                for key in (raw.get("protected") if isinstance(raw.get("protected"), list) else [])
                if isinstance(key, str) and key in settings
            }
        ),
    }


SETTING_TYPES = {
    "string": ("text", lambda v: isinstance(v, str)),
    "number": ("a number", lambda v: isinstance(v, int | float) and not isinstance(v, bool)),
    "integer": ("a whole number", lambda v: isinstance(v, int) and not isinstance(v, bool)),
    "boolean": ("true or false", lambda v: isinstance(v, bool)),
    "object": ("a JSON object", lambda v: isinstance(v, dict)),
    "array": ("a list", lambda v: isinstance(v, list)),
}


def _settings(node_id: str, kind, settings: dict) -> None:
    """Each setting against the catalogue's schema. A missing setting is left to ``problems``,
    so a draft saves; null and blank text mean unset, and a ``$parameter`` is typed by its
    parameter."""
    for key, value in settings.items():
        if key not in kind.settings:
            _refuse(f"{node_id}: {kind.label} has no setting {key}.")
        _setting(node_id, key, value, kind.settings[key])


def _setting(node_id: str, path: str, value, schema: dict) -> None:
    if value is None or value == "" or (isinstance(value, dict) and set(value) == {"$parameter"}):
        return
    noun, check = SETTING_TYPES[schema["type"]]
    if not check(value):
        _refuse(f"{node_id}: {path} takes {noun}.")
    if "enum" in schema and value not in schema["enum"]:
        _refuse(f"{node_id}: {path} is one of {', '.join(map(str, schema['enum']))}.")
    if "minimum" in schema and value < schema["minimum"]:
        _refuse(f"{node_id}: {path} is at least {schema['minimum']}.")
    if "maximum" in schema and value > schema["maximum"]:
        _refuse(f"{node_id}: {path} is at most {schema['maximum']}.")
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        _refuse(f"{node_id}: {path} lists at most {schema['maxItems']}.")
    if schema.get("format") == "uuid":
        try:
            uuid.UUID(value)
        except ValueError:
            _refuse(f"{node_id}: {path} takes an id.")
    for index, item in enumerate(value) if "items" in schema else ():
        _setting(node_id, f"{path}[{index}]", item, schema["items"])
    for key, item in value.items() if "properties" in schema else ():
        if key not in schema["properties"]:
            _refuse(f"{node_id}: {path} has no setting {key}.")
        _setting(node_id, f"{path}.{key}", item, schema["properties"][key])


def upstream(node) -> list[str]:
    return [binding(source)[0] for sources in node["inputs"].values() for source in sources]


def order(nodes) -> list[dict]:
    """The stages so that each comes after every stage it reads."""
    by_id = {node["id"]: node for node in nodes}
    placed, out = set(), []
    visiting = set()

    def visit(node):
        if node["id"] in placed:
            return
        if node["id"] in visiting:
            _refuse(f"The flow loops through {node['id']}.")
        visiting.add(node["id"])
        for source in upstream(node):
            visit(by_id[source])
        visiting.discard(node["id"])
        placed.add(node["id"])
        out.append(node)

    for node in nodes:
        visit(node)
    return out


def holdout(document: dict, pinned: dict[str, str]) -> None:
    """The holdout rule over Data stages that pin a final holdout too: ``pinned`` maps
    each such stage to its version, which only the database knows."""
    _holdout(document["nodes"], {node["id"]: node for node in document["nodes"]}, pinned)


def _holdout(nodes, by_id, pinned=None) -> None:
    """A final holdout, a Partition's or one a Data stage pins, is read once, by a qualify
    stage that nothing trains or selects after."""
    pinned = pinned or {}
    downstream: dict[str, set[str]] = {node["id"]: set() for node in nodes}
    for node in nodes:
        for source in upstream(node):
            downstream[source].add(node["id"])

    def after(node_id, seen):
        for child in downstream[node_id]:
            if child not in seen:
                seen.add(child)
                after(child, seen)
        return seen

    def read(ref):
        source, port = binding(ref)
        if by_id[source]["kind"] == "split" and port == "final":
            return f"{source}'s final holdout"
        if source in pinned:
            return f"the final holdout {pinned[source]}"
        return None

    readers: dict[str, str] = {}
    for node in nodes:
        holdouts = {read(ref) for sources in node["inputs"].values() for ref in sources} - {None}
        if not holdouts:
            continue
        if node["kind"] != "qualify":
            _refuse(f"{node['id']}: only a Qualify stage reads the final holdout.")
        for name in holdouts:
            if name in readers:
                _refuse(f"{node['id']}: {readers[name]} already reads {name}.")
            readers[name] = node["id"]
        later = [by_id[i] for i in after(node["id"], set())]
        selecting = next((n for n in later if n["kind"] in SELECTING), None)
        if selecting is not None:
            _refuse(
                f"{selecting['id']}: no stage trains or selects after the final holdout is read."
            )


def problems(document: dict) -> list[dict]:
    """What a run needs before it can start, per stage: required inputs and settings, and
    parameters that exist."""
    names = {parameter["name"] for parameter in document["parameters"]}
    out = []
    if not document["nodes"]:
        out.append({"node": None, "message": "Add a stage."})
    for node in document["nodes"]:
        kind = KINDS[node["kind"]]
        for port in kind.inputs:
            if port.required and port.name not in node["inputs"]:
                out.append({"node": node["id"], "message": f"Connect its {port.name} input."})
        for key in kind.required:
            if node["settings"].get(key) in (None, "", [], {}):
                title = kind.settings[key].get("title", key)
                out.append({"node": node["id"], "message": f"Set {title}."})
        if node["kind"] == "model" and not (
            node["settings"].get("base_model") or node["settings"].get("finetune")
        ):
            out.append({"node": node["id"], "message": "Choose a model."})
        if (
            node["kind"] == "train"
            and "model" not in node["inputs"]
            and not node["settings"].get("base_model")
        ):
            out.append({"node": node["id"], "message": "Connect a model or set Base model."})
        for name in _references(node["settings"]):
            if name not in names:
                out.append({"node": node["id"], "message": f"Declare the parameter {name}."})
    return out


def _references(value) -> list[str]:
    if isinstance(value, dict):
        if set(value) == {"$parameter"}:
            return [str(value["$parameter"])]
        return [name for item in value.values() for name in _references(item)]
    if isinstance(value, list):
        return [name for item in value for name in _references(item)]
    return []


def resolve(value, parameters: dict):
    """Settings with every ``{"$parameter": name}`` replaced by the run's value."""
    if isinstance(value, dict):
        if set(value) == {"$parameter"}:
            return deepcopy(parameters.get(value["$parameter"]))
        return {key: resolve(item, parameters) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, parameters) for item in value]
    return value


def _typed(value, kind: str, name: str):
    checks = {
        "string": lambda v: isinstance(v, str),
        "number": lambda v: isinstance(v, int | float) and not isinstance(v, bool),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        # A dataset version id, or a model as an input stage's settings name one.
        "data": lambda v: isinstance(v, str),
        "model": lambda v: isinstance(v, dict | str),
    }
    if not checks[kind](value):
        _refuse(f"Enter a valid {kind} for {name}.")
    return value


def run_parameters(document: dict, given: dict) -> dict:
    """The values a run takes: those given, else the defaults. Every parameter needs one."""
    if not isinstance(given, dict):
        _refuse("parameters maps each parameter's name to its value.")
    _storable(given)
    declared = {parameter["name"]: parameter for parameter in document["parameters"]}
    unknown = set(given) - set(declared)
    if unknown:
        _refuse(f"The flow has no parameter {sorted(unknown)[0]}.")
    out = {}
    for name, parameter in declared.items():
        if name in given:
            out[name] = _typed(given[name], parameter["type"], name)
        elif "default" in parameter:
            out[name] = deepcopy(parameter["default"])
        else:
            _refuse(f"Enter a value for {name}.")
    return out


def flows(document: dict) -> list[str]:
    """The other experiments this flow runs as stages."""
    return [
        str(node["settings"]["experiment"])
        for node in document["nodes"]
        if node["kind"] in FLOWS and isinstance(node["settings"].get("experiment"), str)
    ]


def apply(document: dict, changes: list[dict]) -> dict:
    """The document after stage edits, in order: ``set`` adds a stage or replaces the fields
    it names, ``remove`` drops a stage with every binding and output that names it, and
    ``parameters`` or ``outputs`` replace those lists."""
    out = deepcopy(document)
    for change in changes:
        if change.get("set") is not None:
            given = change["set"]
            existing = next((n for n in out["nodes"] if n["id"] == given.get("id")), None)
            if existing is None:
                out["nodes"].append(given)
            else:
                existing.update(given)
        elif change.get("remove") is not None:
            gone = change["remove"]
            if not any(node["id"] == gone for node in out["nodes"]):
                _refuse(f"There is no stage {gone} to remove.")
            out["nodes"] = [node for node in out["nodes"] if node["id"] != gone]
            for node in out["nodes"]:
                inputs = node.get("inputs") or {}
                if not isinstance(inputs, dict):
                    continue
                node["inputs"] = {
                    port: [
                        ref
                        for ref in ([refs] if isinstance(refs, str) else refs)
                        if binding(ref)[0] != gone
                    ]
                    if isinstance(refs, str | list)
                    else refs
                    for port, refs in inputs.items()
                }
            out["outputs"] = [item for item in out["outputs"] if item["node"] != gone]
        elif change.get("parameters") is not None:
            out["parameters"] = change["parameters"]
        elif change.get("outputs") is not None:
            out["outputs"] = change["outputs"]
    return normalize(out)


_COMPARED = {"kind": "Type", "title": "Title", "settings": "Settings", "notes": "Notes"}


def _connections(document: dict) -> dict[tuple, dict]:
    titles = {node["id"]: node["title"] for node in document.get("nodes") or []}
    found = {}
    for node in document.get("nodes") or []:
        for port, sources in (node.get("inputs") or {}).items():
            for source in sources:
                origin, _, output = str(source).partition(".")
                found[(origin, output, node["id"], port)] = {
                    "label": f"{titles.get(origin, origin)} → {node['title']}",
                    "ports": f"{output} → {port}",
                }
    return found


def differences(current: dict, previous: dict | None) -> list[dict]:
    """What a revision changed against the one before it, step by step: each change has the
    thing it touched (``label``) and what happened to it (``detail``)."""
    previous = previous or EMPTY
    before = {node["id"]: node for node in previous.get("nodes") or []}
    after = {node["id"] for node in current.get("nodes") or []}
    changes = []
    for node in current.get("nodes") or []:
        old = before.get(node["id"])
        if old is None:
            changes.append({"label": node["title"], "detail": "Step added"})
            continue
        fields = [name for key, name in _COMPARED.items() if old.get(key) != node.get(key)]
        if fields:
            changes.append({"label": node["title"], "detail": f"Updated {', '.join(fields)}"})
    for node in previous.get("nodes") or []:
        if node["id"] not in after:
            changes.append({"label": node["title"], "detail": "Step removed"})
    old_links, new_links = _connections(previous), _connections(current)
    for key, link in new_links.items():
        if key not in old_links:
            changes.append(
                {"label": link["label"], "detail": f"Connection added ({link['ports']})"}
            )
    for key, link in old_links.items():
        if key not in new_links:
            changes.append(
                {"label": link["label"], "detail": f"Connection removed ({link['ports']})"}
            )
    for key, label in (("parameters", "Parameters"), ("outputs", "Outputs")):
        if (current.get(key) or []) != (previous.get(key) or []):
            changes.append({"label": label, "detail": f"{label} updated"})
    return changes
