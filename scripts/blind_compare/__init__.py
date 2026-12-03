"""盲测多模型对比实验管理包（scripts/blind_compare）。

统一收口：
1. sample_cases：从基准题集分层抽样并冻结盲测输入（剥离原题号标签）；
2. collect_models：驱动业务服务与本机模型切换网关顺序采集多模型真实交付；
3. pack_unblind：逐题密码学乱序盲化打包（pack）与评后解密复原统计（unblind）；
4. run_experiment：在隔离实例中挂载 case_outputs 与对比场景，并发执行评测并自动复原出榜。
"""
from __future__ import annotations

from .pack_unblind import (
    format_markdown_summary,
    invoke_endpoint_for_cases,
    load_model_outputs_file,
    load_ranking_runs,
    main,
    pack_blind_outputs,
    sanitize_delivery_payload,
    unblind_results,
)

__all__ = [
    "format_markdown_summary",
    "invoke_endpoint_for_cases",
    "load_model_outputs_file",
    "load_ranking_runs",
    "main",
    "pack_blind_outputs",
    "sanitize_delivery_payload",
    "unblind_results",
]
