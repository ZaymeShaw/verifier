"""按 gold-20261115-unredacted.json（按 trace_id 绑定）给 11 条不脱敏 from_trace 结果打分。
用法: python report/eval-main-axis/score_unredacted.py <标签=result.json> [...]"""
import json, sys
from pathlib import Path

GOLD = json.loads((Path(__file__).parent / 'gold-20261115-unredacted.json').read_text())
LABEL = {'做成了': 'fulfilled', '没做成': 'not_fulfilled', '不确定': 'not_evaluable', '做不了': 'cannot'}


def score(path):
    rows = []
    for run in json.loads(Path(path).read_text())['runs']:
        key = next((k for k in GOLD if k != '_meta' and run['case_id'].endswith(k.removeprefix('from-trace-'))), None)
        verdict = ((run.get('eval_axes') or {}).get('main_verdict') or {}).get('verdict')
        tid = ((run.get('trace') or {}).get('input') or {}).get('from_trace', {}).get('trace_id')
        if key is None:
            rows.append((run['case_id'], verdict, '无 gold')); continue
        g = GOLD[key]
        mark = '✓' if LABEL.get(verdict) in g['accept'] else '✗'
        if tid and tid != g['trace_id']:
            mark += '（trace_id 不符）'
        rows.append((key, verdict, mark))
    return rows


for arg in sys.argv[1:]:
    tag, path = arg.split('=', 1)
    rows = score(path)
    ok = sum(r[2].startswith('✓') for r in rows)
    print(f'== {tag}: {ok}/{len(rows)}')
    for r in rows:
        print('  ', *r)
