"""统一 CLI 入口：`bash run.sh python -m scripts.blind_compare <sample|collect|pack|evaluate|unblind>`。"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
from typing import Optional

from .collect_models import add_collect_subparser, run_collect_cli
from .pack_unblind import add_pack_subparser, add_unblind_subparser, run_pack_cli, run_unblind_cli
from .run_experiment import add_evaluate_subparser, run_evaluate_cli
from .sample_cases import add_sample_subparser, run_sample_cli


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.blind_compare",
        description="盲测多模型对比实验管理 CLI（抽样冻结 / 多模型采集 / 盲化打包 / 路线A盲评 / 解密复原）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    add_sample_subparser(sub)
    add_collect_subparser(sub)
    add_pack_subparser(sub)
    add_evaluate_subparser(sub)
    add_unblind_subparser(sub)

    args = parser.parse_args(argv)
    if args.cmd == "sample":
        return run_sample_cli(args)
    if args.cmd == "collect":
        return run_collect_cli(args)
    if args.cmd == "pack":
        return run_pack_cli(args)
    if args.cmd == "evaluate":
        return run_evaluate_cli(args)
    if args.cmd == "unblind":
        return run_unblind_cli(args)
    raise ValueError(f"未知子命令：{args.cmd}")


if __name__ == "__main__":
    raise SystemExit(main())
