"""Import an explicit upstream contract, never an old deployment configuration."""
import copy
import json

import jsonref
from jsonschema import Draft202012Validator


def read_contract(path):
    document = json.loads(path.read_text(encoding="utf-8"))
    if not str(document.get("openapi", "")).startswith("3.1."):
        raise ValueError("Source contract must be OpenAPI 3.1 (JSON Schema 2020-12)")

    def reject_external(uri, **kwargs):
        raise ValueError("Source contract must bundle references locally; external references are not fetched")

    try:
        # jsonref is already used by FastMCP. Resolve components before separating tools.
        resolved = jsonref.replace_refs(document, loader=reject_external, proxies=False, merge_props=True)
        return json.loads(json.dumps(resolved))
    except (ValueError, RecursionError, jsonref.JsonRefError) as exc:
        raise ValueError("Cannot inline source contract: external, cyclic or invalid reference") from exc


def hide_bindings(schema, injected):
    """Remove only explicit cURL bindings, preserving all other source constraints."""
    if not injected:
        return
    properties = schema.get("properties", {})
    for key, value in injected.items():
        if key not in properties:
            raise ValueError(f"Injected field absent from source schema: {key}")
        child = properties[key]
        if isinstance(value, dict) and value:
            if child.get("type") != "object" or any(k in child for k in ("allOf", "anyOf", "oneOf")):
                raise ValueError(f"Nested injection requires a concrete object schema: {key}")
            hide_bindings(child, value)
            if child.get("properties"):
                continue
        del properties[key]
        if key in schema.get("required", []):
            schema["required"].remove(key)


def apply_contract(item, contract, arguments, injected, headers):
    path = next(iter(item["paths"]))
    try:
        source = contract["paths"][path]["post"]
        schema = copy.deepcopy(source["requestBody"]["content"]["application/json"]["schema"])
    except KeyError:
        raise ValueError(f"Source contract has no JSON POST body for {path}") from None
    # Query/path/cookie inputs cannot silently disappear in a body-only bridge.
    for param in [*contract["paths"][path].get("parameters", []), *source.get("parameters", [])]:
        if param["in"] != "header" or param["name"].lower() not in {k.lower() for k in headers}:
            raise ValueError(f"Source parameter needs an explicit cURL header binding: {param['name']}")
    if source.get("callbacks"):
        raise ValueError("Callbacks are not supported")
    upstream_schema = copy.deepcopy(schema)
    hide_bindings(schema, injected)
    Draft202012Validator.check_schema(schema)
    # FastMCP's OpenAPI request mapping only forwards declared top-level fields.
    # A free-form Map may validate successfully yet lose every sample argument.
    undeclared = sorted(set(arguments) - set(schema.get("properties", {})))
    if undeclared:
        raise ValueError("Source schema does not declare cURL body fields: " + ", ".join(undeclared)
                         + "; declare request properties in the upstream contract before generating MCP")
    # The tool exposes a supported subset of the HTTP contract. Extra root fields
    # cannot be mapped by FastMCP even when the upstream accepts them; reject them
    # explicitly instead of advertising that they will be forwarded.
    schema["additionalProperties"] = False
    errors = sorted(Draft202012Validator(schema).iter_errors(arguments), key=lambda e: str(list(e.path)))
    if errors:
        error = errors[0]
        # Do not print sample values (potential credentials or customer data).
        raise ValueError(f"cURL violates source schema at /{'/'.join(map(str, error.path))}: {error.validator}")
    target = item["paths"][path]["post"]
    target["x-upstream-request-schema"] = upstream_schema
    target["requestBody"]["content"]["application/json"]["schema"] = schema
    for key in ("summary", "description"):
        if key in source:
            target[key] = source[key]
    item["x-review"] = ["字段约束来自显式提供的上游 OpenAPI；业务 cURL 已通过该 Schema 校验", "仅显式占位符移入运行配置；不读取历史 config 或 draft",
                        "工具只接受已声明的顶层字段；额外顶层字段被拒绝，完整上游契约保留供注入后校验"]
