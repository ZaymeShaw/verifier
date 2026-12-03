"""真实线程池、API、SQLite；只替换案例业务执行和批次外部依赖。"""
import sqlite3
import os
import shutil
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi.testclient import TestClient

from impl.core import eval_axes, materials_store, pipeline, run_store
from impl.core.llm_tracing import current_identity, _wire
from impl.core.run_store import LatestRunStore
from impl.core.schema import CheckReport, ClusterSummary, JudgeResult, RunTrace
from impl.server import batch_jobs, service
from impl.server.app import create_app


def until(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.01)
    raise AssertionError('condition not reached')


@pytest.fixture
def batch_env(monkeypatch, tmp_path):
    store = LatestRunStore(tmp_path / 'latest.sqlite3')
    monkeypatch.setattr(run_store, 'STORE', store)
    monkeypatch.setattr(materials_store, 'require_materials', lambda _: None)
    monkeypatch.setattr(eval_axes, 'validate_eval_axes_cases', lambda *_: None)
    monkeypatch.setattr(service, 'projects', lambda: {'projects': ['llm_probe']})
    monkeypatch.setattr(service, 'list_case_pools', lambda _: {'pools': []})
    monkeypatch.setattr(service, 'eval_axes_types', lambda _: {'types': []})
    monkeypatch.delenv('VERIFIER_INSTANCE', raising=False)
    monkeypatch.setenv('VERIFIER_TRACING_ENABLED', '0')
    calls, summaries = [], []
    gates = [threading.Event() for _ in range(6)]
    cases = [{'id': 'duplicate', 'project_id': 'llm_probe', 'scenario': 'test', 'intent': None,
              'live_request': {'index': i}, 'output': None, 'reference': None, 'seed': None} for i in range(6)]

    def execute(index, case, project):
        calls.append((index, dict(current_identity())))
        assert gates[index].wait(60), 'test did not release case'
        trace = RunTrace(trace_id=f'trace-{index}', project_id=project, case_id='duplicate',
                         input=case['live_request'], normalized_request={}, raw_response={'answer': f'raw-{index}'})
        judge = JudgeResult(trace_id=trace.trace_id, project_id=project,
                            summary={'fulfillment_status': 'fulfilled', 'reason': f'result-{index}'})
        return {'trace': trace, 'judge': judge, 'check': CheckReport(passed=True)}

    original_summary = pipeline.summarize_batch

    def summarize(project, runs):
        summaries.append([pipeline._run_trace(run).trace_id for run in runs])
        for index, run in enumerate(runs):
            trace = pipeline._run_trace(run)
            if trace.trace_id:
                assert trace.raw_response == {'answer': f'raw-{index}'}
        return original_summary(project, runs)

    monkeypatch.setattr(pipeline, '_batch_case_traced', execute)
    monkeypatch.setattr(pipeline, 'cluster', lambda project, _: ClusterSummary(project_id=project))
    monkeypatch.setattr(pipeline, 'check', lambda *a: CheckReport(passed=True))
    monkeypatch.setattr(pipeline, 'summarize_batch', summarize)
    app = create_app()
    with TestClient(app) as client:
        env = SimpleNamespace(store=store, calls=calls, summaries=summaries, gates=gates, cases=cases,
                              client=client, app=app, project='llm_probe')
        yield env
        for gate in gates:
            gate.set()
        until(lambda: not store.load(env.project)['batch'] or store.load(env.project)['batch']['status'] in ('completed', 'failed', 'paused'))


def start(env, count=6, concurrency=2):
    response = env.client.post('/api/batch_start', json={'project': env.project, 'cases': env.cases[:count], 'concurrency': concurrency})
    assert response.status_code == 200, response.text
    return {'project': env.project, 'job_id': response.json()['job_id']}


def state(env, body):
    response = env.client.post('/api/batch_status', json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_pause_drain_restart_resume_keeps_identity_order_and_results(batch_env, monkeypatch):
    e = batch_env
    monkeypatch.setattr(batch_jobs, 'MAX_BATCH_EVENTS', 1)
    body = start(e)
    until(lambda: len(e.calls) == 2)
    assert state(e, body)['pending'] == 4
    assert e.client.post('/api/batch_pause', json=body).json()['status'] == 'pausing'
    assert e.client.post('/api/batch_pause', json=body).json()['status'] == 'pausing'
    assert e.client.post('/api/batch_resume', json=body).json()['status'] == 'pausing'
    e.gates[1].set()  # 先返回索引 1，不能因此领取索引 2。
    until(lambda: state(e, body)['done'] == 1)
    assert [i for i, _ in e.calls] == [0, 1]
    assert e.summaries == []
    e.gates[0].set()
    until(lambda: state(e, body)['status'] == 'paused')
    saved = state(e, body)['runs']
    assert [r['request_index'] for r in saved] == [0, 1]
    assert state(e, body)['running'] == 0
    assert state(e, body)['pending'] == 4
    for action, extra in (('/api/run_workspace/clear', {'keep_cases': True}),
                          ('/api/run_workspace/replace', {'cases': e.cases}),
                          ('/api/batch_start', {'cases': e.cases})):
        payload = {'project': e.project, **extra}
        assert e.client.post(action, json=payload).status_code == 409
    assert e.client.post('/api/batch_resume', json={**body, 'job_id': 'stale'}).status_code == 409
    # 新 Store 实例 + 已不存在的原进程：正常暂停不被当作服务崩溃。
    with sqlite3.connect(e.store.path) as db:
        db.execute('UPDATE current_batches SET owner_pid=-1')
    restarted = LatestRunStore(e.store.path)
    monkeypatch.setattr(run_store, 'STORE', restarted)
    assert restarted.load(e.project)['batch']['status'] == 'paused'
    with ThreadPoolExecutor(max_workers=6) as executor:
        responses = list(executor.map(lambda _: batch_jobs.resume_batch(body), range(6)))
    assert all(r['job_id'] == body['job_id'] for r in responses)
    until(lambda: len(e.calls) == 4)
    assert sorted(i for i, _ in e.calls) == [0, 1, 2, 3]
    assert state(e, body)['running'] == 2  # 并发仍为原来的 2。
    assert state(e, body)['pause_requested']  # 即使另一页没轮询到 paused，也不能恢复自动补跑。
    e.client.post('/api/batch_pause', json=body)
    e.gates[2].set(); e.gates[3].set()
    until(lambda: state(e, body)['status'] == 'paused')
    assert len(e.calls) == 4
    assert state(e, body)['runs'][:2] == saved
    for gate in e.gates:
        gate.set()
    e.client.post('/api/batch_resume', json=body)
    until(lambda: state(e, body)['status'] == 'completed')
    final = state(e, body)
    assert sorted(i for i, _ in e.calls) == list(range(6))
    assert e.summaries == [[f'trace-{i}' for i in range(6)]]
    assert final['result']['total'] == 6
    assert [r['request_key'] for r in final['result']['runs']] == [f"{body['job_id']}:{i}" for i in range(6)]
    assert final['result']['runs'][:2] == saved
    for index, identity in e.calls:
        assert identity['run_id'] == body['job_id']
        assert identity['execution_id'] == _wire(f"{body['job_id']}:{index}")
    assert e.client.post('/api/batch_resume', json=body).json()['status'] == 'completed'
    assert len(e.calls) == 6
    with sqlite3.connect(e.store.path) as db:
        assert db.execute('SELECT COUNT(*) FROM batch_checkpoints').fetchone()[0] == 0


def test_last_inflight_group_finishes_instead_of_empty_pause(batch_env):
    e = batch_env
    body = start(e, count=2)
    until(lambda: len(e.calls) == 2)
    assert e.client.post('/api/batch_pause', json=body).json()['status'] == 'running'
    e.gates[0].set(); e.gates[1].set()
    until(lambda: state(e, body)['status'] == 'completed')
    assert len(e.summaries) == 1


def test_pause_before_first_claim_and_resume_launch_failure(batch_env, monkeypatch):
    e = batch_env
    real_launch = batch_jobs._launch
    monkeypatch.setattr(batch_jobs, '_launch', lambda *a: None)
    body = start(e, count=3)
    e.client.post('/api/batch_pause', json=body)
    batch = e.store.load(e.project)['batch']
    batch_jobs._run_batch_job(body['job_id'], e.project, e.cases[:3], 2, batch['bindings'], e.store)
    assert state(e, body)['status'] == 'paused'
    assert e.calls == []
    monkeypatch.setattr(batch_jobs, '_launch', real_launch)
    monkeypatch.setattr(batch_jobs.threading.Thread, 'start', lambda _: (_ for _ in ()).throw(RuntimeError('cannot start worker')))
    response = e.client.post('/api/batch_resume', json=body)
    assert response.status_code == 500
    failed = state(e, body)
    assert failed['status'] == 'failed'
    assert all(row['status'] == 'error' for row in failed['case_states'])


def test_pausing_crash_preserves_saved_results_and_marks_remaining(tmp_path, monkeypatch):
    store = LatestRunStore(tmp_path / 'latest.sqlite3')
    ids = store.start('p', 'job', [{'id': 'x'}] * 3)
    assert store.claim_case('p', 'job', 0)
    assert store.claim_case('p', 'job', 1)
    store.save_run('p', 'job', ids[0], {'status': 'done'})
    store.pause('p', 'job')
    monkeypatch.setattr(run_store, '_alive', lambda _: False)
    loaded = store.load('p')
    assert loaded['batch']['status'] == 'failed'
    assert [r['status'] for r in loaded['cases']] == ['done', 'error', 'error']
    assert len(loaded['runs']) == 1


def test_saved_failure_is_not_reexecuted(batch_env):
    e = batch_env
    ids = e.store.start(e.project, 'job', e.cases[:2], concurrency=1)
    e.store.claim_case(e.project, 'job', 0)
    failure = {'status': 'error', 'run_status': 'error', 'error': 'saved failure'}
    e.store.save_run(e.project, 'job', ids[0], failure, checkpoint=failure)
    e.store.pause(e.project, 'job'); e.store.mark_paused(e.project, 'job')
    e.gates[1].set()
    body = {'project': e.project, 'job_id': 'job'}
    e.client.post('/api/batch_resume', json=body)
    until(lambda: state(e, body)['status'] == 'completed')
    assert [i for i, _ in e.calls] == [1]
    assert state(e, body)['result']['run_status'] == 'error'


def test_checkpoint_and_display_result_commit_together(tmp_path):
    store = LatestRunStore(tmp_path / 'latest.sqlite3')
    identity = store.start('p', 'job', [{'id': 'x'}])[0]
    store.claim_case('p', 'job', 0)
    with pytest.raises(TypeError):
        store.save_run('p', 'job', identity, {'status': 'done'}, checkpoint={'invalid': object()})
    loaded = store.load('p')
    assert loaded['runs'] == []
    assert loaded['cases'][0]['status'] == 'running'


def test_resume_rejects_missing_full_checkpoint_without_using_display_result(tmp_path):
    store = LatestRunStore(tmp_path / 'latest.sqlite3')
    ids = store.start('p', 'job', [{'id': 'x'}, {'id': 'y'}])
    store.claim_case('p', 'job', 0)
    store.save_run('p', 'job', ids[0], {'status': 'done'})
    store.pause('p', 'job'); store.mark_paused('p', 'job')
    with pytest.raises(run_store.WorkspaceConflict, match='检查点'):
        store.resume('p', 'job')
    assert store.load('p')['batch']['status'] == 'paused'


def test_independent_store_instances_cannot_both_acquire_resume(tmp_path):
    store = LatestRunStore(tmp_path / 'latest.sqlite3')
    store.start('p', 'job', [{'id': 'x'}, {'id': 'y'}], concurrency=2)
    store.pause('p', 'job'); store.mark_paused('p', 'job')
    with ThreadPoolExecutor(max_workers=8) as executor:
        claimed = list(executor.map(lambda _: LatestRunStore(store.path).resume('p', 'job'), range(8)))
    assert sum(result is not None for result in claimed) == 1
    assert store.load('p')['batch']['status'] == 'running'


def test_partial_selection_keeps_original_pool_binding_and_unselected_results(batch_env):
    e = batch_env
    ids = e.store.start(e.project, 'old', e.cases)
    for identity in ids:
        e.store.save_run(e.project, 'old', identity, {'status': 'done', 'marker': identity['pool_index']})
    e.store.finish(e.project, 'old')
    selected = [e.cases[4], e.cases[1]]
    response = e.client.post('/api/batch_start', json={'project': e.project, 'cases': selected,
                                                    'pool_indexes': [4, 1], 'concurrency': 1})
    assert response.status_code == 200, response.text
    body = {'project': e.project, 'job_id': response.json()['job_id']}
    until(lambda: len(e.calls) == 1)
    e.client.post('/api/batch_pause', json=body)
    e.gates[0].set()
    until(lambda: state(e, body)['status'] == 'paused')
    assert state(e, body)['runs'][0]['pool_index'] == 4
    e.gates[1].set()
    e.client.post('/api/batch_resume', json=body)
    until(lambda: state(e, body)['status'] == 'completed')
    runs = state(e, body)['result']['runs']
    assert [r['pool_index'] for r in runs] == [4, 1]
    assert [r['trace']['input']['index'] for r in runs] == [4, 1]
    loaded = e.store.load(e.project)
    assert [r['request_key'] for r in loaded['runs']] == ['old:0', body['job_id']+':1', 'old:2', 'old:3', body['job_id']+':0', 'old:5']


def test_browser_pause_refresh_cross_tab_resume_and_network_recovery(batch_env):
    e = batch_env
    cli = shutil.which('playwright-cli')
    if not cli:
        pytest.skip('browser regression requires playwright-cli')
    module = Path(cli).resolve().parent / 'node_modules' / 'playwright'
    if not module.exists():
        pytest.skip('Playwright library is unavailable')
    e.store.replace(e.project, e.cases, 'manual')

    @e.app.post('/test/release/{index}')
    def release(index: int):
        e.gates[index].set()
        return {'ok': True}

    @e.app.get('/test/calls')
    def calls():
        return {'indexes': [i for i, _ in e.calls]}

    sock = socket.socket(); sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(e.app, log_level='error'))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    thread.start()
    try:
        until(lambda: server.started)
        result = subprocess.run(['node', str(Path(__file__).with_name('batch_pause_browser.js'))],
                                env={**os.environ, 'BATCH_TEST_URL': f'http://127.0.0.1:{port}', 'PLAYWRIGHT_MODULE': str(module)},
                                text=True, capture_output=True, timeout=150)
        assert result.returncode == 0, result.stdout + result.stderr
        assert sorted(i for i, _ in e.calls) == list(range(6))
        assert len(e.summaries) == 1
    finally:
        for gate in e.gates:
            gate.set()
        server.should_exit = True
        thread.join(10); sock.close()
