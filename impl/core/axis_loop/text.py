"""引文比对与稳定序列化（spec/alg/axis_loop.md §4.4、§5）。

引文 = 逐字出现在某段原文里。比对时忽略空白与反斜杠：原文常是"JSON 里套 JSON 字符串"（MCP 返回），
模型看到的是转义后的 \"，摘的时候去掉了转义，转义符不是内容，不该让引句对不上；改字仍判不是原文。
结构化的值逐个字符串叶子比对。
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any


def dump(value: Any) -> str:
    """放进上下文的稳定文本：同一份值每次序列化都一样，才能逐字引用。"""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _normalize(text: str) -> str:
    # 先把转义写法的换行、制表（两个字符 \n、\t、\r）当空白去掉，再去空白与反斜杠。
    return re.sub(r"[\s\\]+", "", re.sub(r"\\+[ntr]", " ", str(text or "")))


def quote_in_text(quote: str, text: str) -> bool:
    target = _normalize(quote)
    return bool(target) and target in _normalize(text)


def leaves(value: Any) -> list[str]:
    """值里的全部字符串叶子；字符串本身是 JSON 时也解出来比（MCP 返回常见）。"""
    if isinstance(value, str):
        out = [value]
        if value[:1] in "[{":
            try:
                out.extend(leaves(json.loads(value)))
            except ValueError:
                pass
        return out
    if isinstance(value, Mapping):
        return [leaf for item in value.values() for leaf in leaves(item)]
    if isinstance(value, list):
        return [leaf for item in value for leaf in leaves(item)]
    return []


def quote_in_value(quote: str, value: Any) -> bool:
    return any(quote_in_text(quote, leaf) for leaf in leaves(value))


def _cond_summary(cond: Mapping[str, Any]) -> str:
    parts = []
    for k, v in (cond.get("properties") or {}).items():
        if not isinstance(v, Mapping):
            continue
        if "const" in v:
            parts.append(f"{k}={json.dumps(v['const'], ensure_ascii=False)}")
        elif "enum" in v:
            vals = " | ".join(json.dumps(x, ensure_ascii=False) for x in v["enum"])
            parts.append(f"{k} 取 {vals}")
        elif "maxItems" in v:
            parts.append(f"{k} 最多 {v['maxItems']} 项")
        elif "minItems" in v:
            parts.append(f"{k} 至少 {v['minItems']} 项")
    return "，".join(parts)


def _field_comment(node: Mapping[str, Any]) -> str:
    parts: list[str] = []
    if node.get("description"):
        parts.append(str(node["description"]))
    if node.get("type") == "array":
        if node.get("minItems"):
            parts.append(f"至少 {node['minItems']} 项")
        if node.get("maxItems") is not None:
            parts.append(f"最多 {node['maxItems']} 项")
        items = node.get("items")
        if isinstance(items, Mapping) and items.get("type") != "object":
            if items.get("description"):
                parts.append(str(items["description"]))
            if items.get("minItems"):
                parts.append(f"至少 {items['minItems']} 项")
    if node.get("pattern") and not node.get("description"):
        parts.append(f"格式匹配 {node['pattern']}")
    return "；".join(parts)


def _render_type(node: Mapping[str, Any], indent: int) -> str:
    if "const" in node:
        return json.dumps(node["const"], ensure_ascii=False)
    if "enum" in node:
        return " | ".join(json.dumps(x, ensure_ascii=False) for x in node["enum"])
    t = node.get("type")
    if t == "object" and "properties" in node:
        return render_baml_schema(node, indent)
    if t == "array":
        items = node.get("items") if isinstance(node.get("items"), Mapping) else {}
        inner = _render_type(items, indent)
        if items.get("type") == "object" and "properties" in items:
            return f"{inner}[]"
        return f"({inner})[]" if " | " in inner else f"{inner}[]"
    if isinstance(t, list):
        return " | ".join(str(x) for x in t)
    return str(t or "any")


def render_baml_schema(schema: Mapping[str, Any], indent: int = 0) -> str:
    """把 JSON Schema 渲染为 BAML/TypeScript 接口风格类型描述（避免模型把 properties/items 抄进 payload）。"""
    pad = "  " * indent
    if schema.get("type") == "object" and "properties" in schema:
        props = schema.get("properties") or {}
        if not props:
            return "{}"
        req = set(schema.get("required") or [])
        lines = ["{"]
        if schema.get("additionalProperties") is False and indent == 0:
            lines.append(f"{pad}  // 仅限以下字段，不可添加未定义字段")
        for rule in schema.get("allOf") or []:
            if isinstance(rule, Mapping) and "if" in rule and "then" in rule:
                w, th = _cond_summary(rule["if"]), _cond_summary(rule["then"])
                if w and th:
                    lines.append(f"{pad}  // 约束：当 {w} 时，{th}")
        for k, v in props.items():
            v_map = v if isinstance(v, Mapping) else {}
            opt = "" if k in req else "?"
            desc = _field_comment(v_map)
            if desc:
                lines.append(f"{pad}  // {desc}")
            lines.append(f"{pad}  {k}{opt}: {_render_type(v_map, indent + 1)},")
        lines.append(f"{pad}}}")
        return "\n".join(lines)
    return _render_type(schema, indent)

