import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from curl_mcp.generate import generate_project, write_drafts
from curl_mcp.probe import input_checks, observations, redact, tool_arguments

ROOT = Path(__file__).resolve().parents[1]


def test_sample_arguments_remove_only_explicit_injection():
    source = {'agentNo': '${env.AGENT}', 'extra': {'query': 'hello', 'time': '${time_utc8}'}, 'page': '1'}
    assert tool_arguments(source, {'agentNo': '${env.AGENT}', 'extra': {'time': '${time_utc8}'}}) == {
        'extra': {'query': 'hello'}, 'page': '1'}
    assert source['agentNo'] == '${env.AGENT}'
    with pytest.raises(ValueError, match='大小写'):
        tool_arguments(source, {'agentno': '${env.AGENT}'})
    with pytest.raises(ValueError, match='未被'):
        tool_arguments(source, {})


@pytest.mark.parametrize('payload,expected', [
    ({'code': 0, 'object': {'code': 1002, 'msg': '请求参数不合法'}}, '疑似业务失败'),
    ({'code': 0, 'object': {'msg': "errCode = 2, detailMessage = mismatched input"}}, '疑似业务失败'),
    ({'success': False}, '疑似业务失败'),
    ({'code': 0, 'data': {'total': 0, 'records': []}}, '空结果，待确认'),
    ({'code': 1002, 'data': {'total': 0, 'records': []}}, '疑似业务失败'),
    ({'code': 0, 'data': {'records': [{'code': 1002}]}}, '待确认'),
    ({'answer': 'no standard envelope'}, '待确认'),
])
def test_business_observations_do_not_claim_semantic_success(payload, expected):
    assert observations(payload)[0] == expected


def test_report_redacts_secrets_without_removing_business_fields():
    assert redact({'access_token': 'ephemeral', 'query': 'hello', 'msg': 'echo secret-value'}, ('secret-value',)) == {
        'access_token': '[REDACTED]', 'query': 'hello', 'msg': 'echo [REDACTED]'}
    assert redact('/code = 1002; echoed password: 1', ('1',)) == '/code = 1002; echoed password: [REDACTED]'


def test_input_checks_reproduce_string_pagination_and_missing_conditions():
    args = {'pageNo': '1', 'pageSize': '5', 'conditions': [
        {'field': 'clientSex', 'operator': 'MATCH', 'value': '男'}]}
    from curl_mcp.generate import generate_spec
    spec = generate_spec('https://example.invalid/query', args, 'query')
    schema = spec['paths']['/query']['post']['requestBody']['content']['application/json']['schema']
    checked = input_checks(args, schema)
    indexed = {(row['path'], row['change']): row for row in checked['cases']}
    assert checked['empty_object_accepted']
    assert indexed['/conditions', '空数组']['schema_accepts']
    assert indexed['/conditions', '省略字段']['schema_accepts']
    assert indexed['/conditions/0/operator', '省略字段']['schema_accepts']
    pagination = indexed['/pageNo', '数字字符串改为数字']
    assert not pagination['schema_accepts']
    assert pagination['errors'] == [{'path': '/pageNo', 'rule': 'type', 'expected': 'string', 'actual': 'int'}]
    assert args['pageNo'] == '1' and len(args['conditions']) == 1
    # Confirmed constraints change the audit without introducing special-case business rules.
    schema['required'] = ['conditions']
    schema['properties']['conditions']['minItems'] = 1
    schema['properties']['conditions']['items']['required'] = ['field', 'operator', 'value']
    checked = input_checks(args, schema)
    indexed = {(row['path'], row['change']): row for row in checked['cases']}
    assert not checked['empty_object_accepted']
    assert not indexed['/conditions', '空数组']['schema_accepts']
    assert not indexed['/conditions/0/operator', '省略字段']['schema_accepts']


def test_input_checks_bound_work_and_escape_json_pointers():
    checked = input_checks({'a/b~c': 5, 'id': '001'}, {'type': 'object'})
    assert any(c['path'] == '/a~1b~0c' and c['change'] == '数字改为字符串' for c in checked['cases'])
    assert not any(c['path'] == '/id' and c['change'] == '数字字符串改为数字' for c in checked['cases'])
    checked = input_checks({str(i): str(i) for i in range(200)}, {})
    assert checked['truncated'] and len(checked['cases']) == 100


def test_cli_calls_real_stdio_and_continues_after_business_and_http_errors(tmp_path):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            path = urlsplit(self.path)
            calls.append(path.path)
            status = 200
            if path.path == '/token':
                assert parse_qs(path.query)['client_secret'] == ['probe-only-secret']
                value = {'access_token': 'probe-only-token'}
            else:
                assert self.headers['token'] == 'probe-only-token'
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                assert body == {'query': '中文问题', 'agentNo': 'probe-agent'}
                assert 'agentno' not in body
                if path.path == '/b_bad':
                    value = {'code': 0, 'object': {'code': 1002, 'msg': '请求参数不合法'}}
                elif path.path == '/c_sql':
                    value = {'code': 0, 'object': {'msg': 'errCode = 2, mismatched input'}}
                elif path.path == '/d_http':
                    status, value = 500, {'message': 'mock backend failed'}
                else:
                    value = {'code': 0, 'data': {'total': 0, 'records': []}, 'access_token': 'must-be-redacted'}
            encoded = json.dumps(value).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        project = tmp_path / 'sample'
        curls, auth = project / 'curls', project / 'auth_curls'
        curls.mkdir(parents=True)
        auth.mkdir()
        names = ['a_good', 'b_bad', 'c_sql', 'd_http', 'e_after', 'f_missing', 'g_invalid', 'h_wrong_url', 'i_case']
        base = f'http://127.0.0.1:{server.server_port}'
        for name in names:
            body = {'query': '中文问题', 'agentNo': '${env.MCP_AGENT_NUMBER}'}
            (curls / f'{name}.txt').write_text('curl ' + base + '/' + name
                + " -H 'token: ${token}' --json " + shlex.quote(json.dumps(body, ensure_ascii=False)), encoding='utf-8')
            (auth / f'{name}.txt').write_text("curl --request POST '${env.AUTH_URL}' --url-query 'client_secret=${env.CLIENT_SECRET}'")
        spec, config = generate_project(curls, token_path='/access_token')
        spec['paths']['/g_invalid']['post']['requestBody']['content']['application/json']['schema']['required'] = ['missing']
        config['operations']['i_case']['inject_body'] = {'agentno': '${env.MCP_AGENT_NUMBER}'}
        draft = project / 'draft'
        write_drafts(draft, spec, config, source_dir=project)
        (curls / 'f_missing.txt').unlink()
        path = curls / 'h_wrong_url.txt'
        path.write_text(path.read_text().replace('/h_wrong_url', '/other'))
        export_dir = project / 'existing-client-configs'
        export_dir.mkdir()
        existing_export = export_dir / 'mcp.client.stdio.json'
        existing_export.write_text('keep this client config')
        env = {'MCP_CONFIG': 'draft/config.draft.yaml', 'MCP_TRANSPORT': 'http',
               'MCP_CLIENT_CONFIG_DIR': str(export_dir), 'MCP_AGENT_NUMBER': 'probe-agent',
               'AUTH_URL': base + '/token', 'CLIENT_SECRET': 'probe-only-secret'}
        env_file = project / '.env'
        env_file.write_text(''.join(f'{k}={v}\n' for k, v in env.items()))
        output = tmp_path / 'report'
        command = [sys.executable, str(ROOT / 'probe.py'), '--env-file', str(env_file),
                   '--curls', str(curls), '--output-dir', str(output)]
        result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=30,
                                env={**os.environ, **env})
        assert result.returncode == 1, result.stderr
        report = json.loads((output / 'report.json').read_text())
        rows = {r['name']: r for r in report['tools']}
        assert rows['a_good']['status'] == rows['e_after']['status'] == 'MCP 成功'
        assert rows['a_good']['business'] == '空结果，待确认'
        assert rows['b_bad']['business'] == rows['c_sql']['business'] == '疑似业务失败'
        assert rows['d_http']['status'] == 'MCP 失败'
        assert all(rows[n]['status'] == '样例不合法' for n in names[5:])
        assert calls == [path for name in names[:5] for path in ('/token', '/' + name)]
        assert existing_export.read_text() == 'keep this client config'
        text = (output / 'report.json').read_text() + (output / 'report.md').read_text()
        assert all(secret not in text for secret in ['probe-only-secret', 'probe-only-token', 'must-be-redacted'])
        assert '/object/code = 1002' in text
        assert rows['a_good']['input_checks']['empty_object_accepted']
        # Offline auditing never starts the child or fetches tokens, even if auth is broken.
        (auth / 'a_good.txt').write_text("curl '${env.UNSET_AUTH_URL}'")
        offline_output = tmp_path / 'offline-report'
        offline = subprocess.run(command[:-1] + [str(offline_output), '--offline'], cwd=tmp_path,
                                 capture_output=True, text=True, timeout=15, env={**os.environ, **env})
        assert offline.returncode == 1  # Includes the pre-existing invalid samples.
        offline_report = json.loads((offline_output / 'report.json').read_text())
        assert offline_report['offline'] is True
        assert offline_report['tools'][0]['status'] == '离线检查完成，未调用'
        assert not (offline_output / 'server.stderr.log').exists()
        assert not (offline_output / 'mcp.client.stdio.json').exists()
        assert len(calls) == 10
        # Startup failure is saved and is not reported as a successful test run.
        (auth / 'a_good.txt').write_text("curl '${env.UNSET_AUTH_URL}'")
        failed_output = tmp_path / 'failed-report'
        result = subprocess.run(command[:-1] + [str(failed_output)], cwd=tmp_path,
                                capture_output=True, text=True, timeout=30, env={**os.environ, **env})
        failed = json.loads((failed_output / 'report.json').read_text())
        assert result.returncode == 1
        assert failed['startup_error']
        assert failed['tools'][0]['status'] == '服务连接失败，未调用'
        assert len(calls) == 10
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
