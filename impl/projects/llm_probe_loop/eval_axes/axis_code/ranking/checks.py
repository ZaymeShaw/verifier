"""对比排序轴 V7 校验：
1. 二维弱序 ranking 各档非空，摊平后与全部候选 slot 一一对应（不重不漏）；
2. 每个候选引用的 evidence 须逐字出自该候选自己的交付段落（防张冠李戴引到对手段落）；
3. 客观证据一致性：含必达未达期望、关联已证伪（refuted）事实、或本槽位分房兑现/达标未过的候选，不得标 gate=达标；
4. 硬底线单调性：gate=达标的候选在 ranking 中的档位必须严格排在 gate=未达标之前，gate=存疑不得排在 gate=达标之前。
"""
from collections.abc import Mapping
from impl.core.axis_loop.checks import SUBLOOP_CATEGORY, usable
from impl.core.axis_loop.text import leaves, quote_in_text


def _check_basis(view, cite, slot):
    ref, quote = cite["ref"], cite["quote"]
    why = usable(view, ref, SUBLOOP_CATEGORY, "search_knowledge")
    if why:
        return f"{slot}：basis 引用的 {ref} {why}"
    call = view.call(ref)
    if not any(i.get("status") == "found" for i in (call.structured or {}).get("items") or []):
        return f"{slot}：{ref} 未查到原文（not_found），不能作为 basis 依据"
    if not any(quote_in_text(quote, t) for t in [call.text, *leaves(call.structured)]):
        return f"{slot}：basis 引句 {quote[:40]!r} 没有逐字出现在 {ref} 的返回里"
    return ""


def _claims_by_slot(truth_mat):
    """兼容根级 truthfulness（dict）与分房 per_candidate 收拢的 truthfulness（list[{slot, value}]）。"""
    if truth_mat is None:
        return None, {}
    if isinstance(truth_mat, list):
        per_slot = {}
        for row in truth_mat:
            if isinstance(row, Mapping):
                slot = str(row.get("slot") or "")
                val = row.get("value") if isinstance(row.get("value"), Mapping) else {}
                per_slot[slot] = {c["claim_id"]: c for c in (val.get("claims") or []) if isinstance(c, Mapping) and "claim_id" in c}
        return "scoped", per_slot
    if isinstance(truth_mat, Mapping):
        return "root", {c["claim_id"]: c for c in (truth_mat.get("claims") or []) if isinstance(c, Mapping) and "claim_id" in c}
    return None, {}


def _scoped_verdicts(mat):
    if not isinstance(mat, list):
        return {}
    out = {}
    for row in mat:
        if isinstance(row, Mapping) and isinstance(row.get("value"), Mapping):
            out[str(row.get("slot") or "")] = row["value"].get("verdict")
    return out


def check(view):
    problems: list[str] = []
    split_items = (view.materials.get("result.split_candidates") or {}).get("items") or []
    slot_texts = {item["slot"]: leaves(item.get("deliveries") or []) for item in split_items}
    blocking_map = {
        b["expectation_id"]: b["blocking"]
        for b in (view.materials.get("result.blocking") or {}).get("items") or []
    }
    truth_mode, truth_claims = _claims_by_slot(view.materials.get("result.truthfulness"))
    scoped_ff = _scoped_verdicts(view.materials.get("result.fulfillment"))
    scoped_crit = _scoped_verdicts(view.materials.get("result.criteria"))

    candidates = view.own.get("candidates") or []
    by_slot = {}
    for cand in candidates:
        slot = cand["slot"]
        by_slot[slot] = cand
        own_texts = slot_texts.get(slot) or []
        bad_quotes = [q for q in cand.get("evidence") or [] if not any(quote_in_text(q, t) for t in own_texts)]
        if bad_quotes:
            problems.append(f"{slot}：evidence 引文未逐字出现在 {slot} 自身的交付中：{[q[:30] for q in bad_quotes]}")

        unmet_blocking = [eid for eid in cand.get("unmet_expectations") or [] if blocking_map.get(eid) is True]
        if cand["gate"] == "达标" and unmet_blocking:
            problems.append(f"{slot}：存在必达期望未满足 {unmet_blocking}，gate 不能标为「达标」")

        refs = cand.get("claim_refs") or []
        if refs and truth_mode is None:
            problems.append(f"{slot}：场景未启用 truthfulness，claim_refs 必须为 []")
        elif refs:
            pool = truth_claims.get(slot, {}) if truth_mode == "scoped" else truth_claims
            unknown = [r for r in refs if r not in pool]
            if unknown:
                problems.append(f"{slot}：claim_refs 含不存在或不属于本槽位的说法编号 {unknown}")
            refuted = [r for r in refs if r in pool and pool[r].get("verdict") == "refuted"]
            if cand["gate"] == "达标" and refuted:
                problems.append(f"{slot}：关联的核事实说法 {refuted} 已被证伪（refuted），gate 不能标为「达标」")

        if slot in scoped_ff:
            if scoped_ff[slot] == "not_fulfilled" and cand["gate"] == "达标":
                problems.append(f"{slot}：本槽位分房 fulfillment 结论为 not_fulfilled，gate 不能标为「达标」")
            if scoped_ff[slot] == "not_evaluable" and cand["gate"] == "达标":
                problems.append(f"{slot}：本槽位分房 fulfillment 结论为 not_evaluable，gate 不能标为「达标」")
        if slot in scoped_crit:
            if scoped_crit[slot] == "没达标" and cand["gate"] == "达标":
                problems.append(f"{slot}：本槽位分房 criteria 结论为「没达标」，gate 不能标为「达标」")
            if scoped_crit[slot] == "判不了" and cand["gate"] == "达标":
                problems.append(f"{slot}：本槽位分房 criteria 结论为「判不了」，gate 不能标为「达标」")

        for cite in cand.get("basis") or []:
            if err := _check_basis(view, cite, slot):
                problems.append(err)

    tiers = view.own.get("ranking") or []
    if not tiers or any(not isinstance(t, list) or not t for t in tiers):
        problems.append("ranking 必须是非空档位列表（每档至少一个 slot）")
        return problems

    flat = [s for t in tiers for s in t]
    want_slots = set(slot_texts)
    if len(flat) != len(set(flat)):
        problems.append(f"ranking 中存在重复出现的 slot：{flat}")
    elif set(flat) != want_slots:
        problems.append(f"ranking 必须不重不漏覆盖全部候选 {sorted(want_slots)}，当前为 {flat}")
    else:
        tier_of = {s: idx for idx, t in enumerate(tiers) for s in t}
        for s_hi, c_hi in by_slot.items():
            for s_lo, c_lo in by_slot.items():
                if c_hi["gate"] == "达标" and c_lo["gate"] == "未达标" and tier_of[s_hi] >= tier_of[s_lo]:
                    problems.append(f"硬底线单调性违规：{s_hi}（达标）在 ranking 中必须排在 {s_lo}（未达标）之前")
                if c_hi["gate"] == "达标" and c_lo["gate"] == "存疑" and tier_of[s_lo] < tier_of[s_hi]:
                    problems.append(f"硬底线单调性违规：{s_lo}（存疑）在 ranking 中不能排在 {s_hi}（达标）之前")
    return problems
