"""对比排序轴确定性合成：
- 派生四态 verdict（优 / 劣 / 平等 / 判不了，以首顺位候选为参照）；
- 派生区分性质 win_basis（hard 硬底线胜负 / soft 同水位软排序胜负 / tie 并列持平 / undecidable 判不了）；
- 派生逐槽位客观计分 scores（归一化软排序 Borda 分 rank_score、HealthBench 式期望达成率 rubric_score 与必达项达成率）。
"""


def synthesize(view):
    split_items = (view.materials.get("result.split_candidates") or {}).get("items") or []
    slot_order = [item["slot"] for item in split_items]
    total_k = len(slot_order)
    first_slot = slot_order[0]

    expectations = (view.materials.get("result.expectations") or {}).get("expectations") or []
    blocking_ids = {
        b["expectation_id"]
        for b in ((view.materials.get("result.blocking") or {}).get("items") or [])
        if b["blocking"] is True
    }
    total_exp = len(expectations)
    total_blk = len(blocking_ids)

    candidates = list(view.own["candidates"])
    cand_by_slot = {c["slot"]: c for c in candidates}
    tiers = [list(t) for t in view.own["ranking"]]
    tier_of = {s: idx for idx, t in enumerate(tiers) for s in t}

    top = tiers[0]
    top_gates = {cand_by_slot[s]["gate"] for s in top}
    if "存疑" in top_gates:
        verdict = "判不了"
        win_basis = "undecidable"
    elif len(tiers) == 1:
        verdict = "平等"
        win_basis = "tie"
    else:
        verdict = "优" if first_slot in top else "劣"
        runner_up_gates = {cand_by_slot[s]["gate"] for s in tiers[1]}
        win_basis = "hard" if top_gates != runner_up_gates else "soft"

    scores = []
    for slot in slot_order:
        cand = cand_by_slot[slot]
        t_idx = tier_of[slot]
        beaten = sum(len(t) for t in tiers[t_idx + 1:])
        tied_others = len(tiers[t_idx]) - 1
        rank_score = round((beaten + 0.5 * tied_others) / (total_k - 1), 6) if total_k > 1 else 1.0
        unmet = set(cand.get("unmet_expectations") or [])
        rubric_score = round(max(0, total_exp - len(unmet)) / total_exp, 6) if total_exp else 1.0
        unmet_blk = unmet & blocking_ids
        blk_score = round(max(0, total_blk - len(unmet_blk)) / total_blk, 6) if total_blk else 1.0
        scores.append({
            "slot": slot,
            "gate": cand["gate"],
            "tier": t_idx + 1,
            "rank_score": rank_score,
            "rubric_score": rubric_score,
            "blocking_rubric_score": blk_score,
        })

    return {
        "verdict": verdict,
        "win_basis": win_basis,
        "scores": scores,
    }
