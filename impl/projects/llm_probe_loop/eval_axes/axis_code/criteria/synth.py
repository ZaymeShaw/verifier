"""达标轴合成：未登记单题标准的普通题直接产「不适用」；已登记的题按必达项（blocking）逐条结论确定性汇总。"""


def synthesize(view):
    if not view.parts:
        return {"verdict": "不适用", "reason": "本题未登记特定评测标准", "items": []}
    items = list(view.parts[0]["result"]["items"])
    blocking = [i for i in items if i["blocking"]]
    failed = [i for i in blocking if i["verdict"] == "没达到"]
    unknown = [i for i in blocking if i["verdict"] == "判不了"]
    non_blocking_gaps = [i for i in items if not i["blocking"] and i["verdict"] != "达到"]

    if failed:
        verdict = "没达标"
        detail = "；".join(f"{i['criterion_id']}（{i['statement']}）：{i['reason']}" for i in failed)
        reason = f"没达标（{len(failed)}/{len(blocking)} 项必达标准未达到）：{detail}"
    elif unknown:
        verdict = "判不了"
        detail = "；".join(f"{i['criterion_id']}（{i['statement']}）：{i['reason']}" for i in unknown)
        reason = f"判不了（{len(unknown)}/{len(blocking)} 项必达标准证据不足）：{detail}"
    else:
        verdict = "达标"
        reason = f"达标：全部 {len(blocking)} 项必达标准均已达到" if blocking else f"达标：共 {len(items)} 项非阻断标准已核对"

    if non_blocking_gaps:
        extra = "、".join(f"{i['criterion_id']}={i['verdict']}" for i in non_blocking_gaps)
        reason += f"（另有非必达项未达：{extra}）"
    return {"verdict": verdict, "reason": reason, "items": items}
