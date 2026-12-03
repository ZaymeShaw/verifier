from __future__ import annotations

import re
from typing import Any
from uuid import uuid4

from impl.core.capability_store import load_capability_map as _load_store


def load_capability_map() -> dict[str, Any]:
    """capability 预设由资料管理页维护，存于 impl/data/llm_probe/capability_map.json。"""
    return _load_store("llm_probe_loop")


def capability_text(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        return str(entry.get("capability") or "").strip()
    return ""


def _expand_material_reference(text: str) -> str:
    """capability 文本里的 material:// 引用展开为资料正文。"""
    from impl.core.materials_store import expand_material_uris

    return expand_material_uris(text).strip()


def resolve_capability(request: dict[str, Any]) -> str:
    explicit = str(request.get("capability") or "").strip()
    if explicit:
        return _expand_material_reference(explicit)
    ref = str(request.get("capability_ref") or "").strip()
    if not ref:
        raise ValueError("llm_probe request 需要 capability 或 capability_ref")
    text = capability_text(load_capability_map().get(ref))
    if not text:
        raise ValueError(f"capability 预设 {ref} 不存在或缺能力描述，请在资料管理页添加")
    return _expand_material_reference(text)


def capability_service(ref: str) -> dict[str, Any]:
    """capability 预设自带的探测端点配置（url/method/timeout_seconds）。"""
    entry = load_capability_map().get(ref)
    service = entry.get("service") if isinstance(entry, dict) else None
    if not isinstance(service, dict) or not str(service.get("url") or "").strip():
        raise ValueError(f"capability 预设 {ref} 没有 service.url 配置，请在资料管理页补充")
    return service


TRACE_MATERIAL = "case.trace"


def capability_business_trace_selection(ref: str) -> dict[str, Any] | None:
    """场景选用的 trace 源 {source, bindings}，不论有没有轴读 case.trace。按 trace 复评靠它取回这一轮（spec/alg/trace-replay.md §2）。"""
    entry = load_capability_map().get(ref)
    value = entry.get("business_trace") if isinstance(entry, dict) else None
    return dict(value) if isinstance(value, dict) and "source" in value else None


def capability_case_outputs_selection(ref: str) -> str:
    """场景选用的离线交付源登记名（case_outputs.source），未选返回空串。"""
    if not ref:
        return ""
    entry = load_capability_map().get(ref)
    value = entry.get("case_outputs") if isinstance(entry, dict) else None
    return str(value.get("source") or "").strip() if isinstance(value, dict) else ""


def capability_business_trace(ref: str) -> dict[str, Any] | None:
    """场景选了 trace 源，且启用的轴里有轴的白名单选了 case.trace：返回场景的选用 {source, bindings}，跑业务时据此采集
    （spec/alg/axis_loop.md §8.2）。否则不采集。"""
    entry = load_capability_map().get(ref)
    value = entry.get("business_trace") if isinstance(entry, dict) else None
    if not isinstance(value, dict) or "source" not in value:
        return None
    from impl.projects.llm_probe_loop.eval_axes.registry import definitions

    defs = definitions()
    enabled = [str(a.get("type") or "") for a in entry.get("axes") or [] if isinstance(a, dict) and a.get("enabled") is True]
    reads = any(m == TRACE_MATERIAL or m.startswith(TRACE_MATERIAL + ".")
                for key in enabled if key in defs.axes for m in defs.axes[key].materials)
    return dict(value) if reads else None


def default_capability_ref() -> str:
    mapping = load_capability_map()
    # 按 key 排序取默认项，避免依赖 YAML 键的书写顺序。
    for key in sorted(mapping):
        if capability_text(mapping[key]):
            return str(key)
    raise ValueError("capability 预设为空，请先在资料管理页添加")


def _fill_template(value: Any, query: str, session_id: str) -> Any:
    if isinstance(value, str):
        # 单次替换，避免把用户 query 中的占位符当成模板再次展开。
        return re.sub(r"\{(query|session_id)\}", lambda match: query if match[1] == "query" else session_id, value)
    if isinstance(value, dict):
        return {key: _fill_template(item, query, session_id) for key, item in value.items()}
    if isinstance(value, list):
        return [_fill_template(item, query, session_id) for item in value]
    return value


def _body_template(ref: str) -> dict[str, Any]:
    entry = load_capability_map().get(ref)
    template = entry.get("mock_body") if isinstance(entry, dict) else None
    if not isinstance(template, dict):
        raise ValueError(f"capability 预设 {ref} 没有 mock_body 模板，请在资料管理页补充")
    return template


def new_session_id() -> str:
    return f"llm-probe-{uuid4().hex}"


def mock_body(ref: str, query: str) -> dict[str, Any]:
    """按 capability_map 中的 mock_body 模板生成目标项目可接受的请求 body。"""
    return _fill_template(_body_template(ref), query, "{session_id}")


def fresh_delivery_placeholders(body: Any) -> Any:
    """发送前落定请求体里残留的占位符。

    "{session_id}"：同一次投递里全部换成同一个新会话 id（生成用例时通常已落定，多轮靠它保持同一会话）。
    "{request_id}"：每次投递都换成新的请求标识，生成用例时不落定；用于被测系统按调用方请求标识关联本轮 trace，
    同一用例重跑或多轮的每一轮都不会撞号。
    """
    session_id = new_session_id()
    request_id = f"llm-probe-req-{uuid4().hex}"

    def fill(value: Any) -> Any:
        if isinstance(value, str):
            return session_id if value == "{session_id}" else request_id if value == "{request_id}" else value
        if isinstance(value, dict):
            return {key: fill(item) for key, item in value.items()}
        if isinstance(value, list):
            return [fill(item) for item in value]
        return value

    return fill(body)


Slot = tuple[Any, ...]


def template_slots(ref: str) -> dict[str, list[Slot]]:
    """mock_body 模板里 `{query}` / `{session_id}` / `{request_id}` 占位符所在的路径。

    会话翻译（SessionTranslator）用它把原话与会话身份确定性地写进请求体，
    不需要知道每个被测接口的字段名。
    """
    slots: dict[str, list[Slot]] = {"query": [], "session_id": [], "request_id": []}

    def walk(value: Any, path: Slot) -> None:
        if isinstance(value, str):
            if value == "{query}":
                slots["query"].append(path)
            elif value == "{session_id}":
                slots["session_id"].append(path)
            elif value == "{request_id}":
                slots["request_id"].append(path)
        elif isinstance(value, dict):
            for key, item in value.items():
                walk(item, path + (key,))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, path + (index,))

    walk(_body_template(ref), ())
    if not slots["query"]:
        raise ValueError(f"capability 预设 {ref} 的 mock_body 模板没有 {{query}} 占位符")
    return slots


def slot_get(body: Any, path: Slot) -> Any:
    for key in path:
        if isinstance(body, dict):
            body = body.get(key)
        elif isinstance(body, list) and isinstance(key, int) and key < len(body):
            body = body[key]
        else:
            return None
    return body


def slot_set(body: Any, path: Slot, value: Any) -> None:
    for key in path[:-1]:
        body = body[key]
    body[path[-1]] = value
