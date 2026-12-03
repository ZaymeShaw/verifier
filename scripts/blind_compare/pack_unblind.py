"""盲测多模型对比：盲化乱序打包（pack）与评后解密复原统计（unblind）。

设计边界：
- 评测阶段零身份泄漏：pack 剥离模型名、会话号、追踪号、耗时与元数据，逐题独立密码学随机打乱槽位（1号、2号…），
  生成只含中性槽位的 case_outputs 数据源，并将真实映射密存至评测库外的 blind_key.json；
- 评后一键复原聚合：unblind 读取评测结果与 blind_key.json（可选交叉核对 gold.json），还原每题各模型真实水位、
  硬底线胜负、同水位软排序胜负、HealthBench 式期望达成率、归一化 Borda 软排序分（rank_score）与 Bradley-Terry Elo。
"""
from __future__ import annotations

import argparse
import json
import math
import random
import secrets
import sqlite3
from collections.abc import Mapping, Sequence
from itertools import combinations
from pathlib import Path
from typing import Any, Optional
from urllib import request as urlrequest

# 典型传输层或追踪元数据字段：在整包 JSON 作为交付物时自动剥离，防身份/会话泄漏
_STRIP_TRANSPORT_KEYS = frozenset({
    "trace_id", "session_id", "conversation_id", "run_id", "request_id",
    "model", "model_id", "latency_ms", "elapsed_ms", "usage",
})


def _extract_path(obj: Any, dotted: str) -> Any:
    cur = obj
    for part in [p for p in dotted.split(".") if p]:
        if isinstance(cur, Mapping):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def sanitize_delivery_payload(raw: Any) -> Any:
    """递归剥离传输/追踪/模型标识元数据键，保留业务交付内容。"""
    if isinstance(raw, Mapping):
        return {
            k: sanitize_delivery_payload(v)
            for k, v in raw.items()
            if str(k) not in _STRIP_TRANSPORT_KEYS
        }
    if isinstance(raw, list):
        return [sanitize_delivery_payload(x) for x in raw]
    return raw


def _coerce_delivery_text(raw: Any, extract_field: str = "") -> str:
    if extract_field and isinstance(raw, (Mapping, list)):
        raw = _extract_path(raw, extract_field)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError("候选输出文本为空")
        return raw
    if isinstance(raw, Mapping):
        if isinstance(raw.get("run"), Mapping):
            return _coerce_delivery_text(raw["run"], extract_field)
        if isinstance(raw.get("trace"), Mapping):
            return _coerce_delivery_text(raw["trace"], extract_field)
        if isinstance(raw.get("extracted_output"), Mapping) and "output_text" in raw["extracted_output"]:
            return _coerce_delivery_text(raw["extracted_output"]["output_text"])
        if "output_text" in raw and isinstance(raw["output_text"], str):
            return _coerce_delivery_text(raw["output_text"])
        if "delivery" in raw and isinstance(raw["delivery"], (str, Mapping)):
            return _coerce_delivery_text(raw["delivery"])
        if "output" in raw and isinstance(raw["output"], (str, Mapping)):
            return _coerce_delivery_text(raw["output"])
        if "response" in raw and isinstance(raw["response"], str):
            return _coerce_delivery_text(raw["response"])
        # 若只是纯单字段 answer 对象，直接抽字符串；若同时带 gaps / fact_refs / sources 等交付字段则脱敏后整包序列化
        biz_clean = sanitize_delivery_payload(raw)
        if set(biz_clean) == {"answer"} and isinstance(biz_clean["answer"], str):
            return _coerce_delivery_text(biz_clean["answer"])
        raw = biz_clean
    if raw is None:
        raise ValueError("候选输出缺失（None）")
    text = json.dumps(raw, ensure_ascii=False)
    if not text.strip() or text in ("{}", "[]", '""'):
        raise ValueError("候选输出为空对象")
    return text


def load_model_outputs_file(path: Path, *, extract_field: str = "") -> dict[str, str]:
    """从 JSON / JSONL / verifier 批次文件读取 {case_id: 纯交付文本}。"""
    raw_text = path.read_text(encoding="utf-8").strip()
    if not raw_text:
        raise ValueError(f"{path}: 文件为空")
    if path.suffix.lower() == ".jsonl":
        parsed: Any = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    else:
        parsed = json.loads(raw_text)

    if isinstance(parsed, Mapping) and "data" in parsed and isinstance(parsed["data"], Mapping) and "events" in parsed["data"]:
        parsed = parsed["data"]
    if isinstance(parsed, Mapping) and isinstance(parsed.get("events"), list):
        parsed = parsed["events"]
    if isinstance(parsed, Mapping) and parsed.get("type") == "case_outputs" and isinstance(parsed.get("cases"), Mapping):
        parsed = parsed["cases"]

    out: dict[str, str] = {}
    if isinstance(parsed, Mapping):
        for cid, val in parsed.items():
            key = str(cid).strip()
            if key:
                out[key] = _coerce_delivery_text(val, extract_field)
        return out
    if isinstance(parsed, list):
        for idx, item in enumerate(parsed):
            if not isinstance(item, Mapping):
                raise ValueError(f"{path}[{idx}] 必须是对象")
            cid = str(item.get("case_id") or item.get("id") or (item.get("case") or {}).get("case_id") or "").strip()
            if not cid:
                raise ValueError(f"{path}[{idx}] 缺少 case_id")
            payload = item.get("run") if "run" in item else item
            out[cid] = _coerce_delivery_text(payload, extract_field)
        return out
    raise ValueError(f"{path}: 不支持的数据结构")


def invoke_endpoint_for_cases(
    cases: Sequence[Mapping[str, Any]], url: str, *, timeout: float = 60.0, extract_field: str = "",
) -> dict[str, str]:
    """按 cases.json 逐题请求在线 HTTP 接口，仅提取纯交付文本（剥离响应头、耗时与模型字段）。"""
    out: dict[str, str] = {}
    for case in cases:
        cid = str(case.get("case_id") or case.get("id") or "").strip()
        if not cid:
            continue
        live_req = case.get("live_request") if isinstance(case.get("live_request"), Mapping) else {}
        body = live_req.get("body") if isinstance(live_req.get("body"), Mapping) else {"input": case.get("input")}
        headers = {"Content-Type": "application/json"}
        if isinstance(live_req.get("headers"), Mapping):
            headers.update({str(k): str(v) for k, v in live_req["headers"].items()})
        method = str(live_req.get("method") or "POST").upper()
        req = urlrequest.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method=method)
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            resp_text = resp.read().decode("utf-8")
        try:
            resp_obj = json.loads(resp_text)
        except ValueError:
            resp_obj = resp_text
        show = live_req.get("show_schema")
        field = extract_field or (show if isinstance(show, str) else "")
        out[cid] = _coerce_delivery_text(resp_obj, field)
    return out


def pack_blind_outputs(
    runs_by_model: Mapping[str, Mapping[str, str]],
    *,
    case_ids: Optional[Sequence[str]] = None,
    fmt: str = "json",
    description: str = "盲测多候选离线交付源",
    seed: Optional[int] = None,
    allow_label_in_text: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """将多个模型的 {case_id: 交付文本} 逐题独立随机盲化，返回 (case_outputs_entry, blind_key)。"""
    models = [str(m).strip() for m in runs_by_model]
    if len(models) < 2 or len(set(models)) != len(models) or any(not m for m in models):
        raise ValueError("pack 至少需要 2 个不重名的非空模型标识")
    if fmt not in ("json", "text"):
        raise ValueError("fmt 只能是 json 或 text")

    if case_ids is None:
        common = set.intersection(*(set(runs_by_model[m]) for m in models))
        ordered_cids = sorted(common)
    else:
        ordered_cids = [str(c).strip() for c in case_ids if str(c).strip()]
    if not ordered_cids:
        raise ValueError("没有可打包的公共 case_id")

    rng: Any = random.Random(seed) if seed is not None else secrets.SystemRandom()
    packed_cases: dict[str, Any] = {}
    key_cases: dict[str, dict[str, str]] = {}

    for cid in ordered_cids:
        missing = [m for m in models if cid not in runs_by_model[m]]
        if missing:
            raise ValueError(f"case_id {cid!r} 在以下模型输出中缺失：{missing}")
        order = list(models)
        rng.shuffle(order)
        slot_to_model: dict[str, str] = {}
        slot_to_text: dict[str, str] = {}
        for idx, model_name in enumerate(order, 1):
            slot = f"{idx}号"
            text = str(runs_by_model[model_name][cid])
            if not text.strip():
                raise ValueError(f"case_id {cid!r} 的模型 {model_name!r} 输出为空")
            if not allow_label_in_text:
                leaked = [m for m in models if len(m) >= 3 and m.lower() in text.lower()]
                if leaked:
                    raise ValueError(
                        f"case_id {cid!r} 的候选正文中疑似包含模型标识 {leaked}，"
                        "已阻断防泄漏（确需放行可传 --allow-label-in-text）"
                    )
            slot_to_model[slot] = model_name
            slot_to_text[slot] = text
        key_cases[cid] = slot_to_model
        if fmt == "json":
            packed_cases[cid] = slot_to_text
        else:
            packed_cases[cid] = "\n\n".join(f"=== {slot} ===\n{txt}" for slot, txt in slot_to_text.items())

    source_entry = {
        "type": "case_outputs",
        "description": description,
        "cases": packed_cases,
    }
    blind_key = {
        "models": models,
        "cases": key_cases,
    }
    return source_entry, blind_key


def _extract_ranking_output(record: Any) -> Optional[dict[str, Any]]:
    if not isinstance(record, Mapping):
        return None
    if record.get("type_id") == "ranking" and isinstance(record.get("output"), Mapping):
        return dict(record["output"]) if record.get("status") == "succeeded" else None
    if "ranking" in record and "candidates" in record and "scores" in record:
        return dict(record)
    for sub_key in ("run", "eval_axes", "process_report"):
        if isinstance(record.get(sub_key), Mapping):
            found = _extract_ranking_output(record[sub_key])
            if found is not None:
                return found
    results = record.get("results")
    if isinstance(results, list):
        for r in results:
            if isinstance(r, Mapping) and r.get("type_id") == "ranking":
                return dict(r["output"]) if r.get("status") == "succeeded" and isinstance(r.get("output"), Mapping) else None
    return None


def load_ranking_runs(source: str, *, project: str = "llm_probe_loop") -> dict[str, dict[str, Any]]:
    """从导出批次 JSON、单题报告目录或 SQLite（latest_runs.sqlite3）读取 {case_id: ranking_output}。"""
    p = Path(source)
    if p.is_file() and p.suffix.lower() in (".sqlite", ".sqlite3", ".db"):
        conn = sqlite3.connect(p)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT case_json, run_json FROM current_cases WHERE project=? ORDER BY position",
                (project,),
            ).fetchall()
        finally:
            conn.close()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            if not row["run_json"]:
                continue
            case_obj = json.loads(row["case_json"])
            run_obj = json.loads(row["run_json"])
            cid = str(case_obj.get("case_id") or case_obj.get("id") or (run_obj.get("trace") or {}).get("case_id") or "").strip()
            r_out = _extract_ranking_output(run_obj)
            if cid and r_out is not None:
                out[cid] = r_out
        return out

    if p.is_dir():
        out = {}
        for f in sorted(p.glob("*.json")):
            data = json.loads(f.read_text(encoding="utf-8"))
            cid = str(data.get("case_id") or data.get("id") or f.stem).strip()
            r_out = _extract_ranking_output(data)
            if cid and r_out is not None:
                out[cid] = r_out
        return out

    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, Mapping) and "data" in data and isinstance(data["data"], Mapping):
        data = data["data"]
    if isinstance(data, Mapping) and isinstance(data.get("events"), list):
        data = data["events"]
    out = {}
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, Mapping):
                continue
            cid = str(item.get("case_id") or item.get("id") or (item.get("trace") or {}).get("case_id") or "").strip()
            r_out = _extract_ranking_output(item)
            if cid and r_out is not None:
                out[cid] = r_out
        return out
    if isinstance(data, Mapping):
        for cid, val in data.items():
            r_out = _extract_ranking_output(val)
            if r_out is not None:
                out[str(cid).strip()] = r_out
        return out
    raise ValueError(f"无法从 {source!r} 解析对比排序结果")


def _fit_bradley_terry_elo(
    models: Sequence[str],
    comparisons: Sequence[tuple[str, str, float]],
    *,
    anchor: float = 1500.0,
    scale: float = 400.0,
    iters: int = 200,
) -> dict[str, float]:
    """用带弱正则的 Bradley-Terry 最大似然（平局计各 0.5 胜）拟合多模型 Elo 分（均值锚定 1500）。"""
    if not models:
        return {}
    theta = {m: 0.0 for m in models}
    if not comparisons:
        return {m: round(anchor, 1) for m in models}
    lr = 0.25
    l2 = 1e-3
    for _ in range(iters):
        grad = {m: -l2 * theta[m] for m in models}
        for a, b, score_a in comparisons:
            diff = max(-20.0, min(20.0, theta[a] - theta[b]))
            prob_a = 1.0 / (1.0 + math.exp(-diff))
            err = score_a - prob_a
            grad[a] += err
            grad[b] -= err
        for m in models:
            theta[m] += lr * grad[m] / max(1, len(comparisons))
        mean_t = sum(theta.values()) / len(models)
        for m in models:
            theta[m] -= mean_t
    factor = scale / math.log(10.0)
    return {m: round(anchor + factor * theta[m], 1) for m in models}


def unblind_results(
    ranking_by_case: Mapping[str, Mapping[str, Any]],
    blind_key: Mapping[str, Any],
    *,
    cases_meta: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> dict[str, Any]:
    """结合 blind_key 还原真实模型身份，计算客观水位达标率、软排序胜率、期望达成率与两两胜平负矩阵。"""
    key_cases = blind_key.get("cases") if isinstance(blind_key.get("cases"), Mapping) else {}
    models = list(blind_key.get("models") or sorted({m for mp in key_cases.values() for m in mp.values()}))
    if not models:
        raise ValueError("blind_key 中未找到模型列表")

    per_case: list[dict[str, Any]] = []
    agg: dict[str, dict[str, Any]] = {
        m: {
            "evaluated_cases": 0,
            "decidable_cases": 0,
            "undecidable_cases": 0,
            "gate_pass": 0,
            "gate_fail": 0,
            "gate_unknown": 0,
            "first_tier_count": 0,
            "sole_winner_count": 0,
            "rank_scores": [],
            "rubric_scores": [],
            "blocking_rubric_scores": [],
        }
        for m in models
    }
    pairwise: dict[str, dict[str, Any]] = {}
    for a, b in combinations(models, 2):
        pairwise[f"{a} vs {b}"] = {
            "model_a": a, "model_b": b,
            "a_wins": 0, "a_hard_wins": 0, "a_soft_wins": 0,
            "b_wins": 0, "b_hard_wins": 0, "b_soft_wins": 0,
            "ties": 0, "undecidable": 0,
        }
    bt_pairs: list[tuple[str, str, float]] = []

    for cid in sorted(ranking_by_case):
        if cid not in key_cases:
            raise KeyError(f"评测结果中的 case_id {cid!r} 不在 blind_key.json 中")
        slot_map = key_cases[cid]
        r_out = ranking_by_case[cid]
        verdict = str(r_out.get("verdict") or "")
        win_basis = str(r_out.get("win_basis") or "")
        tiers_slots = r_out.get("ranking") or []
        tiers_models = [[slot_map[s] for s in t] for t in tiers_slots]
        cand_map = {c["slot"]: c for c in (r_out.get("candidates") or [])}
        score_map = {s["slot"]: s for s in (r_out.get("scores") or [])}

        model_detail: dict[str, Any] = {}
        tier_by_model: dict[str, int] = {}
        gate_by_model: dict[str, str] = {}
        undecidable_case = (verdict == "判不了" or win_basis == "undecidable")
        top_tier_models = tiers_models[0] if tiers_models else []

        for slot, model_name in slot_map.items():
            sc = score_map[slot]
            cd = cand_map[slot]
            gate = str(cd["gate"])
            tier_idx = int(sc["tier"])
            tier_by_model[model_name] = tier_idx
            gate_by_model[model_name] = gate
            model_detail[model_name] = {
                "blind_slot": slot,
                "gate": gate,
                "tier": tier_idx,
                "rank_score": float(sc["rank_score"]),
                "rubric_score": float(sc["rubric_score"]),
                "blocking_rubric_score": float(sc["blocking_rubric_score"]),
                "unmet_expectations": list(cd.get("unmet_expectations") or []),
                "note": str(cd.get("note") or ""),
            }
            st = agg[model_name]
            st["evaluated_cases"] += 1
            if gate == "达标":
                st["gate_pass"] += 1
            elif gate == "未达标":
                st["gate_fail"] += 1
            else:
                st["gate_unknown"] += 1
            st["rubric_scores"].append(float(sc["rubric_score"]))
            st["blocking_rubric_scores"].append(float(sc["blocking_rubric_score"]))
            if undecidable_case:
                st["undecidable_cases"] += 1
            else:
                st["decidable_cases"] += 1
                st["rank_scores"].append(float(sc["rank_score"]))
                if tier_idx == 1:
                    st["first_tier_count"] += 1
                    if len(top_tier_models) == 1:
                        st["sole_winner_count"] += 1

        for a, b in combinations(models, 2):
            if a not in tier_by_model or b not in tier_by_model:
                continue
            pk = pairwise[f"{a} vs {b}"]
            if undecidable_case or "存疑" in (gate_by_model[a], gate_by_model[b]):
                pk["undecidable"] += 1
                continue
            ta, tb = tier_by_model[a], tier_by_model[b]
            hard_diff = gate_by_model[a] != gate_by_model[b]
            if ta < tb:
                pk["a_wins"] += 1
                pk["a_hard_wins" if hard_diff else "a_soft_wins"] += 1
                bt_pairs.append((a, b, 1.0))
            elif tb < ta:
                pk["b_wins"] += 1
                pk["b_hard_wins" if hard_diff else "b_soft_wins"] += 1
                bt_pairs.append((a, b, 0.0))
            else:
                pk["ties"] += 1
                bt_pairs.append((a, b, 0.5))

        case_entry: dict[str, Any] = {
            "case_id": cid,
            "blind_verdict": verdict,
            "win_basis": win_basis,
            "model_ranking": tiers_models,
            "reason": str(r_out.get("reason") or ""),
            "models": model_detail,
        }
        if cases_meta and cid in cases_meta:
            case_entry["meta"] = dict(cases_meta[cid])
        per_case.append(case_entry)

    elo_map = _fit_bradley_terry_elo(models, bt_pairs)
    leaderboard = []
    for m in models:
        st = agg[m]
        ev = st["evaluated_cases"]
        dec = st["decidable_cases"]
        leaderboard.append({
            "model": m,
            "evaluated_cases": ev,
            "decidable_cases": dec,
            "undecidable_cases": st["undecidable_cases"],
            "pass_rate": round(st["gate_pass"] / ev, 4) if ev else 0.0,
            "first_tier_rate": round(st["first_tier_count"] / dec, 4) if dec else 0.0,
            "sole_win_rate": round(st["sole_winner_count"] / dec, 4) if dec else 0.0,
            "mean_rank_score": round(sum(st["rank_scores"]) / dec, 4) if dec else 0.0,
            "mean_rubric_score": round(sum(st["rubric_scores"]) / ev, 4) if ev else 0.0,
            "mean_blocking_rubric_score": round(sum(st["blocking_rubric_scores"]) / ev, 4) if ev else 0.0,
            "elo": elo_map.get(m, 1500.0),
            "gate_counts": {"达标": st["gate_pass"], "未达标": st["gate_fail"], "存疑": st["gate_unknown"]},
        })
    leaderboard.sort(key=lambda r: (r["mean_rank_score"], r["pass_rate"], r["mean_rubric_score"]), reverse=True)

    for pk in pairwise.values():
        decided = pk["a_wins"] + pk["b_wins"] + pk["ties"]
        pk["a_score_rate"] = round((pk["a_wins"] + 0.5 * pk["ties"]) / decided, 4) if decided else 0.0
        pk["b_score_rate"] = round((pk["b_wins"] + 0.5 * pk["ties"]) / decided, 4) if decided else 0.0

    return {
        "models": models,
        "total_cases": len(per_case),
        "leaderboard": leaderboard,
        "pairwise": pairwise,
        "cases": per_case,
    }


def format_markdown_summary(report: Mapping[str, Any]) -> str:
    lines = [
        f"# 盲测对比复原报告（共 {report['total_cases']} 题）",
        "",
        "## 模型综合榜",
        "",
        "| 排名 | 模型 | 评估题数 | 达标率 (gate=达标) | 首档率 (含并列) | 独赢率 | 软排序均分 (rank_score) | 期望达成率 (rubric) | 必达达成率 | Elo |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for idx, row in enumerate(report.get("leaderboard") or [], 1):
        lines.append(
            f"| {idx} | {row['model']} | {row['evaluated_cases']} | "
            f"{row['pass_rate']*100:.1f}% | {row.get('first_tier_rate', 0.0)*100:.1f}% | "
            f"{row.get('sole_win_rate', 0.0)*100:.1f}% | {row['mean_rank_score']:.4f} | "
            f"{row['mean_rubric_score']*100:.1f}% | {row['mean_blocking_rubric_score']*100:.1f}% | {row['elo']:.1f} |"
        )
    lines.extend([
        "",
        "## 两两对决明细（硬底线胜 vs 同水位软排序胜）",
        "",
        "| 对决 | A 总胜 (硬/软) | 平局 | B 总胜 (硬/软) | 存疑不可判 | A 净胜分率 |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for key, pk in (report.get("pairwise") or {}).items():
        lines.append(
            f"| {key} | {pk['a_wins']} ({pk['a_hard_wins']}/{pk['a_soft_wins']}) | "
            f"{pk['ties']} | {pk['b_wins']} ({pk['b_hard_wins']}/{pk['b_soft_wins']}) | "
            f"{pk['undecidable']} | {pk['a_score_rate']*100:.1f}% |"
        )

    cases = report.get("cases") or []
    if cases:
        lines.extend([
            "",
            "## 逐题复原明细",
            "",
            "| 题号 | 胜出区分 (win_basis) | 复原分档排序 (从优到劣) | 各模型水位与得分 | 核心判据摘要 |",
            "|---|---|---|---|---|",
        ])
        for c in cases:
            tiers_str = " > ".join(" = ".join(t) for t in c.get("model_ranking") or [])
            m_parts = []
            for m, d in (c.get("models") or {}).items():
                m_parts.append(f"{m}({d['blind_slot']}:{d['gate']},r={d['rank_score']:.2f},rub={d['rubric_score']:.2f})")
            reason_short = str(c.get("reason") or "").replace("\n", " ").replace("|", "｜")
            if len(reason_short) > 90:
                reason_short = reason_short[:87] + "..."
            lines.append(
                f"| {c['case_id']} | {c['win_basis']} | {tiers_str} | "
                f"{'<br>'.join(m_parts)} | {reason_short} |"
            )
    return "\n".join(lines)


def _parse_kv(items: Sequence[str], flag: str) -> list[tuple[str, str]]:
    out = []
    for raw in items:
        if "=" not in raw:
            raise ValueError(f"{flag} 参数须写成 模型名=路径或URL，实际为 {raw!r}")
        k, v = raw.split("=", 1)
        if not k.strip() or not v.strip():
            raise ValueError(f"{flag} 参数键值均不能为空：{raw!r}")
        out.append((k.strip(), v.strip()))
    return out


def add_pack_subparser(sub: Any) -> Any:
    p_pack = sub.add_parser("pack", help="将多模型输出去身份、逐题乱序打包为 case_outputs 源与密存 blind_key.json")
    p_pack.add_argument("--cases", help="可选 cases.json 路径（校验题目全集，或供 --endpoint 在线请求使用）")
    p_pack.add_argument("--run", action="append", default=[], help="离线结果文件：模型名=路径（可多次指定）")
    p_pack.add_argument("--endpoint", action="append", default=[], help="在线接口：模型名=HTTP_URL（需配合 --cases）")
    p_pack.add_argument("--extract-field", default="", help="可选点路径字段提取（如 data.answer）")
    p_pack.add_argument("--format", choices=["json", "text"], default="json", help="打包格式：json（走0调用快路径）或 text")
    p_pack.add_argument("--description", default="盲测多候选离线交付源", help="信息源说明")
    p_pack.add_argument("--out-source", help="输出 case_outputs JSON 文件路径")
    p_pack.add_argument("--register-source", help="直接注册/更新到当前实例 llm_probe_loop 的信息源名称")
    p_pack.add_argument("--key-out", required=True, help="密存真实模型映射的 blind_key.json 输出路径（切勿放入评测目录）")
    p_pack.add_argument("--seed", type=int, default=None, help="可选固定随机种子（默认使用密码学安全随机源）")
    p_pack.add_argument("--allow-label-in-text", action="store_true", help="允许候选正文中出现模型标识字样")
    return p_pack


def add_unblind_subparser(sub: Any) -> Any:
    p_unblind = sub.add_parser("unblind", help="结合 blind_key.json 复原评测结果并统计胜率与达标率")
    p_unblind.add_argument("--runs", required=True, help="批次 JSON、报告目录或 latest_runs.sqlite3 路径")
    p_unblind.add_argument("--key", required=True, help="pack 阶段生成的 blind_key.json 路径")
    p_unblind.add_argument("--cases-meta", help="可选题目元数据 JSON（仅评后人工对照，不进评测上下文）")
    p_unblind.add_argument("--project", default="llm_probe_loop", help="读取 sqlite 时的项目 ID")
    p_unblind.add_argument("--out", help="可选输出完整复原 JSON 报告路径")
    p_unblind.add_argument("--md-out", help="可选输出 Markdown 报告路径")
    return p_unblind


def run_pack_cli(args: argparse.Namespace) -> int:
    cases_list: Optional[list[dict[str, Any]]] = None
    case_ids: Optional[list[str]] = None
    if args.cases:
        raw_cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
        cases_list = raw_cases["cases"] if isinstance(raw_cases, Mapping) and "cases" in raw_cases else list(raw_cases)
        case_ids = [
            str(c.get("case_id") or c.get("id"))
            for c in cases_list
            if isinstance(c, Mapping) and (c.get("case_id") or c.get("id"))
        ]

    runs_by_model: dict[str, dict[str, str]] = {}
    for label, path_str in _parse_kv(args.run, "--run"):
        runs_by_model[label] = load_model_outputs_file(Path(path_str), extract_field=args.extract_field)
    for label, url in _parse_kv(args.endpoint, "--endpoint"):
        if not cases_list:
            raise ValueError("使用 --endpoint 在线请求时必须提供 --cases")
        runs_by_model[label] = invoke_endpoint_for_cases(cases_list, url, extract_field=args.extract_field)

    if not args.out_source and not args.register_source:
        raise ValueError("pack 需至少指定 --out-source 或 --register-source 之一")

    source_entry, blind_key = pack_blind_outputs(
        runs_by_model,
        case_ids=case_ids,
        fmt=args.format,
        description=args.description,
        seed=args.seed,
        allow_label_in_text=args.allow_label_in_text,
    )
    key_path = Path(args.key_out)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_text(json.dumps(blind_key, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.out_source:
        out_path = Path(args.out_source)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(source_entry, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.register_source:
        from impl.projects.llm_probe_loop.eval_axes.sources import save_source
        save_source(args.register_source, source_entry)

    print(f"已盲化打包 {len(source_entry['cases'])} 题 × {len(blind_key['models'])} 个模型；密钥已写入 {key_path}")
    return 0


def run_unblind_cli(args: argparse.Namespace) -> int:
    blind_key = json.loads(Path(args.key).read_text(encoding="utf-8"))
    ranking_runs = load_ranking_runs(args.runs, project=args.project)
    cases_meta = None
    if getattr(args, "cases_meta", None):
        cases_meta = json.loads(Path(args.cases_meta).read_text(encoding="utf-8"))
    report = unblind_results(ranking_runs, blind_key, cases_meta=cases_meta)
    md_text = format_markdown_summary(report)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if getattr(args, "md_out", None):
        md_path = Path(args.md_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(md_text + "\n", encoding="utf-8")
    print(md_text)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="盲测多候选打包（pack）与复原统计（unblind）工具")
    sub = parser.add_subparsers(dest="cmd", required=True)
    add_pack_subparser(sub)
    add_unblind_subparser(sub)
    args = parser.parse_args(argv)
    if args.cmd == "pack":
        return run_pack_cli(args)
    return run_unblind_cli(args)


if __name__ == "__main__":
    raise SystemExit(main())
