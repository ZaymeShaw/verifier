"""达标轴逐条校验：条目非空且编号唯一；引了被证伪（refuted）的说法不得判达到；补查引文须真实命中。"""
from impl.core.axis_loop.checks import SUBLOOP_CATEGORY, usable
from impl.core.axis_loop.text import leaves, quote_in_text


def _check_basis(view, cite, cid):
    ref, quote = cite["ref"], cite["quote"]
    why = usable(view, ref, SUBLOOP_CATEGORY, "search_knowledge")
    if why:
        return f"{cid}：basis 引用的 {ref} {why}"
    call = view.call(ref)
    if not any(i.get("status") == "found" for i in (call.structured or {}).get("items") or []):
        return f"{cid}：{ref} 未查到原文（not_found），不能作为 basis 依据"
    if not any(quote_in_text(quote, t) for t in [call.text, *leaves(call.structured)]):
        return f"{cid}：basis 引句 {quote[:40]!r} 没有逐字出现在 {ref} 的返回里"
    return ""


def check(view):
    items = view.own.get("items") or []
    if not items:
        return ["case.criteria 非空，items 至少拆出一条评测标准"]
    truth = view.materials.get("result.truthfulness") or {}
    claims = {c["claim_id"]: c for c in truth.get("claims") or []}
    problems, seen = [], set()
    for item in items:
        cid = str(item.get("criterion_id") or "").strip()
        if not cid:
            problems.append("criterion_id 不能为空")
            continue
        if cid in seen:
            problems.append(f"criterion_id 重复：{cid}")
        seen.add(cid)
        if not str(item.get("statement") or "").strip():
            problems.append(f"{cid}：statement 不能为空")
        if item["verdict"] == "达到":
            refuted = [r for r in item["claim_refs"] if r in claims and claims[r].get("verdict") == "refuted"]
            if refuted:
                problems.append(f"{cid}：引用的核事实说法 {refuted} 已被证伪（refuted），不能判「达到」")
        for cite in item.get("basis") or []:
            if err := _check_basis(view, cite, cid):
                problems.append(err)
    return problems
