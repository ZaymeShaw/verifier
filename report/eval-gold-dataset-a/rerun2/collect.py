"""直接调业务 18066 跑数据集 A 120 题，只收业务回答和 Langfuse trace_id，不经 verifier、不跑评测。

请求体与 verifier 发的一致（mock_cases-120.json 的 seed.turns）；多轮在同一 session 里带上前几轮问答，
assistant 内容取上一轮回答的 answer 字段（与 verifier 的做法相同）。每轮发新的 W3C traceparent，
业务据此把 Langfuse trace id 设为其中的 trace-id。case 内串行，case 间并发。结果逐条写 runs.jsonl，可续跑。
用法：python collect.py [--only A01,F20] [--concurrency 4]
"""
import argparse, json, secrets, threading, time, urllib.request, uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).parent
CASES = HERE.parents[2] / 'impl/data/llm_probe_loop/mock_cases-120.json'
URL = 'http://127.0.0.1:18066/v1/chat'
OUT = HERE / 'runs.jsonl'
LOCK = threading.Lock()


def post(body, traceparent):
    req = urllib.request.Request(URL, json.dumps(body, ensure_ascii=False).encode(),
                                 {'Content-Type': 'application/json', 'traceparent': traceparent})
    with urllib.request.urlopen(req, timeout=240) as r:
        return r.status, json.load(r)


def seed_turns(case):
    """多轮题取 seed.turns；单轮题没有 seed，live_request 就是唯一一轮。"""
    return (case.get('seed') or {}).get('turns') or [{'turn_index': 1, 'request': case['live_request']}]


def run_case(case):
    cid = case['id'].split('-')[-1]
    session = f'gold-rerun-{cid}-{uuid.uuid4().hex[:8]}'
    history, turns = [], []
    for t in seed_turns(case):
        body = dict(t['request']['body'])
        user = [m for m in body['messages'] if m['role'] == 'user'][-1]
        body.update(session_id=session, trace_id=f'gold-req-{uuid.uuid4().hex}', messages=history + [user])
        trace_id = uuid.uuid4().hex
        started = time.strftime('%Y-%m-%dT%H:%M:%S%z')
        try:
            status, resp = post(body, f'00-{trace_id}-{secrets.token_hex(8)}-01')
            err = None
        except Exception as exc:  # 记下失败，不再继续这条的后续轮
            status, resp, err = None, None, f'{type(exc).__name__}: {exc}'
        answer = (resp or {}).get('answer')
        turns.append({'turn': t['turn_index'], 'user': user['content'], 'answer': answer, 'response': resp,
                      'trace_id': trace_id, 'request_trace_id': body['trace_id'], 'started_at': started,
                      'http_status': status, 'error': err})
        if err or not answer:
            break
        history += [user, {'role': 'assistant', 'content': answer}]
    rec = {'id': cid, 'session_id': session, 'turns': turns,
           'complete': len(turns) == len(seed_turns(case)) and not any(x['error'] for x in turns)}
    with LOCK, OUT.open('a') as f:
        f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    print(time.strftime('%H:%M:%S'), cid, 'ok' if rec['complete'] else 'FAIL', len(turns), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--only', default='')
    ap.add_argument('--concurrency', type=int, default=4)
    a = ap.parse_args()
    cases = json.loads(CASES.read_text())
    done = set()
    if OUT.exists():
        done = {r['id'] for r in map(json.loads, OUT.read_text().splitlines()) if r['complete']}
    want = set(filter(None, a.only.split(',')))
    todo = [c for c in cases if (c['id'].split('-')[-1] in want if want else c['id'].split('-')[-1] not in done)]
    print('todo', len(todo), flush=True)
    with ThreadPoolExecutor(a.concurrency) as ex:
        list(ex.map(run_case, todo))


if __name__ == '__main__':
    main()
