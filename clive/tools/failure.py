import json
import math


def describe_failure(
    definition, arguments, output_text, *, argument_problem=None
):
    """Explain a failed call using its offered schema, without executing it."""
    schema = definition["parameters"]
    if argument_problem is not None:
        problems = [{"path": "$", "message": argument_problem}]
    else:
        problems = schema_problems(arguments, schema)
    try:
        result = json.loads(output_text)
    except ValueError, RecursionError:
        result = {"result": output_text}
    if not isinstance(result, dict):
        result = {"result": result}
    if problems:
        retry = (
            "Correct the listed fields and inspect the original failure. "
            "An execution failure may have completed effects; preserve "
            "successful operations and do not blindly repeat the whole call."
        )
    else:
        retry = (
            "No schema-level argument problems were found. Use the "
            "original failure and operation results to decide recovery; "
            "execution may have completed effects before failing."
        )
    result["isError"] = True
    result["tool_error_details"] = {
        "tool": definition["name"],
        "problems": problems,
        "input_schema": schema,
        "retry": retry,
    }
    return json.dumps(result, ensure_ascii=False)


def schema_problems(value, schema, path="$"):
    try:
        return list(_problems(value, schema, path))
    except RecursionError:
        return [
            {
                "path": path,
                "message": "Schema validation exceeded recursion limit.",
            }
        ]


def _kind(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unsupported value"


def _problems(value, schema, path):
    if not isinstance(schema, dict):
        return
    expected = schema.get("type")
    actual = _kind(value)
    types = expected if isinstance(expected, list) else [expected]
    if expected is not None and not (
        actual in types or (actual == "integer" and "number" in types)
    ):
        yield {
            "path": path,
            "message": f"Expected {expected}; received {actual}.",
        }
        return
    if "enum" in schema and value not in schema["enum"]:
        yield {
            "path": path,
            "message": f"Use one of {json.dumps(schema['enum'])}.",
        }
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for field in schema.get("required", ()):
            if field not in value:
                yield {"path": f"{path}.{field}", "message": "Required field."}
        if schema.get("additionalProperties") is False:
            for field in sorted(value.keys() - properties.keys()):
                yield {
                    "path": f"{path}.{field}",
                    "message": "Unknown field; remove it. Accepted fields: "
                    + ", ".join(sorted(properties)),
                }
        for field, child in value.items():
            if field in properties:
                yield from _problems(
                    child, properties[field], f"{path}.{field}"
                )
        yield from _minimum(len(value), schema, "minProperties", path)
    elif isinstance(value, list):
        yield from _minimum(len(value), schema, "minItems", path)
        for index, child in enumerate(value):
            yield from _problems(
                child, schema.get("items", {}), f"{path}[{index}]"
            )
    elif isinstance(value, str):
        yield from _minimum(len(value), schema, "minLength", path)
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            yield {
                "path": path,
                "message": (
                    f"Length {len(value)} exceeds {schema['maxLength']}."
                ),
            }
    elif actual in {"integer", "number"}:
        if actual == "number" and not math.isfinite(value):
            yield {"path": path, "message": "Expected a finite number."}
        yield from _minimum(value, schema, "minimum", path)
        if "maximum" in schema and value > schema["maximum"]:
            yield {
                "path": path,
                "message": f"maximum is {schema['maximum']}; received {value}.",
            }
    for branch in schema.get("allOf", ()):
        yield from _problems(value, branch, path)
    for keyword in ("oneOf", "anyOf"):
        if keyword not in schema:
            continue
        branches = [
            list(_problems(value, branch, path)) for branch in schema[keyword]
        ]
        matches = sum(not branch for branch in branches)
        if matches == 0 or (keyword == "oneOf" and matches != 1):
            count = "exactly one" if keyword == "oneOf" else "at least one"
            yield {
                "path": path,
                "message": f"Must match {count} {keyword} alternative; "
                f"matched {matches}.",
                "alternatives": branches,
            }


def _minimum(value, schema, keyword, path):
    if keyword in schema and value < schema[keyword]:
        yield {
            "path": path,
            "message": f"{keyword} is {schema[keyword]}; received {value}.",
        }
