"""Sample-driven MCP smoke test; business observations are not success assertions."""
import argparse
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

from dotenv import dotenv_values
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from jsonschema import Draft202012Validator, ValidationError

from .body import references
from .config import load
from .generate import parse_curl

ROOT = Path(__file__).resolve().parents[1]
SECRET_KEY = re.compile(r'token|secret|password|authorization|cookie', re.I)


def pointer(path):
    return ''.join('/' + str(part).replace('~', '~0').replace('/', '~1') for part in path) or '/'


def validation_errors(validator, arguments):
    errors = []
    for exc in validator.iter_errors(arguments):
        item = {'path': pointer(exc.absolute_path), 'rule': exc.validator}
        if exc.validator == 'type':
            item.update(expected=exc.validator_value, actual=type(exc.instance).__name__)
        elif exc.validator == 'required' and isinstance(exc.instance, dict):
            item['missing'] = [key for key in exc.validator_value if key not in exc.instance]
        errors.append(item)
    return errors


def input_checks(arguments, schema):
    """Local mutations diagnose the published contract; never send extra HTTP requests."""
    validator = Draft202012Validator(schema)
    result = {'scope': '仅离线校验当前 Schema；不代表上游接受，不推断业务必填项',
              'empty_object_accepted': validator.is_valid({}), 'cases': [], 'truncated': False}

    def check(path, change, replacement=None):
        if len(result['cases']) >= 100:
            result['truncated'] = True
            return
        modified = copy.deepcopy(arguments)
        parent = modified
        for key in path[:-1]:
            parent = parent[key]
        if change == '省略字段':
            del parent[path[-1]]
        else:
            parent[path[-1]] = replacement
        errors = validation_errors(validator, modified)
        result['cases'].append({'path': pointer(path), 'change': change,
                                'schema_accepts': not errors, 'errors': errors})

    def visit(value, path=()):
        if result['truncated']:
            return
        if isinstance(value, dict):
            for key, child in value.items():
                check((*path, key), '省略字段')
                visit(child, (*path, key))
                if result['truncated']:
                    break
        elif isinstance(value, list):
            check(path, '空数组', [])
            if value:
                visit(value[0], (*path, 0))
        elif isinstance(value, str):
            # JSON numeric spelling only; identifiers such as 001 stay strings.
            try:
                number = json.loads(value)
            except ValueError:
                return
            if type(number) in (int, float) and re.fullmatch(r'-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?', value):
                check(path, '数字字符串改为数字', number)
        elif type(value) in (int, float):
            check(path, '数字改为字符串', str(value))

    visit(arguments)
    return result


def redact(value, secrets=()):
    if isinstance(value, dict):
        return {k: '[REDACTED]' if SECRET_KEY.search(k) else redact(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, secrets) for v in value]
    if isinstance(value, str):
        for secret in secrets:
            if len(secret) < 4:
                # Short test credentials must not destroy unrelated status codes,
                # timestamps or file paths by replacing digits inside larger words.
                value = re.sub(r'(?<!\w)' + re.escape(secret) + r'(?!\w)', '[REDACTED]', value)
            else:
                value = value.replace(secret, '[REDACTED]')
    return value


def tool_arguments(body, injected):
    """Remove only fields the selected deployment supplies; never guess model inputs."""
    args = copy.deepcopy(body)
    for key, value in injected.items():
        if key not in args:
            if any(k.casefold() == key.casefold() for k in args):
                raise ValueError(f'inject_body 字段大小写与 cURL 不一致: {key}')
            continue
        if isinstance(value, dict) and value and isinstance(args[key], dict):
            remaining = tool_arguments(args[key], value)
            if remaining:
                args[key] = remaining
                continue
        del args[key]
    if list(references(args)):
        raise ValueError('cURL 含有未被当前 inject_body 接管的占位符')
    return args


def observations(data):
    """Inspect envelope fields, not business records; never label a response business-success."""
    signals, suspicious, empty = [], False, False

    def visit(value, path=''):
        nonlocal suspicious, empty
        if not isinstance(value, dict):
            return
        for key, item in value.items():
            where = path + '/' + key
            lowered = key.lower()
            if lowered in {'code', 'errcode', 'errorcode', 'success', 'message', 'msg', 'detailmessage', 'error'} and not isinstance(item, (dict, list)):
                signals.append(f'{where} = {str(item)[:400]}')
                if lowered in {'code', 'errcode', 'errorcode'}:
                    if not isinstance(item, bool) and re.fullmatch(r'-?\d+', str(item)) and int(item) != 0:
                        suspicious = True
                if lowered == 'success' and item is False:
                    suspicious = True
                if lowered == 'error' and item:
                    suspicious = True
                # Some gateways embed the downstream error inside a message string.
                if isinstance(item, str) and re.search(r'\berr(?:or)?code\s*[:=]\s*-?[1-9]\d*\b', item, re.I):
                    suspicious = True
            if lowered in {'total', 'count'} and isinstance(item, (int, float)):
                signals.append(f'{where} = {item}')
                if item == 0:
                    empty = True
            if isinstance(item, list):
                signals.append(f'{where}: {len(item)} items')
                if not item and lowered in {'records', 'rows', 'items', 'docs', 'results', 'list', 'data'}:
                    empty = True
            elif lowered in {'data', 'object', 'result', 'response', 'error'}:
                visit(item, where)

    visit(data)
    if isinstance(data, dict) and isinstance(data.get('events'), list):
        for index, event in enumerate(data['events']):
            if isinstance(event, dict):
                if event.get('event') == 'error':
                    suspicious = True
                    signals.append(f'/events/{index}/event = error')
                visit(event.get('data'), f'/events/{index}/data')
    if empty:
        signals.append('出现空结果信号：只能说明本次条件下的返回；不能据此断言名下无客户或支持无条件查询。')
    return ('疑似业务失败' if suspicious else '空结果，待确认' if empty else '待确认'), signals


def save_report(report, output, secrets):
    safe = redact(report, secrets)
    (output / 'report.json').write_text(json.dumps(safe, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')
    lines = ['# MCP 批量自检', '', f"配置：`{safe['config']}`", '',
             ('本次仅离线参数检查，未启动 MCP、未发送鉴权或业务请求。' if safe.get('offline') else
              '通过 stdio 启动实际 server.py，按 cURL 样例逐个调用。MCP 成功不等于业务成功。'), '',
             '| 工具 | 调用状态 | 业务观察 | 耗时（秒） |', '|---|---|---|---|']
    for row in safe['tools']:
        lines.append(f"| {row['name']} | {row['status']} | {row.get('business', '未判断')} | {row.get('seconds', '—')} |")
    if safe.get('startup_error'):
        lines += ['', '启动失败：' + safe['startup_error'], '请同时查看 server.stderr.log。']
    for row in safe['tools']:
        lines += ['', '## ' + row['name'], '']
        checks = row.get('input_checks')
        if checks:
            lines += ['离线参数边界（未发送这些变体）：', '',
                      f"空对象是否被 Schema 接受：{'是（需确认约束是否充分）' if checks['empty_object_accepted'] else '否'}", '',
                      '| 字段 | 变体 | Schema 结果 |', '|---|---|---|']
            for case in checks['cases']:
                lines.append(f"| {case['path'].replace('|', '&#124;')} | {case['change']} | {'接受，业务含义待确认' if case['schema_accepts'] else '拒绝'} |")
            if checks['truncated']:
                lines += ['', '已达到 100 个变体上限；数组内部只检查首个样例元素。']
        lines += ['', '```json', json.dumps(row, ensure_ascii=False, indent=2, default=str), '```']
    (output / 'report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


async def probe(config_path, env_file, curls, output, env, *, offline=False):
    settings, spec = load(config_path)
    schemas = {item['post']['operationId']: item['post']['requestBody']['content']['application/json']['schema']
               for item in spec['paths'].values()}
    secrets = tuple(v for k, v in env.items() if SECRET_KEY.search(k) and v)
    report = {'config': str(config_path), 'curls': str(curls), 'transport': 'stdio', 'offline': offline,
              'started_at': datetime.now(timezone.utc).isoformat(), 'tools': []}
    for name, op in settings.operations.items():
        row = {'name': name, 'status': '等待调用', 'url': op.url, 'inject_body': op.inject_body}
        try:
            source = curls / (name + '.txt')
            if not source.is_file():
                raise ValueError('缺少同名 cURL 样例')
            url, body = parse_curl(source.read_text(encoding='utf-8'))
            if url != op.url:
                raise ValueError('cURL URL 与当前配置 URL 不同，未发送请求')
            row['arguments'] = tool_arguments(body, op.inject_body)
            row['input_checks'] = input_checks(row['arguments'], schemas[name])
            Draft202012Validator(schemas[name]).validate(row['arguments'])
        except ValidationError as exc:
            row.update(status='样例不合法', error='工具 Schema 校验失败',
                       validation_errors=validation_errors(Draft202012Validator(schemas[name]), row['arguments']))
        except (ValueError, OSError) as exc:
            row.update(status='样例不合法', error=str(exc))
        report['tools'].append(row)
    report['unused_curls'] = sorted(p.name for p in curls.glob('*.txt') if p.stem not in settings.operations)
    if offline:
        for row in report['tools']:
            if row['status'] == '等待调用':
                row['status'] = '离线检查完成，未调用'
        save_report(report, output, secrets)
        return int(any(row['status'] == '样例不合法' for row in report['tools']))
    save_report(report, output, secrets)
    # Freeze the same dotenv/process values in the child; never reuse stale exported client JSON.
    transport = StdioTransport(command=sys.executable,
        args=['-X', 'utf8', str(ROOT / 'server.py'), '--env-file', str(env_file),
              '--config', str(config_path), '--transport', 'stdio'],
        cwd=str(ROOT), env={**env, 'MCP_CLIENT_CONFIG_DIR': str(output)}, log_file=output / 'server.stderr.log')
    try:
        if any(row['status'] == '等待调用' for row in report['tools']):
            async with Client(transport, init_timeout=30) as client:
                listed = {tool.name for tool in await client.list_tools()}
                for row in report['tools']:
                    if row['status'] != '等待调用':
                        continue
                    started = time.monotonic()
                    print(f"调用 {row['name']} …", flush=True)
                    try:
                        if row['name'] not in listed:
                            raise ValueError('Configured tool not advertised')
                        result = await client.call_tool(row['name'], row['arguments'], raise_on_error=False,
                                                       timeout=settings.operations[row['name']].timeout_seconds + 10)
                        row['status'] = 'MCP 失败' if result.is_error else 'MCP 成功'
                        row['response'] = result.data
                        if result.data is None:
                            row['content'] = []
                            for part in result.content:
                                item = part.model_dump(mode='json')
                                if item.get('type') == 'text':
                                    try:
                                        item['text'] = json.loads(item['text'])
                                    except ValueError:
                                        pass
                                row['content'].append(item)
                        if not result.is_error:
                            row['business'], row['signals'] = observations(result.data)
                    except Exception as exc:
                        # Library exceptions may contain credentials; keep only the exception type.
                        row.update(status='MCP 失败', error=type(exc).__name__)
                    row['seconds'] = round(time.monotonic() - started, 3)
                    save_report(report, output, secrets)
                    print(f"  {row['status']} / {row.get('business', '未判断')} ({row['seconds']}s)", flush=True)
    except Exception as exc:
        report['startup_error'] = type(exc).__name__
        for row in report['tools']:
            if row['status'] == '等待调用':
                row['status'] = '服务连接失败，未调用'
    save_report(report, output, secrets)
    return int(bool(report.get('startup_error')) or any(
        row['status'] != 'MCP 成功' or row.get('business') == '疑似业务失败' for row in report['tools']))


async def main():
    parser = argparse.ArgumentParser(description='通过真实 MCP 逐个调用 cURL 样例，保存参数、响应和耗时；会发送真实请求')
    parser.add_argument('--curls', required=True, type=Path, help='业务 cURL 样例目录，一工具一同名 txt')
    parser.add_argument('--env-file', type=Path, default=ROOT / '.env')
    parser.add_argument('--config', type=Path, help='覆盖 MCP_CONFIG，相对于 .env 目录')
    parser.add_argument('--output-dir', type=Path, help='报告输出目录，必须为空；默认 .probe/ 下独立目录')
    parser.add_argument('--offline', action='store_true', help='仅检查样例和参数边界，不启动服务、不发请求')
    args = parser.parse_args()
    env_file = args.env_file.resolve()
    if not env_file.is_file() or not args.curls.is_dir():
        parser.error('.env 或 cURL 目录不存在')
    env = {k: os.environ.get(k, v or '') for k, v in dotenv_values(env_file).items()}
    selected = str(args.config) if args.config else env.get('MCP_CONFIG', '').strip()
    if not selected:
        parser.error('MCP_CONFIG 未填写')
    config = (env_file.parent / selected).resolve()
    if args.output_dir:
        output = args.output_dir.resolve()
        if output.exists() and (not output.is_dir() or any(output.iterdir())):
            parser.error('报告目录非空，请指定新的目录')
        output.mkdir(parents=True, exist_ok=True)
    else:
        parent = ROOT / '.probe'
        parent.mkdir(exist_ok=True)
        output = Path(tempfile.mkdtemp(prefix=datetime.now().strftime('%Y%m%d-%H%M%S-'), dir=parent))
    print(f'报告目录：{output}', flush=True)
    print('仅离线检查，不发送请求。' if args.offline else '将发送真实请求；每个配置工具使用一份 cURL 样例。', flush=True)
    try:
        status = await probe(config, env_file, args.curls.resolve(), output, env, offline=args.offline)
    except (ValueError, OSError, KeyError) as exc:
        # Persist a configuration failure too, rather than claiming the tools were checked.
        save_report({'config': str(config), 'tools': [], 'startup_error': type(exc).__name__}, output, ())
        print(f'配置加载失败：{type(exc).__name__}；请先运行 server.py --check。', file=sys.stderr)
        return 2
    print(f'完成：{output / "report.md"}\n详细数据：{output / "report.json"}', flush=True)
    print('离线检查完成；尚未验证运行时鉴权和业务结果。' if args.offline else
          '退出码 0 只表示未发现调用失败或已识别的业务错误；业务结果仍需查看报告。')
    return status
