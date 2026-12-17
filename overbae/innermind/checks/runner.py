"""Runs one deterministic check against one span, isolated from the process that asks.

The collector embeds this file and keeps it running as ``python3 -I``: one JSON request per
input line, one JSON result per output line. The backend imports ``audit`` to refuse a script
when it is saved. Only the standard library is available here.

Users write ``def evaluate(span): ...``. The script sees only the span, its parent, children,
siblings and their fields, plus ``json`` (loads, dumps) and ``re`` (search, fullmatch, findall,
sub, the flags) as preloaded globals: an ``import`` is rejected. Fields are read-only: mappings
are not ``dict`` and lists arrive as tuples.
"""

import ast
import builtins
import copy
import json
import re
import resource
import sys
import traceback
from contextlib import suppress
from functools import lru_cache
from types import MappingProxyType, SimpleNamespace

CPU_SECONDS = 5
MEMORY_BYTES = 512 * 1024**2

SPAN_FIELDS = (
    "span_id",
    "parent_id",
    "trace_id",
    "span_type",
    "name",
    "tool",
    "status",
    "input",
    "output",
    "expected",
    "duration_s",
    "usage",
    "attributes",
)

FORBIDDEN_ATTRS = frozenset(
    {
        "__globals__",
        "__builtins__",
        "__subclasses__",
        "__import__",
        "__loader__",
        "__spec__",
        "__class__",
        "__mro__",
        "__bases__",
        "__dict__",
        "__code__",
        "__closure__",
        "__func__",
        "__self__",
        "__module__",
        "__qualname__",
        "__annotations__",
        "__reduce__",
        "__reduce_ex__",
        "__getattribute__",
        "__setattr__",
        "__delattr__",
        "__slots__",
        "format",
        "format_map",
        "system",
        "popen",
        "spawn",
        "fork",
        # A traceback, generator or coroutine leads to the runner's own frames.
        "tb_frame",
        "tb_next",
        "gi_frame",
        "gi_code",
        "cr_frame",
        "cr_code",
        "ag_frame",
        "ag_code",
        "f_back",
        "f_builtins",
        "f_globals",
        "f_locals",
        "f_code",
    }
)

FORBIDDEN_CALLS = frozenset(
    {
        "open",
        "exec",
        "eval",
        "compile",
        "__import__",
        "input",
        "breakpoint",
        "exit",
        "quit",
        "getattr",
        "setattr",
        "delattr",
        "hasattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "type",
        "memoryview",
        "bytearray",
        "bytes",
        "object",
        "super",
        "classmethod",
        "staticmethod",
        "property",
        "help",
        "print",
        "id",
        "hash",
        "callable",
        "issubclass",
    }
)

BUILTIN_NAMES = (
    "abs",
    "all",
    "any",
    "AttributeError",
    "bool",
    "dict",
    "enumerate",
    "Exception",
    "filter",
    "float",
    "IndexError",
    "int",
    "isinstance",
    "KeyError",
    "len",
    "list",
    "map",
    "max",
    "min",
    "range",
    "reversed",
    "round",
    "RuntimeError",
    "set",
    "sorted",
    "str",
    "sum",
    "tuple",
    "TypeError",
    "ValueError",
    "zip",
)


def audit(source: str) -> str | None:
    """A short violation summary, or None when the source is allowed."""
    violations: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return f"syntax error on line {exc.lineno}: {exc.msg}"

    evaluate_defs: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "evaluate":
            evaluate_defs.append(node)

    if not evaluate_defs:
        violations.append("script must define def evaluate(span)")
    elif len(evaluate_defs) > 1:
        violations.append("script must define evaluate exactly once")
    else:
        fn = evaluate_defs[0]
        if isinstance(fn, ast.AsyncFunctionDef):
            violations.append("evaluate must be a plain def, not async")
        args = fn.args
        positional = len(args.posonlyargs) + len(args.args)
        if (
            args.vararg is not None
            or args.kwarg is not None
            or args.kwonlyargs
            or positional != 1
            or args.defaults
        ):
            violations.append("evaluate must take exactly one positional argument: span")

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            violations.append("import is not allowed")
        elif isinstance(node, (ast.Attribute, ast.MatchClass)):
            # A class pattern reads attributes by keyword: the same access, other syntax.
            names = [node.attr] if isinstance(node, ast.Attribute) else node.kwd_attrs
            for name in names:
                if name.startswith("_") or name in FORBIDDEN_ATTRS:
                    violations.append(f"attribute {name!r} is not allowed")
        elif isinstance(node, ast.Name) and node.id.startswith("_"):
            violations.append(f"name {node.id!r} is not allowed")
        elif isinstance(node, ast.JoinedStr):
            for value in node.values:
                if isinstance(value, ast.FormattedValue) and value.format_spec is not None:
                    violations.append("f-string format specs are not allowed")
        elif isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
            if name in FORBIDDEN_CALLS:
                violations.append(f"{name}() is not allowed")

    if not violations:
        return None
    return "; ".join(sorted(set(violations))[:5])


@lru_cache(maxsize=256)
def audited(source):
    return audit(source)


def freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(freeze(v) for v in value)
    return value


class FrozenSpan:
    __slots__ = SPAN_FIELDS + ("_parent", "_children", "_siblings")

    def __init__(self, payload):
        for field in SPAN_FIELDS:
            object.__setattr__(self, field, freeze(copy.deepcopy(payload.get(field))))
        object.__setattr__(self, "_parent", None)
        object.__setattr__(self, "_children", ())
        object.__setattr__(self, "_siblings", ())

    def __setattr__(self, name, value):
        raise AttributeError("span is read-only")

    def __delattr__(self, name):
        raise AttributeError("span is read-only")

    @property
    def parent(self):
        return self._parent

    @property
    def children(self):
        return self._children

    @property
    def siblings(self):
        return self._siblings


def build_graph(payloads):
    nodes = {p["span_id"]: FrozenSpan(p) for p in payloads}
    children = {sid: [] for sid in nodes}
    for payload in payloads:
        parent_id = payload.get("parent_id")
        if parent_id and parent_id in nodes:
            children[parent_id].append(nodes[payload["span_id"]])
            object.__setattr__(nodes[payload["span_id"]], "_parent", nodes[parent_id])
    for sid, node in nodes.items():
        object.__setattr__(node, "_children", tuple(children[sid]))
    # Siblings need every parent's children list already sealed.
    for sid, node in nodes.items():
        parent = node.parent
        if parent is None:
            object.__setattr__(node, "_siblings", ())
        else:
            object.__setattr__(
                node,
                "_siblings",
                tuple(sib for sib in parent.children if sib.span_id != sid),
            )
    return nodes


def whitelist():
    out = {name: getattr(builtins, name) for name in BUILTIN_NAMES}
    # Functions, never the modules: a module attribute chain reaches os and sys.
    out["json"] = SimpleNamespace(loads=json.loads, dumps=json.dumps)
    out["re"] = SimpleNamespace(
        search=re.search,
        fullmatch=re.fullmatch,
        findall=re.findall,
        sub=re.sub,
        IGNORECASE=re.IGNORECASE,
        DOTALL=re.DOTALL,
        error=re.error,
    )
    return out


def load_evaluate(source):
    ns = {"__builtins__": whitelist()}
    exec(compile(source, "<script>", "exec"), ns, ns)
    fn = ns.get("evaluate")
    if not callable(fn):
        raise RuntimeError("script must define def evaluate(span)")
    return fn


def failure(explanation):
    return {"outcome": "error", "score": None, "explanation": explanation}


def outcome(value):
    """``evaluate`` returns None to abstain, a bool or a score in [0, 1], or either with a reason."""
    if value is None:
        return {"outcome": "abstained", "score": None, "explanation": "evaluate returned None"}
    reason = ""
    if isinstance(value, (list, tuple)) and len(value) == 2:
        value, reason = value
    if not isinstance(value, (bool, int, float)):
        return failure(f"evaluate returned unsupported value of type {type(value).__name__}")
    score = float(value)
    if not 0.0 <= score <= 1.0:
        return failure(f"score {score} is outside [0, 1]")
    return {
        "outcome": "scored",
        "score": score,
        "explanation": "" if reason is None else str(reason),
    }


def run(payload):
    violation = audited(payload["source"])
    if violation:
        return failure(violation)
    node = build_graph(payload["spans"]).get(payload["span_id"])
    if node is None:
        return failure("span not found")
    try:
        return outcome(load_evaluate(payload["source"])(node))
    except Exception:
        tb = traceback.format_exc().splitlines()
        keep = [line for line in tb if ("<script>" in line or not line.startswith("  File"))]
        return failure((keep[-1] if keep else "script error")[:400])


def limit(kind, soft, hard):
    with suppress(ValueError, OSError):
        resource.setrlimit(kind, (soft, hard))


def isolate():
    """After start-up the process needs its three open streams and nothing else: it can open no
    file or socket and start no process."""
    limit(resource.RLIMIT_AS, MEMORY_BYTES, MEMORY_BYTES)
    limit(resource.RLIMIT_NOFILE, 3, 3)
    limit(resource.RLIMIT_NPROC, 0, 0)
    limit(resource.RLIMIT_FSIZE, 0, 0)
    limit(resource.RLIMIT_CORE, 0, 0)


def allow_cpu():
    usage = resource.getrusage(resource.RUSAGE_SELF)
    used = int(usage.ru_utime + usage.ru_stime) + 1
    _soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
    limit(resource.RLIMIT_CPU, used + CPU_SECONDS, hard)


def main():
    isolate()
    for line in sys.stdin:
        if not line.strip():
            continue
        allow_cpu()
        try:
            result = run(json.loads(line))
        except Exception:
            result = failure("script runner failed")
        sys.stdout.write(json.dumps(result) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
