"""达标轴分发：本题在单题标准源里有登记才起 loop；未登记返回 []，0 次模型调用直接由 synth.py 产「不适用」。"""


def dispatch(view):
    text = str(view.materials.get("case.criteria") or "").strip()
    return [{"id": "case", "tasks": ["criteria"]}] if text else []
