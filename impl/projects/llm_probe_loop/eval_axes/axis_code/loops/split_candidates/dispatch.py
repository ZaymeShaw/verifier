"""候选切分快路径判断与解析：支持显式 candidates 信封或中性候选槽位字典，避免误把普通单响应 JSON 拆成多候选。"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, Optional

_SLOT_KEY = re.compile(
    r"^(?:\d+号|候选\s*\d+|方案\s*[一二三四五六七八九十\d]+|答复\s*[一二三四五六七八九十\d]+|"
    r"回答\s*[一二三四五六七八九十\d]+|slot[_-]?\d+|cand(?:idate)?[_-]?\d+|[A-Za-z])$",
    re.I,
)


def _to_text(val: Any) -> str:
    if isinstance(val, str):
        return val
    return json.dumps(val, ensure_ascii=False)


def _norm_deliveries(val: Any, default_turn: str = "t1") -> Optional[list[dict[str, str]]]:
    if isinstance(val, str):
        return [{"turn": default_turn, "output_text": val}] if val.strip() else None
    if isinstance(val, list) and val and all(isinstance(x, Mapping) and "output_text" in x for x in val):
        rows = [{"turn": str(x.get("turn") or f"t{i}"), "output_text": _to_text(x["output_text"])}
                for i, x in enumerate(val, 1)]
        return rows if any(r["output_text"].strip() for r in rows) else None
    if isinstance(val, (Mapping, list)) and val:
        return [{"turn": default_turn, "output_text": _to_text(val)}]
    return None


def try_structured_split(deliveries: list[Mapping[str, Any]]) -> Optional[list[dict[str, Any]]]:
    """若 case.deliveries 已是无歧义的结构化多候选 JSON，返回标准 items（>=2 项）；否则返回 None 交由模型标锚点。"""
    if len(deliveries) != 1:
        return None
    turn = str(deliveries[0].get("turn") or "t1")
    raw = str(deliveries[0].get("output_text") or "").strip()
    if not raw or raw[0] not in "{[":
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None

    # 1. 显式 {"candidates": {...} | [...]}
    if isinstance(parsed, Mapping) and "candidates" in parsed and set(parsed) <= {"candidates"}:
        inner = parsed["candidates"]
        if isinstance(inner, Mapping) and len(inner) >= 2:
            items = []
            for k, v in inner.items():
                slot = str(k).strip()
                norm = _norm_deliveries(v, turn)
                if not slot or norm is None:
                    return None
                items.append({"slot": slot, "deliveries": norm})
            return items
        if isinstance(inner, list) and len(inner) >= 2:
            parsed = inner

    # 2. 显式槽位对象列表 [{"slot": "1号", "output_text" | "deliveries": ...}, ...]
    if isinstance(parsed, list) and len(parsed) >= 2:
        items, seen = [], set()
        for entry in parsed:
            if not isinstance(entry, Mapping) or "slot" not in entry:
                return None
            slot = str(entry.get("slot") or "").strip()
            if not slot or slot in seen:
                return None
            seen.add(slot)
            body = entry.get("deliveries") if "deliveries" in entry else entry.get("output_text", entry.get("text"))
            norm = _norm_deliveries(body, turn)
            if norm is None:
                return None
            items.append({"slot": slot, "deliveries": norm})
        return items

    # 3. 顶层中性槽位字典 {"1号": ..., "2号": ...}
    if isinstance(parsed, Mapping) and len(parsed) >= 2 and all(_SLOT_KEY.fullmatch(str(k).strip()) for k in parsed):
        items = []
        for k, v in parsed.items():
            norm = _norm_deliveries(v, turn)
            if norm is None:
                return None
            items.append({"slot": str(k).strip(), "deliveries": norm})
        return items

    return None


def dispatch(view):
    deliveries = view.materials.get("case.deliveries") or []
    if try_structured_split(deliveries) is not None:
        return []
    return [{"id": "case", "tasks": ["split_candidates"]}]
