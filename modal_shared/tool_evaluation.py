import json
import re

import jsonschema

from modal_shared.training_monitoring import fingerprint, json_equal, strict_json


def document(text):
    exact = strict_json(text)
    value = json.loads(text)
    if not json_equal(exact, strict_json(json.dumps(value, allow_nan=False))):
        raise ValueError("Tool argument precision cannot be preserved")
    return value


def calls(value):
    if not isinstance(value, list):
        raise ValueError("Tool calls must be a list")
    result = []
    for call in value:
        if not isinstance(call, dict):
            raise ValueError("A tool call must be an object")
        function = call.get("function", call)
        if not isinstance(function, dict):
            raise ValueError("A tool function must be an object")
        name, arguments = function.get("name"), function.get("arguments")
        if isinstance(arguments, str):
            arguments = document(arguments)
        if not isinstance(name, str) or not name or not isinstance(arguments, dict):
            raise ValueError("A tool call requires a name and argument object")
        result.append({"name": name, "arguments": arguments})
    return result


def freeze_case(row):
    tools = row.get("tools")
    if not tools:
        return None
    messages = row.get("messages") or []
    index = next((i for i, m in enumerate(messages) if m.get("role") == "assistant"), None)
    if index is None or index == 0:
        raise ValueError("Tool evaluation requires an input-only conversation prefix")
    expected = calls(messages[index].get("tool_calls") or [])
    contract = {"version": 1, "messages": messages[:index], "tools": tools, "expected": expected}
    validate_calls(expected, tools)
    return {**contract, "fingerprint": fingerprint(contract)}


def validate_calls(predictions, tools):
    functions = {tool["function"]["name"]: tool["function"] for tool in tools}
    if len(functions) != len(tools):
        raise ValueError("Tool names must be distinct")
    for function in functions.values():
        jsonschema.Draft202012Validator.check_schema(function.get("parameters", {"type": "object"}))
    for call in predictions:
        if call["name"] not in functions:
            raise ValueError("The prediction names an undeclared tool")
        schema = functions[call["name"]].get("parameters", {"type": "object"})
        jsonschema.validate(call["arguments"], schema)


def parse_prediction(text, tools=None):
    text = re.sub(r"^\s*<think>.*?</think>", "", text, count=1, flags=re.DOTALL).strip()
    blocks = re.findall(r"<tool_call>\s*(.*?)\s*</tool_call>", text, re.DOTALL)
    if blocks:
        call_text = text[text.index("<tool_call>") :]
        if re.sub(r"<tool_call>.*?</tool_call>", "", call_text, flags=re.DOTALL).strip():
            raise ValueError("Unexpected content outside tool calls")
        predictions = []
        for block in blocks:
            if block.startswith("<function="):
                match = re.fullmatch(r"<function=([^>]+)>\s*(.*?)\s*</function>", block, re.DOTALL)
                if not match:
                    raise ValueError("Malformed function block")
                arguments = {}
                body = match[2]
                for parameter in re.finditer(
                    r"<parameter=([^>]+)>\s*(.*?)\s*</parameter>", body, re.DOTALL
                ):
                    if parameter[1] in arguments:
                        raise ValueError("Duplicate tool argument")
                    definition = next(
                        (
                            tool["function"]
                            for tool in (tools or [])
                            if tool["function"]["name"] == match[1]
                        ),
                        {},
                    )
                    argument_type = (
                        definition.get("parameters", {})
                        .get("properties", {})
                        .get(parameter[1], {})
                        .get("type")
                    )
                    if argument_type == "string":
                        value = parameter[2]
                    else:
                        try:
                            value = document(
                                {"True": "true", "False": "false", "None": "null"}.get(
                                    parameter[2], parameter[2]
                                )
                            )
                        except ValueError:
                            value = parameter[2]
                    arguments[parameter[1]] = value
                if re.sub(r"<parameter=[^>]+>.*?</parameter>", "", body, flags=re.DOTALL).strip():
                    raise ValueError("Malformed parameter block")
                predictions.append({"name": match[1], "arguments": arguments})
            else:
                predictions.extend(calls([document(block)]))
        return predictions
    if any(marker in text for marker in ("<tool_call", "</tool_call", "<function=")):
        raise ValueError("Unterminated tool call")
    if text.startswith(("{", "[")):
        value = document(text)
        if isinstance(value, dict):
            value = value.get("tool_calls", [value])
        return calls(value)
    return []


def score_prediction(text, case):
    contract = {key: value for key, value in case.items() if key != "fingerprint"}
    if fingerprint(contract) != case.get("fingerprint"):
        raise ValueError("Frozen tool-evaluation contract changed")
    result = {"scorer": "tool_calls:1", "scoring_status": "completed", "passed": False}
    try:
        predicted = parse_prediction(text, case["tools"])
        validate_calls(predicted, case["tools"])
        expected = case["expected"]
        result.update(
            predicted_calls=predicted,
            schema_valid=True,
            names_correct=[p["name"] for p in predicted] == [p["name"] for p in expected],
            passed=bool(text.strip())
            and json_equal(strict_json(json.dumps(predicted)), strict_json(json.dumps(expected))),
        )
    except (ValueError, TypeError, KeyError, jsonschema.ValidationError) as exc:
        result.update(schema_valid=False, names_correct=False, error=str(exc)[:500])
    result["interpretation"] = (
        "Tool-call prediction against frozen references; tools were not executed"
    )
    return result
