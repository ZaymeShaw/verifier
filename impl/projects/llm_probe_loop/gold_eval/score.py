"""按分数制 gold.json 对评测器运行结果打分与 A/B 对比。

支持三种评测结果来源：
1. 在线/本地实例库：``port:8043``、实例目录 ``.runtime/instances/<id>`` 或 ``latest_runs.sqlite3``（只读打开 ``current_cases``）；
2. 页面/pipeline 批量运行导出的 JSON（含顶层 ``runs`` 列表，从 ``eval_axes.results[fulfillment]`` 取结果）；
3. ``run_eval.py`` 产出的 ``results.jsonl``（或直接传其所在运行目录）。

打分纪律：
- 逐题校验逐轮 ``trace_ids`` 与 ``gold.json`` 完全一致，不符直接报错拒评；
- 只认 ``fulfillment`` 轴 ``status == "succeeded"`` 时的三态 ``verdict``；执行失败记 ``status="failed"``、得 ``0.0`` 分（绝不把运行失败当成 ``not_evaluable`` 给分）；
- ``label_scored=false`` 的题（三态全接受）不计入标签总分，单独输出理由核对块。

用法：
  python -m impl.projects.llm_probe_loop.gold_eval.score [标签=]来源 ... [--dataset dataset-a-120] [--allow-partial] [--output summary.json]
"""
from __future__ import annotations

import argparse
import collections
import json
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import DEFAULT_DATASET, LABELS, PROJECT_ID, REPO_ROOT, dataset_dir


def _extract_trace_ids_from_pipeline_run(run: Mapping[str, Any]) -> list[str]:
    if isinstance(run.get("trace_ids"), list) and run["trace_ids"]:
        return [str(x) for x in run["trace_ids"]]
    trace = run.get("trace") if isinstance(run.get("trace"), Mapping) else {}
    turns = trace.get("turn_records")
    if isinstance(turns, list) and turns:
        tids: list[str] = []
        for turn in turns:
            req = turn.get("request") if isinstance(turn, Mapping) else None
            ft = req.get("from_trace") if isinstance(req, Mapping) else None
            tid = str(ft.get("trace_id") or "").strip() if isinstance(ft, Mapping) else ""
            if tid:
                tids.append(tid)
        if tids:
            return tids
    inp = trace.get("input") if isinstance(trace.get("input"), Mapping) else {}
    ft = inp.get("from_trace") if isinstance(inp.get("from_trace"), Mapping) else {}
    tid = str(ft.get("trace_id") or "").strip()
    return [tid] if tid else []


def _resolve_case_key(
    raw_id: str,
    trace_ids: Sequence[str],
    gold: Mapping[str, Mapping[str, Any]],
    by_trace: Mapping[tuple[str, ...], str],
) -> str:
    if raw_id in gold:
        return raw_id
    # 兼容 dataset-a-120-A01 等带前缀的 case_id
    suffix = raw_id.rsplit("-", 1)[-1] if "-" in raw_id else ""
    if suffix in gold:
        return suffix
    if trace_ids and tuple(trace_ids) in by_trace:
        return by_trace[tuple(trace_ids)]
    raise KeyError(f"无法将运行记录 case_id={raw_id!r} (trace_ids={list(trace_ids)}) 对应到 gold.json")


def combine_criteria_pred(
    pred: str | None,
    reason: str,
    crit: Mapping[str, Any] | None,
) -> tuple[str | None, str, str]:
    """将 fulfillment 三态 pred 与已启用的 criteria 轴结果合成最终 pred。返回 (pred, reason, error)。"""
    if not crit:
        return pred, reason, ""
    if crit.get("status") in ("failed", "blocked"):
        err = str(crit.get("error") or f"criteria status={crit.get('status')!r}")
        return None, "", err
    if crit.get("status") != "succeeded":
        return pred, reason, ""
    crit_out = crit.get("output") if isinstance(crit.get("output"), Mapping) else {}
    crit_v = crit_out.get("verdict")
    crit_r = str(crit_out.get("reason") or "").strip()
    if crit_v == "没达标":
        pred = "not_fulfilled"
    elif crit_v == "判不了" and pred == "fulfilled":
        pred = "not_evaluable"
    if crit_v in ("达标", "没达标", "判不了") and crit_r:
        reason = f"{reason}；[单题标准] {crit_r}".strip("；")
    return pred, reason, ""


def _parse_pipeline_run(run: Mapping[str, Any]) -> dict[str, Any]:
    raw_id = str(run.get("case_id") or (run.get("trace") or {}).get("case_id") or run.get("id") or "")
    trace_ids = _extract_trace_ids_from_pipeline_run(run)
    eval_axes = run.get("eval_axes") if isinstance(run.get("eval_axes"), Mapping) else {}
    results = {
        r.get("type_id"): r
        for r in (eval_axes.get("results") or [])
        if isinstance(r, Mapping) and r.get("type_id")
    }
    ff = results.get("fulfillment") or {}
    crit = results.get("criteria")
    mv = eval_axes.get("main_verdict") if isinstance(eval_axes.get("main_verdict"), Mapping) else {}
    main_verdict = mv.get("verdict")

    if run.get("error") or eval_axes.get("business_failure"):
        err = str(run.get("error") or eval_axes.get("business_failure") or "run error")
        return {
            "raw_id": raw_id,
            "trace_ids": trace_ids,
            "status": "failed",
            "pred": None,
            "main_verdict": main_verdict,
            "reason": "",
            "error": err,
        }

    if ff.get("status") != "succeeded":
        err = str(ff.get("error") or f"fulfillment status={ff.get('status')!r}")
        return {
            "raw_id": raw_id,
            "trace_ids": trace_ids,
            "status": "failed",
            "pred": None,
            "main_verdict": main_verdict,
            "reason": "",
            "error": err,
        }

    out = ff.get("output") if isinstance(ff.get("output"), Mapping) else {}
    pred = ff.get("verdict") or out.get("verdict") or (out.get("overall_fulfillment") or {}).get("status")
    reason = str(out.get("reasoning_summary") or "")
    pred, reason, crit_err = combine_criteria_pred(pred, reason, crit)
    if crit_err:
        return {
            "raw_id": raw_id,
            "trace_ids": trace_ids,
            "status": "failed",
            "pred": None,
            "main_verdict": main_verdict,
            "reason": "",
            "error": crit_err,
        }
    if pred not in LABELS:
        return {
            "raw_id": raw_id,
            "trace_ids": trace_ids,
            "status": "failed",
            "pred": None,
            "main_verdict": main_verdict,
            "reason": "",
            "error": f"非法 fulfillment verdict: {pred!r}",
        }
    return {
        "raw_id": raw_id,
        "trace_ids": trace_ids,
        "status": "ok",
        "pred": pred,
        "main_verdict": main_verdict,
        "reason": reason,
        "error": "",
    }


def _parse_jsonl_row(row: Mapping[str, Any]) -> dict[str, Any]:
    raw_id = str(row.get("case_key") or row.get("case_id") or row.get("id") or "")
    trace_ids = [str(x) for x in (row.get("trace_ids") or [])]
    status = str(row.get("status") or "")
    pred = row.get("pred")
    mv = row.get("main_verdict")
    main_verdict = mv.get("verdict") if isinstance(mv, Mapping) else mv
    if status != "ok" or pred not in LABELS:
        return {
            "raw_id": raw_id,
            "trace_ids": trace_ids,
            "status": "failed",
            "pred": None,
            "main_verdict": main_verdict,
            "reason": "",
            "error": str(row.get("error") or f"status={status!r}, pred={pred!r}"),
        }
    return {
        "raw_id": raw_id,
        "trace_ids": trace_ids,
        "status": "ok",
        "pred": pred,
        "main_verdict": main_verdict,
        "reason": str(row.get("reasoning") or row.get("reason") or ""),
        "error": "",
    }


def _extract_trace_ids_from_mock_case(case_obj: Mapping[str, Any]) -> list[str]:
    seed = case_obj.get("seed") if isinstance(case_obj.get("seed"), Mapping) else {}
    turns = seed.get("turns")
    if isinstance(turns, list) and turns:
        tids: list[str] = []
        for turn in turns:
            req = turn.get("request") if isinstance(turn, Mapping) else None
            ft = req.get("from_trace") if isinstance(req, Mapping) else None
            tid = str(ft.get("trace_id") or "").strip() if isinstance(ft, Mapping) else ""
            if tid:
                tids.append(tid)
        if tids:
            return tids
    lr = case_obj.get("live_request") if isinstance(case_obj.get("live_request"), Mapping) else {}
    ft = lr.get("from_trace") if isinstance(lr.get("from_trace"), Mapping) else {}
    tid = str(ft.get("trace_id") or "").strip()
    return [tid] if tid else []


def _resolve_sqlite_from_port(port_spec: str, *, repo_root: Path) -> Path:
    port = port_spec.split(":", 1)[1].strip()
    reg_file = repo_root / ".runtime" / "instances.json"
    if not reg_file.is_file():
        raise FileNotFoundError(f"找不到实例注册表: {reg_file}")
    reg = json.loads(reg_file.read_text(encoding="utf-8"))
    inst_id = (reg.get("ports") or {}).get(port)
    if not inst_id:
        raise KeyError(f"端口 {port} 未在 {reg_file} 中绑定实例")
    db_path = repo_root / ".runtime" / "instances" / str(inst_id) / "data" / "latest_runs.sqlite3"
    if not db_path.is_file():
        raise FileNotFoundError(f"实例 {inst_id} (端口 {port}) 尚无批量运行库: {db_path}")
    return db_path


def _load_from_sqlite(db_path: Path) -> list[dict[str, Any]]:
    uri = f"file:{db_path.resolve()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        rows = conn.execute(
            "SELECT case_json, status, error, run_json FROM current_cases WHERE project = ? ORDER BY position",
            (PROJECT_ID,),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for case_json, status, error, run_json in rows:
        if run_json:
            out.append(_parse_pipeline_run(json.loads(run_json)))
            continue
        case_obj = json.loads(case_json) if case_json else {}
        out.append({
            "raw_id": str(case_obj.get("id") or ""),
            "trace_ids": _extract_trace_ids_from_mock_case(case_obj),
            "status": "failed",
            "pred": None,
            "main_verdict": None,
            "reason": "",
            "error": str(error or f"batch status={status!r}, run_json missing"),
        })
    return out


def load_predictions(source: str | Path, *, repo_root: Path | None = None) -> list[dict[str, Any]]:
    root = Path(repo_root or REPO_ROOT).resolve()
    raw_spec = str(source).strip()
    if raw_spec.startswith("port:"):
        return _load_from_sqlite(_resolve_sqlite_from_port(raw_spec, repo_root=root))

    target = Path(raw_spec)
    if target.is_dir():
        inst_db = target / "data" / "latest_runs.sqlite3"
        target = inst_db if inst_db.is_file() else target / "results.jsonl"
    if not target.is_file():
        raise FileNotFoundError(f"找不到评测结果文件: {target}")
    if target.suffix in {".sqlite3", ".sqlite", ".db"}:
        return _load_from_sqlite(target)

    text = target.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if target.suffix == ".jsonl":
        return [_parse_jsonl_row(json.loads(line)) for line in text.splitlines() if line.strip()]
    payload = json.loads(text)
    if isinstance(payload, Mapping) and isinstance(payload.get("runs"), list):
        return [_parse_pipeline_run(r) for r in payload["runs"]]
    if isinstance(payload, list):
        return [_parse_pipeline_run(r) for r in payload]
    raise ValueError(f"不支持的结果文件格式: {target}")


def _classify_miss(pred: str | None, status: str, scores: Mapping[str, float]) -> str:
    if status != "ok" or pred is None:
        return "exec_failed"
    pts = float(scores.get(pred, 0.0))
    if pts == 1.0:
        return "primary_hit"
    if pts > 0.0:
        return "accept_hit"
    if pred == "fulfilled" and "fulfilled" not in scores:
        return "false_pass"
    if pred == "not_fulfilled" and scores.get("fulfilled") == 1.0 and "not_fulfilled" not in scores:
        return "false_kill"
    return "other_mismatch"


def score_run(
    source: str | Path,
    *,
    dataset: str = DEFAULT_DATASET,
    allow_partial: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    here = dataset_dir(dataset, repo_root=repo_root)
    gold: dict[str, dict[str, Any]] = json.loads((here / "gold.json").read_text(encoding="utf-8"))
    by_trace = {tuple(v["trace_ids"]): k for k, v in gold.items()}

    parsed_rows = load_predictions(source, repo_root=repo_root)
    seen: dict[str, dict[str, Any]] = {}
    for item in parsed_rows:
        cid = _resolve_case_key(item["raw_id"], item["trace_ids"], gold, by_trace)
        if cid in seen:
            raise ValueError(f"结果文件里重复出现题号 {cid}")
        expected_tids = gold[cid]["trace_ids"]
        if item["trace_ids"] and list(item["trace_ids"]) != expected_tids:
            raise ValueError(
                f"{cid} 的 trace_ids 与 gold.json 不一致: 实测={item['trace_ids']} vs gold={expected_tids}"
            )
        seen[cid] = item

    missing = [cid for cid in gold if cid not in seen]
    if missing and not allow_partial:
        raise ValueError(
            f"结果文件缺少 {len(missing)} 道题（如只跑子集请加 --allow-partial）: {missing[:10]}"
        )

    evaluated_ids = [cid for cid in gold if cid in seen]
    per_case: dict[str, dict[str, Any]] = {}
    scored_total = 0.0
    scored_max = 0.0
    outcome_counts: collections.Counter[str] = collections.Counter()
    main_verdict_counts: collections.Counter[str] = collections.Counter()
    by_category: dict[str, list[float]] = collections.defaultdict(list)
    by_source_group: dict[str, list[float]] = collections.defaultdict(list)
    reason_only: list[dict[str, Any]] = []

    for cid in evaluated_ids:
        g = gold[cid]
        item = seen[cid]
        pred = item["pred"]
        status = item["status"]
        if item.get("main_verdict"):
            main_verdict_counts[str(item["main_verdict"])] += 1

        if g["label_scored"]:
            pts = float(g["scores"].get(pred, 0.0)) if (status == "ok" and pred is not None) else 0.0
            bucket = _classify_miss(pred, status, g["scores"])
            scored_total += pts
            scored_max += 1.0
            outcome_counts[bucket] += 1
            by_category[cid[0]].append(pts)
            src_group = "human" if str(g["source"]).startswith("human") else "draft"
            by_source_group[src_group].append(pts)
            per_case[cid] = {
                "label_scored": True,
                "status": status,
                "pred": pred,
                "main_verdict": item.get("main_verdict"),
                "score": pts,
                "gold_scores": g["scores"],
                "bucket": bucket,
                "reason": item["reason"],
                "error": item["error"],
            }
        else:
            per_case[cid] = {
                "label_scored": False,
                "status": status,
                "pred": pred,
                "main_verdict": item.get("main_verdict"),
                "score": None,
                "gold_scores": g["scores"],
                "bucket": "reason_only" if status == "ok" else "exec_failed",
                "reason": item["reason"],
                "error": item["error"],
            }
            reason_only.append({
                "id": cid,
                "status": status,
                "pred": pred,
                "evaluator_reason": item["reason"] or item["error"],
                "matched_gold_reason": g["reasons"].get(pred or "", ""),
                "all_gold_reasons": g["reasons"],
            })

    return {
        "dataset": dataset,
        "evaluated_cases": len(evaluated_ids),
        "missing_cases": missing,
        "scored_cases": int(scored_max),
        "total_score": round(scored_total, 4),
        "max_score": scored_max,
        "score_rate": round(scored_total / scored_max, 4) if scored_max else 0.0,
        "outcomes": dict(outcome_counts),
        "by_category": {
            cat: {
                "score": round(sum(vals), 2),
                "max": len(vals),
                "rate": round(sum(vals) / len(vals), 4),
            }
            for cat, vals in sorted(by_category.items())
        },
        "by_source": {
             grp: {
                "score": round(sum(vals), 2),
                "max": len(vals),
                "rate": round(sum(vals) / len(vals), 4),
            }
            for grp, vals in sorted(by_source_group.items())
        },
        "main_verdict_distribution": dict(main_verdict_counts),
        "reason_only_cases": reason_only,
        "cases": per_case,
    }


def format_report(tag: str, report: Mapping[str, Any]) -> str:
    lines = []
    rate_pct = report["score_rate"] * 100
    lines.append(
        f"=== [{tag}] {report['dataset']} | 得分: {report['total_score']} / {report['max_score']:.0f} ({rate_pct:.1f}%) ==="
    )
    if report["missing_cases"]:
        lines.append(f"  未覆盖题数: {len(report['missing_cases'])} ({', '.join(report['missing_cases'][:12])})")
    oc = report["outcomes"]
    lines.append(
        f"  分布（计标签分 {report['scored_cases']} 题）: "
        f"主标命中(1.0)={oc.get('primary_hit', 0)} · "
        f"备选命中(0.5)={oc.get('accept_hit', 0)} · "
        f"假阳(false_pass)={oc.get('false_pass', 0)} · "
        f"误杀(false_kill)={oc.get('false_kill', 0)} · "
        f"其他0分={oc.get('other_mismatch', 0)} · "
        f"执行失败={oc.get('exec_failed', 0)}"
    )
    cat_parts = [
        f"{c}: {v['score']}/{v['max']} ({v['rate']*100:.0f}%)"
        for c, v in report["by_category"].items()
    ]
    if cat_parts:
        lines.append("  按类: " + " | ".join(cat_parts))
    src_parts = [
        f"{s}: {v['score']}/{v['max']} ({v['rate']*100:.1f}%)"
        for s, v in report["by_source"].items()
    ]
    if src_parts:
        lines.append("  来源: " + " | ".join(src_parts))
    if report["main_verdict_distribution"]:
        lines.append(f"  主轴合成四值分布 (参考): {report['main_verdict_distribution']}")

    zero_cases = [
        f"{cid}(pred={c['pred'] or 'FAILED'}, gold={list(c['gold_scores'].keys())})"
        for cid, c in report["cases"].items()
        if c["label_scored"] and (c["score"] or 0.0) == 0.0
    ]
    if zero_cases:
        lines.append(f"  0分题明细 ({len(zero_cases)}): {', '.join(zero_cases)}")

    if report["reason_only_cases"]:
        lines.append("  只看理由题核对 (label_scored=false):")
        for item in report["reason_only_cases"]:
            lines.append(f"    - {item['id']}: 评测器判={item['pred'] or 'FAILED'}")
            lines.append(f"      评测器理由: {item['evaluator_reason'][:240]}")
            lines.append(f"      对应 Gold 理由: {item['matched_gold_reason'] or item['all_gold_reasons']}")
    return "\n".join(lines)


def format_comparison(reports: Sequence[tuple[str, Mapping[str, Any]]]) -> str:
    if len(reports) < 2:
        return ""
    base_tag, base = reports[0]
    lines = ["\n=== 多版本分数对比（以首项为基线） ==="]
    for cand_tag, cand in reports[1:]:
        gained, regressed = [], []
        shared = [
            cid
            for cid in base["cases"]
            if cid in cand["cases"] and base["cases"][cid]["label_scored"]
        ]
        for cid in shared:
            b_sc = float(base["cases"][cid]["score"] or 0.0)
            c_sc = float(cand["cases"][cid]["score"] or 0.0)
            b_p = base["cases"][cid]["pred"] or "FAILED"
            c_p = cand["cases"][cid]["pred"] or "FAILED"
            if c_sc > b_sc:
                gained.append(f"{cid} ({b_p}:{b_sc} -> {c_p}:{c_sc})")
            elif c_sc < b_sc:
                regressed.append(f"{cid} ({b_p}:{b_sc} -> {c_p}:{c_sc})")
        delta = round(cand["total_score"] - base["total_score"], 2)
        sign = "+" if delta >= 0 else ""
        lines.append(f"  {base_tag} -> {cand_tag}: 净变化 {sign}{delta} 分（涨分 {len(gained)} 题，掉分 {len(regressed)} 题）")
        if gained:
            lines.append("    ↑ 涨分: " + ", ".join(gained))
        if regressed:
            lines.append("    ↓ 掉分: " + ", ".join(regressed))
    return "\n".join(lines)


def _parse_tag_path(arg: str) -> tuple[str, str]:
    if "=" in arg:
        tag, spec = arg.split("=", 1)
        return tag.strip(), spec.strip()
    spec = arg.strip()
    if spec.startswith("port:"):
        return spec, spec
    path = Path(spec)
    return path.stem if path.is_file() else path.name, spec


def main() -> None:
    ap = argparse.ArgumentParser(description="按分数制 gold.json 给评测器输出打分与对比")
    ap.add_argument("inputs", nargs="+", help="一个或多个结果来源（支持 port:8043、实例目录、.sqlite3、.json、.jsonl，可用 tag=source 命名）")
    ap.add_argument("--dataset", default=DEFAULT_DATASET, help="数据集目录名（默认 dataset-a-120）")
    ap.add_argument("--allow-partial", action="store_true", help="允许对子集试跑结果打分")
    ap.add_argument("--output", help="将结构化评分报告写入指定 JSON 文件")
    args = ap.parse_args()

    reports: list[tuple[str, dict[str, Any]]] = []
    for raw in args.inputs:
        tag, spec = _parse_tag_path(raw)
        rep = score_run(spec, dataset=args.dataset, allow_partial=args.allow_partial)
        reports.append((tag, rep))
        print(format_report(tag, rep))

    if len(reports) >= 2:
        print(format_comparison(reports))

    if args.output:
        payload = {tag: rep for tag, rep in reports}
        Path(args.output).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
