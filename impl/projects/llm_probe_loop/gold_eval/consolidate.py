"""把数据集目录下的 drafts.json 与 human.json 合成为 gold.json。

人工标注过的题以 human.json 为准（保留起草查证记录在 draft_why），其余沿用定稿起草结论。
用法：
  python -m impl.projects.llm_probe_loop.gold_eval.consolidate [--dataset dataset-a-120] [--accept-score 0.5]
"""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path
from typing import Any, Mapping

from . import DEFAULT_DATASET, LABELS, dataset_dir

DEFAULT_ACCEPT_SCORE = 0.5


def _human_entry(cid: str, h: Mapping[str, Any], draft_why: str, accept_score: float) -> dict[str, Any]:
    primary = list(h["primary"])
    accept = list(h.get("accept") or [])
    labels = primary + accept
    if not primary or len(set(labels)) != len(labels) or not (set(labels) <= set(LABELS)):
        raise ValueError(f"{cid}: 非法标签配置 primary={primary}, accept={accept}")
    reasons = dict(h["reasons"])
    if set(reasons) != set(labels):
        raise ValueError(f"{cid}: 每个得分标签都必须有对应理由，当前 reasons={list(reasons)} vs labels={labels}")
    entry: dict[str, Any] = {
        "scores": {
            **{label: 1.0 for label in primary},
            **{label: accept_score for label in accept},
        },
        # 三种标签都接受的题不计标签分，只核对评测器理由与 reasons 是否吻合
        "label_scored": len(labels) < len(LABELS),
        "reasons": reasons,
        "source": f"human-{h['batch']}",
    }
    if h.get("note"):
        entry["note"] = h["note"]
    entry["draft_why"] = draft_why
    return entry


def consolidate(
    dataset: str = DEFAULT_DATASET,
    *,
    accept_score: float = DEFAULT_ACCEPT_SCORE,
    repo_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    if not (0.0 < accept_score <= 1.0):
        raise ValueError(f"accept_score 必须在 (0, 1] 之间: {accept_score}")
    here = dataset_dir(dataset, repo_root=repo_root)
    drafts: dict[str, dict[str, Any]] = json.loads((here / "drafts.json").read_text(encoding="utf-8"))
    human: dict[str, dict[str, Any]] = json.loads((here / "human.json").read_text(encoding="utf-8"))
    unknown_human = set(human) - set(drafts)
    if unknown_human:
        raise ValueError(f"human.json 含未知题号: {sorted(unknown_human)}")

    gold: dict[str, dict[str, Any]] = {}
    for cid, d in drafts.items():
        if cid in human:
            entry = _human_entry(cid, human[cid], d["why"], accept_score)
        else:
            if d.get("ask") or d.get("accept"):
                raise ValueError(f"{cid}: 起草稿仍含待定项 (ask/accept)，必须经人工标注后才能固化")
            label = d["gold"]
            if label not in LABELS:
                raise ValueError(f"{cid}: 非法起草标签 {label!r}")
            entry = {
                "scores": {label: 1.0},
                "label_scored": True,
                "reasons": {label: d["why"]},
                "source": "draft",
                "basis": d["basis"],
            }
        entry["trace_ids"] = list(d["trace_ids"])
        entry["turns"] = int(d["turns"])
        gold[cid] = entry

    (here / "gold.json").write_text(
        json.dumps(gold, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    return gold


def _top_labels(entry: Mapping[str, Any]) -> str:
    return "+".join(label for label in LABELS if entry["scores"].get(label) == 1.0)


def main() -> None:
    ap = argparse.ArgumentParser(description="从 human.json + drafts.json 合成 gold.json")
    ap.add_argument("--dataset", default=DEFAULT_DATASET, help="数据集目录名（默认 dataset-a-120）")
    ap.add_argument("--accept-score", type=float, default=DEFAULT_ACCEPT_SCORE, help="备选标签分值（默认 0.5）")
    args = ap.parse_args()

    gold = consolidate(args.dataset, accept_score=args.accept_score)
    print(f"已合成 {len(gold)} 题:", dict(collections.Counter(_top_labels(v) for v in gold.values())))
    for cat in "ABCDEF":
        sub = [v for k, v in gold.items() if k.startswith(cat)]
        if sub:
            print(f"  {cat}:", dict(collections.Counter(_top_labels(v) for v in sub)))
    print("来源:", dict(collections.Counter(v["source"] for v in gold.values())))
    print("含备选分:", [k for k, v in gold.items() if any(0.0 < s < 1.0 for s in v["scores"].values())])
    print("并列主标:", [k for k, v in gold.items() if "+" in _top_labels(v)])
    print("只看理由 (label_scored=false):", [k for k, v in gold.items() if not v["label_scored"]])


if __name__ == "__main__":
    main()
