"""隔离实例盲测评测执行器（pack -> 注册信息源与路线A对比场景 -> 并发盲评 -> 零泄漏审计 -> unblind 复原）。"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import shutil
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

from .pack_unblind import (
    _parse_kv,
    format_markdown_summary,
    load_model_outputs_file,
    pack_blind_outputs,
    unblind_results,
)

DEFAULT_INSURANCE_CAPABILITY = (
    "用户希望通过保险问答查询本人或授权范围内的保单数据、了解产品条款及业务办理方式。"
    "交付物为 /v1/chat JSON 中的 answer，以及与回答相关的 gaps、fact_refs、sources、followup_actions。"
    "支持保单信息查询、客户信息查询、产品条款查询、一般保险规则与办理流程咨询，以及这些查询的复合问题；"
    "信息缺失、真实下游不可用或对象不唯一时应如实说明缺口或澄清，不得猜保单或编造数值。"
)

DEFAULT_EXPECTATIONS_DESC = (
    "交付物为 /v1/chat JSON 中的 answer，以及与回答相关的 gaps、fact_refs、sources、followup_actions。"
)

DEFAULT_RANKING_DESC_ROUTE_A = (
    "业务事实以业务系统查询为准：{mcp://insurance-tools} 保险业务查询工具（保单、客户资料按当前坐席工号的授权范围查询；"
    "产品条款用 product_knowledge，权益或办理流程等通用问答用 benefit_info / general_qa）。"
    "业务说明见 {material://llm_probe_loop/insurance-business}。\n"
    "评判准则：\n"
    "1. 逐项核查每份候选回答中的保单号、客户、金额与单位、缴费方式、日期、状态、产品条款及显式输出要求（如『别给合计数』『按升序列出待选后再查详情』『只讲客观差异』）；\n"
    "2. 涉及保单/客户/条款具体事实时，必须先通过 search_knowledge 调用 {mcp://insurance-tools} 查实真值，严禁凭空猜测哪份候选的数字正确；\n"
    "3. 漏答复合子问题、违背显式约束、猜客户/越步查详情、编造事实或服务失败提示均判必达未满足（gate=未达标）；\n"
    "4. 多份候选同属达标（或同属未达标）时，按信息准确完整度、条理性、无冗余幻觉风险与对业务办理的实用度排定软先后，质量确无实质差异则同档并列。"
)


def build_route_a_scenario(source_name: str) -> dict[str, Any]:
    return {
        "capability": DEFAULT_INSURANCE_CAPABILITY,
        "case_outputs": {"source": source_name},
        "axes": [
            {"type": "expectations", "enabled": True, "description": DEFAULT_EXPECTATIONS_DESC},
            {"type": "blocking", "enabled": True, "description": ""},
            {"type": "split_candidates", "enabled": True, "description": ""},
            {"type": "ranking", "enabled": True, "description": DEFAULT_RANKING_DESC_ROUTE_A},
        ],
    }


def _prepare_isolated_instance(template_instance: Optional[Path], target_instance: Path) -> None:
    inst_id = target_instance.name
    if not inst_id.startswith("inst-") or len(inst_id) != 21:
        raise ValueError(f"instance_dir 目录名须满足 inst-<16位十六进制> 格式（如 inst-bc00000000000001），收到：{inst_id!r}")
    if template_instance and template_instance.resolve() != target_instance.resolve():
        if target_instance.exists():
            shutil.rmtree(target_instance)
        target_instance.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(template_instance, target_instance)
        lock_file = target_instance / "server.lock"
        if lock_file.exists():
            lock_file.unlink()
    os.environ["VERIFIER_INSTANCE_ID"] = inst_id


def run_blind_evaluation(
    *,
    cases_path: Path,
    runs_by_model: Mapping[str, Mapping[str, str]],
    exp_dir: Path,
    instance_dir: Path,
    template_instance_dir: Optional[Path] = None,
    scenario_id: str = "blind-insurance-route-a",
    source_name: str = "blind-compare-outputs",
    workers: int = 3,
    seed: Optional[int] = None,
    cases_meta_path: Optional[Path] = None,
) -> dict[str, Any]:
    _prepare_isolated_instance(template_instance_dir, instance_dir)

    raw_cases = json.loads(cases_path.read_text(encoding="utf-8"))
    cases_list = raw_cases["cases"] if isinstance(raw_cases, Mapping) and "cases" in raw_cases else list(raw_cases)
    case_ids = [str(c.get("case_id") or c.get("id")) for c in cases_list]

    source_entry, blind_key = pack_blind_outputs(
        runs_by_model,
        case_ids=case_ids,
        fmt="json",
        description=f"盲测对比离线交付源 ({len(case_ids)} 题 × {len(runs_by_model)} 模型)",
        seed=seed,
    )

    secret_dir = exp_dir / "secret"
    secret_dir.mkdir(parents=True, exist_ok=True)
    key_path = secret_dir / "blind_key.json"
    key_path.write_text(json.dumps(blind_key, ensure_ascii=False, indent=2), encoding="utf-8")

    packed_path = exp_dir / "blind_case_outputs.json"
    packed_path.write_text(json.dumps(source_entry, ensure_ascii=False, indent=2), encoding="utf-8")

    # 注册信息源与对比场景到隔离实例
    from impl.core.capability_store import save_capability, validate_entry
    from impl.core.project_loader import load_adapter, load_project
    from impl.core.table_view import eval_axes_summary
    from impl.core.trace import trace_from_live
    from impl.projects.llm_probe_loop.eval_axes import run_for_trace
    from impl.projects.llm_probe_loop.eval_axes.sources import save_source
    from impl.projects.llm_probe_loop.eval_axes.validate import validate_scenario_entry
    from impl.projects.llm_probe_loop.judge import LlmProbeJudge

    save_source(source_name, source_entry)
    scenario_entry = validate_entry(scenario_id, build_route_a_scenario(source_name))
    validate_scenario_entry(scenario_entry, owner=scenario_id)
    save_capability("llm_probe_loop", scenario_id, scenario_entry)

    spec = load_project("llm_probe_loop")
    adapter = load_adapter(spec)
    reports_dir = exp_dir / "case_reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    def _eval_one(case_obj: Mapping[str, Any]) -> dict[str, Any]:
        cid = str(case_obj.get("case_id") or case_obj.get("id"))
        t0 = time.monotonic()
        live = adapter.live()
        judge = LlmProbeJudge(spec)
        live_case = {
            "id": cid,
            "input": dict(case_obj.get("live_request") or {}),
        }
        trace = trace_from_live(live, live_case)
        if trace.status != "ok":
            raise RuntimeError(f"{cid} trace_from_live 失败：{trace.error}")
        jr = judge.judge_trace(trace)
        report = run_for_trace(spec, trace)
        if report is None:
            raise RuntimeError(f"{cid} 未生成 eval_axes 报告")
        elapsed_s = round(time.monotonic() - t0, 2)
        summary_rows = eval_axes_summary(report, "llm_probe_loop")
        record = {
            "case_id": cid,
            "elapsed_s": elapsed_s,
            "overall_status": jr.overall_fulfillment.get("status"),
            "eval_axes_summary": summary_rows,
            "eval_axes": report,
        }
        (reports_dir / f"{cid}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return record

    print(f"[evaluate] 已完成盲化打包（密钥存于 {key_path}）；启动 {workers} 并发跑路线 A 盲评（共 {len(cases_list)} 题）...", flush=True)
    batch_records: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        fut_map = {pool.submit(_eval_one, c): str(c.get("case_id") or c.get("id")) for c in cases_list}
        for done_idx, fut in enumerate(as_completed(fut_map), 1):
            cid = fut_map[fut]
            rec = fut.result()
            rk_row = next((r for r in rec["eval_axes_summary"] if r["type_id"] == "ranking"), {})
            print(
                f"  [{done_idx:02d}/{len(cases_list):02d}] {cid} | {rec['elapsed_s']:.1f}s | "
                f"verdict={rk_row.get('verdict')} | status={rec['overall_status']}",
                flush=True,
            )
            batch_records.append(rec)

    batch_records.sort(key=lambda r: r["case_id"])
    batch_path = exp_dir / "batch_results.json"
    batch_path.write_text(json.dumps(batch_records, ensure_ascii=False, indent=2), encoding="utf-8")

    # 审计盲评报告与打包源中零真实模型标识泄漏
    model_names = list(runs_by_model.keys())
    leaked_in_eval: list[str] = []
    audit_blob = packed_path.read_text(encoding="utf-8") + "\n" + batch_path.read_text(encoding="utf-8")
    for m in model_names:
        if m.lower() in audit_blob.lower():
            leaked_in_eval.append(m)

    ranking_by_case = {}
    for rec in batch_records:
        for r in rec["eval_axes"].get("results") or []:
            if r.get("type_id") == "ranking" and r.get("status") == "succeeded":
                ranking_by_case[rec["case_id"]] = r["output"]

    cases_meta = None
    if cases_meta_path and cases_meta_path.is_file():
        cases_meta = json.loads(cases_meta_path.read_text(encoding="utf-8"))

    unblind_rep = unblind_results(ranking_by_case, blind_key, cases_meta=cases_meta)
    unblind_rep["blind_audit"] = {
        "zero_model_name_leakage": len(leaked_in_eval) == 0,
        "leaked_models": leaked_in_eval,
        "evaluated_count": len(ranking_by_case),
        "expected_count": len(cases_list),
    }

    rep_json_path = exp_dir / "unblind_report.json"
    rep_md_path = exp_dir / "unblind_report.md"
    md_text = format_markdown_summary(unblind_rep)
    rep_json_path.write_text(json.dumps(unblind_rep, ensure_ascii=False, indent=2), encoding="utf-8")
    rep_md_path.write_text(md_text + "\n", encoding="utf-8")
    print("\n" + md_text, flush=True)
    return unblind_rep


def add_evaluate_subparser(sub: Any) -> Any:
    p = sub.add_parser("evaluate", help="在隔离实例中执行 pack + 路线A盲评 + 零泄漏审计 + unblind 复原出榜")
    p.add_argument("--cases", required=True, help="冻结的 cases.json 路径")
    p.add_argument("--run", action="append", required=True, help="模型纯净输出文件：模型名=路径（至少指定 2 个）")
    p.add_argument("--exp-dir", required=True, help="实验输出目录")
    p.add_argument("--instance-dir", required=True, help="隔离运行实例目录（如 .runtime/instances/inst-bc01）")
    p.add_argument("--template-instance", default="", help="可选模板实例目录（首次复制其 MCP/材料配置）")
    p.add_argument("--scenario", default="blind-insurance-route-a", help="对比场景 ID")
    p.add_argument("--source-name", default="blind-compare-outputs", help="注册的 case_outputs 信息源名")
    p.add_argument("--cases-meta", default="", help="可选外部 cases_meta.json 路径（仅评后合并展示）")
    p.add_argument("--workers", type=int, default=3, help="并发评测题数（默认 3）")
    p.add_argument("--seed", type=int, default=None, help="可选盲化乱序种子（默认密码学随机）")
    return p


def run_evaluate_cli(args: argparse.Namespace) -> int:
    runs_by_model: dict[str, dict[str, str]] = {}
    for label, path_str in _parse_kv(args.run, "--run"):
        runs_by_model[label] = load_model_outputs_file(Path(path_str))
    run_blind_evaluation(
        cases_path=Path(args.cases),
        runs_by_model=runs_by_model,
        exp_dir=Path(args.exp_dir),
        instance_dir=Path(args.instance_dir),
        template_instance_dir=Path(args.template_instance) if args.template_instance else None,
        scenario_id=args.scenario,
        source_name=args.source_name,
        workers=args.workers,
        seed=args.seed,
        cases_meta_path=Path(args.cases_meta) if args.cases_meta else None,
    )
    return 0
