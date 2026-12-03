"""按固化 Gold 数据集的 cases.json 批量运行 llm_probe_loop 评测轴并自动对分。

复用工程标准链路：
- ``parse_mock_case`` + ``mock_case_to_single_turn`` + ``pipeline.live_run`` 取回单轮/多轮 ``from_trace`` 运行记录；
- ``llm_probe_loop.eval_axes.build_report`` 执行场景启用的全部评测轴；
- 断点续跑落盘 ``results.jsonl`` 与逐题完整报告 ``reports/<cid>.json``，跑完直接调 ``score.py`` 出成绩单。

用法：
  VERIFIER_INSTANCE_ID=inst-xxx python -m impl.projects.llm_probe_loop.gold_eval.run_eval <run_name> [--ids A01 B10] [--workers 4]
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from impl.core.instances import INSTANCE_ENV, activate, resolve_instance
from impl.core.mock import mock_case_to_single_turn, parse_mock_case
from impl.core.pipeline import live_run
from impl.core.project_loader import load_project
from impl.projects.llm_probe_loop.eval_axes import build_report

from . import DEFAULT_DATASET, PROJECT_ID, REPO_ROOT, dataset_dir
from .score import combine_criteria_pred, format_report, score_run

_LOCK = threading.Lock()


def _short_id(case_id: str) -> str:
    return case_id.rsplit("-", 1)[-1] if "-" in case_id else case_id


def _case_trace_ids(raw_case: dict[str, Any]) -> list[str]:
    seed = raw_case.get("seed")
    if isinstance(seed, dict) and isinstance(seed.get("turns"), list) and seed["turns"]:
        return [str(t["request"]["from_trace"]["trace_id"]) for t in seed["turns"]]
    return [str(raw_case["live_request"]["from_trace"]["trace_id"])]


def _run_one(spec: Any, raw_case: dict[str, Any], variant: str, reports_dir: Path) -> dict[str, Any]:
    cid = _short_id(str(raw_case["id"]))
    tids = _case_trace_ids(raw_case)
    started = time.monotonic()

    stored_case = parse_mock_case(raw_case, project_id=PROJECT_ID)
    runtime_case = mock_case_to_single_turn(stored_case)
    trace = live_run(PROJECT_ID, runtime_case)
    if trace.error:
        return {
            "case_key": cid,
            "case_id": stored_case.id,
            "trace_ids": tids,
            "status": "failed",
            "pred": None,
            "main_verdict": None,
            "reasoning": "",
            "error": f"from_trace 采集失败: {trace.error}",
            "seconds": round(time.monotonic() - started, 1),
        }

    report = build_report(spec, trace, run_id=f"gold-{variant}-{cid}", scenario_id=stored_case.scenario)
    (reports_dir / f"{cid}.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1, default=str) + "\n",
        encoding="utf-8",
    )

    results = {r["type_id"]: r for r in report.get("results") or []}
    ff = results.get("fulfillment") or {}
    crit = results.get("criteria")
    loop = report.get("loop") or {}
    mv = report.get("main_verdict")

    if report.get("business_failure") or ff.get("status") != "succeeded":
        err = str(report.get("business_failure") or ff.get("error") or f"fulfillment status={ff.get('status')}")
        return {
            "case_key": cid,
            "case_id": stored_case.id,
            "trace_ids": tids,
            "status": "failed",
            "pred": None,
            "main_verdict": mv,
            "reasoning": "",
            "error": err[:500],
            "llm_calls": loop.get("llm_calls", 0),
            "tool_calls": loop.get("tool_calls", 0),
            "seconds": round(time.monotonic() - started, 1),
        }

    out = ff.get("output") or {}
    pred = ff.get("verdict") or out.get("verdict") or (out.get("overall_fulfillment") or {}).get("status")
    reasoning = str(out.get("reasoning_summary") or "")
    pred, reasoning, crit_err = combine_criteria_pred(pred, reasoning, crit)
    if crit_err:
        return {
            "case_key": cid,
            "case_id": stored_case.id,
            "trace_ids": tids,
            "status": "failed",
            "pred": None,
            "main_verdict": mv,
            "reasoning": "",
            "error": crit_err[:500],
            "llm_calls": loop.get("llm_calls", 0),
            "tool_calls": loop.get("tool_calls", 0),
            "seconds": round(time.monotonic() - started, 1),
        }
    return {
        "case_key": cid,
        "case_id": stored_case.id,
        "trace_ids": tids,
        "status": "ok",
        "pred": pred,
        "main_verdict": mv,
        "reasoning": reasoning,
        "error": "",
        "llm_calls": loop.get("llm_calls", 0),
        "tool_calls": loop.get("tool_calls", 0),
        "seconds": round(time.monotonic() - started, 1),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="批量运行 llm_probe_loop Gold 数据集复评并对分")
    ap.add_argument("run_name", help="本次运行标签（结果存于输出目录 <out-root>/<run_name>/）")
    ap.add_argument("--dataset", default=DEFAULT_DATASET, help="数据集目录名（默认 dataset-a-120）")
    ap.add_argument("--ids", nargs="*", help="仅跑指定题号（如 A01 B10，支持短题号或完整 case_id）")
    ap.add_argument("--workers", type=int, default=4, help="并发数（默认 4）")
    ap.add_argument("--port", type=int, help="若未设 VERIFIER_INSTANCE_ID，按端口解析并激活对应实例")
    ap.add_argument("--out-root", help="运行产物根目录（默认 .runtime/gold_eval/<dataset>）")
    ap.add_argument("--rerun-failed", action="store_true", help="重跑已有记录中 status != ok 的案例")
    args = ap.parse_args()

    if args.port is not None:
        activate(resolve_instance(args.port, repository_root=REPO_ROOT))
    elif not os.environ.get(INSTANCE_ENV):
        raise RuntimeError("请设置环境变量 VERIFIER_INSTANCE_ID 或传入 --port <端口> 以绑定实例配置与资料")

    here = dataset_dir(args.dataset)
    raw_cases: list[dict[str, Any]] = json.loads((here / "cases.json").read_text(encoding="utf-8"))
    if args.ids:
        wanted = set(args.ids)
        raw_cases = [c for c in raw_cases if c["id"] in wanted or _short_id(c["id"]) in wanted]
        if not raw_cases:
            raise ValueError(f"--ids 未匹配到任何题目: {args.ids}")

    out_root = Path(args.out_root) if args.out_root else (REPO_ROOT / ".runtime" / "gold_eval" / args.dataset)
    out_dir = out_root / args.run_name
    reports_dir = out_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / "results.jsonl"

    existing: dict[str, dict[str, Any]] = {}
    if results_path.is_file():
        for line in results_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            existing[row["case_key"]] = row
        if args.rerun_failed:
            existing = {k: v for k, v in existing.items() if v.get("status") == "ok"}
            results_path.write_text(
                "".join(json.dumps(v, ensure_ascii=False) + "\n" for v in existing.values()),
                encoding="utf-8",
            )

    todo = [c for c in raw_cases if _short_id(c["id"]) not in existing]
    print(f"[{args.run_name}] 待运行 {len(todo)} 题（已完成 {len(existing)} 题）-> {out_dir}", flush=True)

    if todo:
        spec = load_project(PROJECT_ID)

        def worker(case: dict[str, Any]) -> None:
            cid = _short_id(case["id"])
            try:
                rec = _run_one(spec, case, args.run_name, reports_dir)
            except Exception as exc:
                rec = {
                    "case_key": cid,
                    "case_id": case["id"],
                    "trace_ids": _case_trace_ids(case),
                    "status": "failed",
                    "pred": None,
                    "main_verdict": None,
                    "reasoning": "",
                    "error": repr(exc)[:500],
                    "seconds": 0.0,
                }
            with _LOCK, results_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            tag = rec["pred"] if rec["status"] == "ok" else f"FAILED({rec['error'][:80]})"
            print(f"  {cid}: {tag} ({rec.get('seconds', 0)}s)", flush=True)

        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=max(1, min(args.workers, len(todo)))) as pool:
            for fut in [pool.submit(worker, c) for c in todo]:
                fut.result()
        print(f"运行完成，耗时 {round(time.monotonic() - started, 1)}s", flush=True)

    summary = score_run(results_path, dataset=args.dataset, allow_partial=bool(args.ids))
    (out_dir / "score_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(format_report(args.run_name, summary))


if __name__ == "__main__":
    main()
