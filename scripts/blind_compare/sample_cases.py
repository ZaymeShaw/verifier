"""从 120 题基准集抽样并冻结盲测对比题集（cases.json + cases_meta.json）。

设计原则：
- 为保证多模型盲测的输入严格同一起跑线（零会话分叉污染），默认抽取单轮高区分度题目（A/B/C/D 四类全覆盖），
  支持按题号显式指定（--case-ids）或分层固定随机种子抽样（--count / --seed）；
- 生成的 cases.json 将 capability_ref 重绑到目标对比场景（如 blind-insurance-route-a），并剥离原题号中的
  模型/数据集标识（改用中性题号如 bc-01..bc-10，同时在外部 cases_meta.json 记录原始题号与 Gold 参考标注）。
"""
from __future__ import annotations

import argparse
import copy
import json
import random
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

# 默认精选的 10 道高区分度代表题（覆盖 A 单域严约束、B 跨工具复合、C 多对象/条款对比、D 澄清与条件兜底）
DEFAULT_REPRESENTATIVE_SHORT_IDS = (
    "A01",  # 客户多张保单逐张累计已交保费 + 显式负向约束「别给我合计数」
    "A02",  # 核实客户名下保单数量与各自当前状态
    "B01",  # 客户资料 + 已有保单盘点 + 拜访前准备三个开场问题（既有硬事实又有软质量区分）
    "B02",  # 先核实是否投保指定重疾险，再解释该产品的等待期条款
    "B05",  # 保单查询 + 产品责任/条款复合问答
    "C01",  # 两张指定保单的投保人/被保人核查 + 角色概念区分
    "C02",  # 两款产品（重疾险 vs 养老年金）等待期与免责范围客观对比
    "C06",  # 跨对象/跨产品对比核查
    "D01",  # 同姓+生日月份+性别多客户升序列出待选澄清（严禁未确认先查详情）
    "D02",  # 查不存在客户资料时的如实说明缺口 + 电子保单获取方式条件兜底
)

_SHORT_ID_RE = re.compile(r"([A-F]\d{2})$")


def _short_id(case_id: str) -> str:
    m = _SHORT_ID_RE.search(case_id)
    return m.group(1) if m else case_id


def sample_cases(
    source_cases_path: Path,
    *,
    scenario_id: str = "blind-insurance-route-a",
    short_ids: Optional[Sequence[str]] = None,
    count: int = 10,
    seed: int = 20261201,
    gold_path: Optional[Path] = None,
    single_turn_only: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """返回 (frozen_cases, cases_meta_by_blind_case_id)。"""
    raw_cases = json.loads(source_cases_path.read_text(encoding="utf-8"))
    if isinstance(raw_cases, Mapping) and "cases" in raw_cases:
        raw_cases = raw_cases["cases"]
    if not isinstance(raw_cases, list):
        raise ValueError(f"{source_cases_path}: 期望题目数组")

    gold_map: dict[str, Any] = {}
    if gold_path and gold_path.is_file():
        gold_map = json.loads(gold_path.read_text(encoding="utf-8"))

    by_short: dict[str, dict[str, Any]] = {}
    for c in raw_cases:
        if not isinstance(c, Mapping) or not c.get("id"):
            continue
        if single_turn_only and c.get("seed") is not None:
            continue
        sid = _short_id(str(c["id"]))
        by_short[sid] = dict(c)

    if short_ids:
        chosen_sids = [s.strip() for s in short_ids if s.strip()]
        missing = [s for s in chosen_sids if s not in by_short]
        if missing:
            raise ValueError(f"未在单轮题池中找到指定题号：{missing}")
    elif count == len(DEFAULT_REPRESENTATIVE_SHORT_IDS) and all(s in by_short for s in DEFAULT_REPRESENTATIVE_SHORT_IDS):
        chosen_sids = list(DEFAULT_REPRESENTATIVE_SHORT_IDS)
    else:
        rng = random.Random(seed)
        buckets: dict[str, list[str]] = {}
        for sid in sorted(by_short):
            buckets.setdefault(sid[0], []).append(sid)
        for lst in buckets.values():
            rng.shuffle(lst)
        chosen_sids = []
        keys = sorted(buckets)
        idx = 0
        while len(chosen_sids) < count and any(buckets.values()):
            b = keys[idx % len(keys)]
            idx += 1
            if buckets[b]:
                chosen_sids.append(buckets[b].pop(0))

    frozen_cases: list[dict[str, Any]] = []
    meta_by_id: dict[str, dict[str, Any]] = {}
    for i, sid in enumerate(chosen_sids, 1):
        orig = copy.deepcopy(by_short[sid])
        blind_cid = f"bc-{i:02d}"
        live_req = copy.deepcopy(orig.get("live_request") or {})
        live_req["capability_ref"] = scenario_id
        body = live_req.get("body") if isinstance(live_req.get("body"), Mapping) else {}
        msgs = body.get("messages") or []
        question = str(msgs[-1].get("content") or "") if msgs else ""

        frozen_cases.append({
            "id": blind_cid,
            "project_id": "llm_probe_loop",
            "scenario": scenario_id,
            "live_request": live_req,
            "output": None,
            "reference": None,
        })

        g = gold_map.get(sid) if isinstance(gold_map.get(sid), Mapping) else {}
        g_scores = g.get("scores") if isinstance(g.get("scores"), Mapping) else {}
        g_reasons = g.get("reasons") if isinstance(g.get("reasons"), Mapping) else {}
        gold_label = next(iter(g_scores.keys()), "")
        gold_reason = next(iter(g_reasons.values()), "")
        meta_by_id[blind_cid] = {
            "blind_case_id": blind_cid,
            "short_id": sid,
            "category": sid[0],
            "original_case_id": str(orig["id"]),
            "question": question,
            "original_35b_gold_label": gold_label,
            "original_35b_gold_reason": gold_reason,
        }
    return frozen_cases, meta_by_id


def add_sample_subparser(sub: Any) -> Any:
    p = sub.add_parser("sample", help="从基准题集抽样并冻结盲测题目（输出 cases.json 与外部 cases_meta.json）")
    p.add_argument("--source-cases", required=True, help="源 mock_cases-120.json 路径")
    p.add_argument("--gold", default="", help="可选 dataset-a-120/gold.json 路径（仅写入外部 cases_meta.json 供评后对照）")
    p.add_argument("--scenario", default="blind-insurance-route-a", help="目标对比场景 ID")
    p.add_argument("--case-ids", default="", help="可选逗号分隔短题号（如 A01,A02,B01...）；留空默认取 10 道分层代表题")
    p.add_argument("--count", type=int, default=10, help="抽样题数（默认 10）")
    p.add_argument("--seed", type=int, default=20261201, help="分层随机种子")
    p.add_argument("--out-dir", required=True, help="实验输出目录（写入 cases.json 与 secret/cases_meta.json）")
    return p


def run_sample_cli(args: argparse.Namespace) -> int:
    short_ids = [x.strip() for x in args.case_ids.split(",") if x.strip()] if args.case_ids else None
    gold_path = Path(args.gold) if args.gold else None
    cases, meta = sample_cases(
        Path(args.source_cases),
        scenario_id=args.scenario,
        short_ids=short_ids,
        count=args.count,
        seed=args.seed,
        gold_path=gold_path,
    )
    out_dir = Path(args.out_dir)
    cases_path = out_dir / "cases.json"
    meta_path = out_dir / "secret" / "cases_meta.json"
    cases_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    cases_path.write_text(json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    summary_rows = [f"{cid}<-{m['short_id']}({m['original_35b_gold_label'] or 'n/a'}): {m['question'][:42]}" for cid, m in meta.items()]
    print(f"已冻结 {len(cases)} 道盲测题目 -> {cases_path}")
    for row in summary_rows:
        print("  -", row)
    return 0
