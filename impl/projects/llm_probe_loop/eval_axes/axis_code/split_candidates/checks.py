"""自由文本候选切分校验：至少 2 个候选、slot 唯一、起止锚点在交付原文中按顺序无重叠定位。"""
from impl.core.axis_loop.text import quote_in_text


def locate_segments(raw: str, segments: list[dict]) -> tuple[list[tuple[str, str]], list[str]]:
    problems: list[str] = []
    if len(segments) < 2:
        return [], ["对比评测至少需要从交付文本中拆出 2 份候选回答（当前不足 2 份）"]
    seen: set[str] = set()
    cursor = 0
    sliced: list[tuple[str, str]] = []
    for idx, seg in enumerate(segments, 1):
        slot = str(seg.get("slot") or "").strip()
        start_a = str(seg.get("start_anchor") or "")
        end_a = str(seg.get("end_anchor") or "")
        if not slot:
            problems.append(f"第 {idx} 段 slot 不能为空")
            continue
        if slot in seen:
            problems.append(f"slot 重复：{slot!r}")
            continue
        seen.add(slot)
        if not start_a.strip() or not end_a.strip():
            problems.append(f"{slot}：start_anchor 与 end_anchor 不能为空")
            continue
        start_pos = raw.find(start_a, cursor)
        if start_pos < 0:
            if quote_in_text(start_a, raw):
                problems.append(f"{slot}：start_anchor 须与原文字面空白/标点完全一致且排在前一段之后：{start_a[:30]!r}")
            else:
                problems.append(f"{slot}：start_anchor 未出现在原文剩余部分：{start_a[:30]!r}")
            continue
        search_from = start_pos if end_a == start_a else start_pos + len(start_a)
        end_pos = raw.find(end_a, search_from)
        if end_pos < 0:
            # 允许短段落 start_anchor 与 end_anchor 部分重叠
            end_pos = raw.find(end_a, start_pos)
        if end_pos < 0 or end_pos + len(end_a) < start_pos + len(start_a):
            problems.append(f"{slot}：end_anchor 未出现在该段 start_anchor 之后：{end_a[:30]!r}")
            continue
        finish = end_pos + len(end_a)
        body = raw[start_pos:finish].strip()
        if not body:
            problems.append(f"{slot}：切出的候选内容为空")
            continue
        sliced.append((slot, body))
        cursor = finish
    return sliced, problems


def check(view):
    deliveries = view.materials.get("case.deliveries") or []
    if len(deliveries) != 1:
        return ["自由文本切分仅支持单轮合并交付（turn 数量需为 1）"]
    raw = str(deliveries[0].get("output_text") or "")
    _, problems = locate_segments(raw, view.own.get("segments") or [])
    return problems
