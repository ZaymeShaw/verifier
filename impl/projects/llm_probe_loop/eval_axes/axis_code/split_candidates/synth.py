"""候选切分合成：快路径直接解结构化 JSON，自由文本路径按校验通过的起止锚点无损切片。"""
from impl.projects.llm_probe_loop.eval_axes.axis_code.loops.split_candidates.dispatch import try_structured_split
from impl.projects.llm_probe_loop.eval_axes.axis_code.split_candidates.checks import locate_segments


def synthesize(view):
    deliveries = view.materials.get("case.deliveries") or []
    if not view.parts:
        items = try_structured_split(deliveries)
        if not items:
            raise ValueError("split_candidates 快路径解析失败")
        slots = "、".join(i["slot"] for i in items)
        return {"verdict": "split", "reason": f"结构化直拆 {len(items)} 份候选：{slots}", "segments": [], "items": items}

    turn = str(deliveries[0].get("turn") or "t1")
    raw = str(deliveries[0].get("output_text") or "")
    segments = list(view.parts[0]["result"]["segments"])
    sliced, problems = locate_segments(raw, segments)
    if problems:
        raise ValueError("；".join(problems))
    items = [{"slot": slot, "deliveries": [{"turn": turn, "output_text": body}]} for slot, body in sliced]
    slots = "、".join(i["slot"] for i in items)
    return {"verdict": "split", "reason": f"按原文锚点切分 {len(items)} 份候选：{slots}", "segments": segments, "items": items}
