"""Copy persisted MockCase inputs for capability-map scenes; never copy run stores."""
from __future__ import annotations

import copy
from typing import Any
from uuid import uuid4

from .mock import parse_mock_case


def copy_mock_cases(cases: list[dict[str, Any]], project: str, source: str, target: str) -> list[dict[str, Any]]:
    """Actual capability_ref wins over a display-only scenario label.

    Only protocol request envelopes are rebound. Business payloads, references and
    conversation prefixes are inputs and must not undergo recursive replacement.
    """
    result = []
    for raw in cases:
        case = parse_mock_case(raw, project_id=project)
        association = str(case.live_request.get("capability_ref") or "").strip() or case.scenario
        if association != source:
            continue
        cloned = copy.deepcopy(raw)
        cloned.update(id=f"{target}-{uuid4().hex}", scenario=target, output=None)
        if isinstance(cloned.get("intent"), dict):
            cloned["intent"]["scenario"] = target
        _rebind_request(cloned["live_request"], source, target)
        seed = cloned.get("seed") or {}
        for turn in seed.get("turns") or []:
            # These are recorded results, not inputs or provided reference answers.
            for key in ("extracted_output", "assistant", "status", "error", "trace", "judge", "attribute"):
                turn.pop(key, None)
            _rebind_turn(turn, source, target)
        for item in seed.get("prefix") or []:
            _rebind_turn(item, source, target)
        result.append(cloned)
    return result


def _rebind_request(request: dict[str, Any], source: str, target: str) -> None:
    ref = str(request.get("capability_ref") or "").strip()
    if not ref or ref == source:
        request["capability_ref"] = target
    request.pop("business_trace_association", None)


def _rebind_turn(turn: dict[str, Any], source: str, target: str) -> None:
    request = turn.get("request")
    if isinstance(request, dict) and request:
        _rebind_request(request, source, target)
    message = turn.get("message") or {}
    if message.get("type") == "request" and isinstance(message.get("payload"), dict):
        _rebind_request(message["payload"], source, target)
