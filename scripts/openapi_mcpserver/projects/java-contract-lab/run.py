"""Build real Java servers, generate untouched MCP drafts, and compare HTTP/MCP behavior.

All requests are synthetic and restricted to two loopback services owned by this run.
Run with openapi_mcpserver's Python environment; requires JDK 17 and Maven.
"""
import argparse
import asyncio
import copy
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from jsonschema import Draft202012Validator

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from curl_mcp.probe import observations
from curl_mcp.contract import read_contract

SAMPLE = {"agentNo": "synthetic-agent", "page": 1, "conditions": [{"sex": "MALE"}]}
SCENARIOS = [
    ("spring_dto", "spring", "/typed/query", True),
    ("spring_map", "spring", "/map/query", False),
    ("spring_documented_map", "spring", "/documented-map/query", True),
    ("quarkus_dto", "quarkus", "/typed/query", True),
]


def http(url, body=None, token="java-lab-token"):
    headers = {"Authorization": "Bearer " + token}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers)
    try:
        response = urlopen(request, timeout=10)
    except HTTPError as exc:
        response = exc
    with response:
        raw = response.read().decode("utf-8")
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw
        return response.status, data


def command(args, log, *, env=None, cwd=ROOT, timeout=600):
    with log.open("w", encoding="utf-8") as stream:
        subprocess.run([str(a) for a in args], cwd=cwd, env=env, stdout=stream,
                       stderr=subprocess.STDOUT, check=True, timeout=timeout)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def inspect_untyped_map(base, path, folder, source):
    """Keep the rejected-generation counterexample measurable against real HTTP."""
    contract = read_contract(source)
    schema = contract['paths'][path]['post']['requestBody']['content']['application/json']['schema']
    result = {'name': 'spring_map', 'generation': 'blocked: undeclared request fields',
              'cases': [], 'issues': []}
    for name, body in {'valid_sample': SAMPLE, **variants()}.items():
        status, response = http(base + path, body)
        accepted = Draft202012Validator(schema).is_valid(body)
        failed = status >= 400 or observations(response)[0] == '疑似业务失败'
        if name == 'valid_sample':
            assert not failed and response['received'] == SAMPLE
        if accepted and failed:
            result['issues'].append(name)
        result['cases'].append({'case': name, 'arguments': body, 'schema_accepts': accepted,
                                'http_status': status, 'http_response': response, 'mcp': 'not generated'})
    write_json(folder / 'comparison.json', result)
    return result


def variants():
    cases = {}
    for field in ("page", "conditions"):
        body = copy.deepcopy(SAMPLE)
        del body[field]
        cases["missing_" + field] = body
    for name, field, value in [
        ("page_string", "page", "1"), ("page_zero", "page", 0),
        ("page_above_max", "page", 101), ("page_null", "page", None),
        ("empty_conditions", "conditions", []), ("missing_nested_sex", "conditions", [{}]),
        ("unknown_enum", "conditions", [{"sex": "UNKNOWN"}]),
        ("null_item", "conditions", [None]),
        ("unmapped_extra_field", "unexpected", "must-not-disappear"),
    ]:
        body = copy.deepcopy(SAMPLE)
        body[field] = value
        cases[name] = body
    return cases


async def exercise(name, base, path, bind_identity, folder):
    config = folder / "draft" / "config.draft.yaml"
    env_file = folder / ".env"
    transport = StdioTransport(command=sys.executable,
        args=["-X", "utf8", str(ROOT / "server.py"), "--env-file", str(env_file), "--config", str(config)],
        cwd=str(ROOT), env={**os.environ, "MCP_CLIENT_CONFIG_DIR": str(folder / "client"),
                           "LAB_AGENT": "synthetic-agent", "MCP_TRANSPORT": "stdio"},
        log_file=folder / "mcp.stderr.log")
    result = {"name": name, "cases": [], "issues": []}
    async with Client(transport, init_timeout=30) as client:
        tools = await client.list_tools()
        assert len(tools) == 1 and tools[0].name == "query"
        schema = tools[0].input_schema
        generated = json.loads((folder / 'draft' / 'openapi.draft.json').read_text(encoding='utf-8'))
        assert schema == generated['paths'][path]['post']['requestBody']['content']['application/json']['schema'], 'Advertised schema differs from generated contract'
        write_json(folder / "advertised-schema.json", schema)
        result["advertised_schema"] = schema
        if bind_identity:
            assert "agentNo" not in schema.get("properties", {}), "Identity leaked into tool arguments"
        cases = {"valid_sample": SAMPLE, **variants()}
        for case, body in cases.items():
            status, direct = http(base + path, body)
            arguments = copy.deepcopy(body)
            if bind_identity:
                arguments.pop("agentNo")
            valid_schema = Draft202012Validator(schema).is_valid(arguments)
            _, before = http(base + "/metrics")
            reply = await client.call_tool("query", arguments, raise_on_error=False, timeout=20)
            _, after = http(base + "/metrics")
            mcp_failure = reply.is_error or observations(reply.data)[0] == "疑似业务失败"
            upstream_failure = status >= 400 or observations(direct)[0] == "疑似业务失败"
            row = {"case": case, "arguments": arguments, "schema_accepts": valid_schema,
                   "http_status": status, "http_response": direct,
                   "mcp_is_error": reply.is_error, "mcp_response": reply.data,
                   "mcp_auth_calls": after["authCalls"] - before["authCalls"],
                   "mcp_handler_calls": after["calls"] - before["calls"]}
            if case == "valid_sample":
                assert not mcp_failure and not upstream_failure, f"{name}: valid sample failed"
                assert reply.data["received"] == SAMPLE == direct["received"], "Request parity failed"
                assert row["mcp_auth_calls"] == 1, "Auth cURL was not called exactly once"
            elif valid_schema and upstream_failure:
                row["finding"] = "contract_gap: schema accepts, upstream rejects"
                result["issues"].append(case)
                assert mcp_failure, "MCP silently changed a rejected request into success"
            elif not valid_schema:
                assert reply.is_error, "MCP accepted an input rejected by its advertised schema"
                assert row["mcp_auth_calls"] == 0, "Invalid tool arguments reached auth upstream"
                row["finding"] = "blocked_before_auth_and_business"
            else:
                assert not mcp_failure and not upstream_failure, 'Schema permits input but MCP rejects it'
                row["finding"] = "accepted_by_both"
            result["cases"].append(row)
            write_json(folder / "comparison.json", result)
        status, _ = http(base + path, SAMPLE, token="wrong-token")
        assert status == 401, "Synthetic upstream does not enforce authentication"
    return result


def save_summary(output, results):
    write_json(output / "summary.json", results)
    lines = ["# Java → OpenAPI → MCP 实测", "", "全部为本机真实 Java HTTP 服务、真实 stdio MCP；数据与鉴权凭据均为合成样例。",
             "生成的 draft 未人工修改。contract_gap 表示已发现问题，不代表该接口可直接发布。", "",
             "| 场景 | 正常样例 | MCP 调用数 | Schema 放过但上游拒绝 |", "|---|---|---|---|"]
    for result in results:
        blocked = 'generation' in result
        lines.append(f"| {result['name']} | {'HTTP 正常，MCP 生成被阻断' if blocked else '请求与响应回显一致'} | {0 if blocked else len(result['cases'])} | {', '.join(result['issues']) or '无'} |")
    lines += ["", "各目录的 comparison.json 保留逐例参数、HTTP 返回、MCP 返回及鉴权/业务调用次数；",
              "probe/report.md 是现有通用 probe 的正常样例报告。上游兼容数字字符串不等于工具 Schema 应放宽。",
              "Map 的契约缺口是预期反例，脚本发现它后正常结束；不可将退出码 0 理解为所有场景可以上线。"]
    (output / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--java-home", type=Path, help="JDK 17+ root (sets JAVA_HOME only for child processes)")
    parser.add_argument("--mvn", default=shutil.which("mvn") or shutil.which("mvn.cmd") or "mvn")
    parser.add_argument("--skip-build", action="store_true", help="Use jars already built from these sources")
    parser.add_argument("--output-dir", type=Path, required=True, help="New output directory; never overwrite evidence")
    args = parser.parse_args()
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=False)
    env = os.environ.copy()
    if args.java_home:
        env["JAVA_HOME"] = str(args.java_home)
        env["PATH"] = str(args.java_home / "bin") + os.pathsep + env.get("PATH", "")
    java = shutil.which("java", path=env.get("PATH"))
    if not java:
        raise RuntimeError("Java not found")
    command([java, "-version"], output / "java-version.log", env=env)
    command([args.mvn, "-version"], output / "maven-version.log", env=env)
    servers = {}
    handles = []
    results = []
    try:
        for app, port, endpoint, jar in [
            ("spring", 18181, "/v3/api-docs", "target/spring-contract-lab-1.0.0.jar"),
            ("quarkus", 18182, "/q/openapi?format=json", "target/quarkus-app/quarkus-run.jar"),
        ]:
            if not args.skip_build:
                print(f"Building {app} …", flush=True)
                command([args.mvn, "-B", "-ntp", f"-Dmaven.repo.local={HERE / '.m2'}", "package"],
                        output / f"{app}-build.log", env=env, cwd=HERE / app)
            # Refuse to accidentally exercise a service left running by somebody else.
            import socket
            with socket.socket() as check:
                check.bind(("127.0.0.1", port))
            log = (output / f"{app}-service.log").open("w", encoding="utf-8")
            handles.append(log)
            proc = subprocess.Popen([java, "-jar", str(HERE / app / jar)], env=env, cwd=HERE / app,
                                    stdout=log, stderr=subprocess.STDOUT)
            base = f"http://127.0.0.1:{port}"
            servers[app] = (proc, base, endpoint)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"{app} exited; see {log.name}")
                try:
                    status, spec = http(base + endpoint)
                    if status == 200:
                        write_json(output / f"{app}.openapi.json", spec)
                        break
                except (URLError, OSError):
                    pass
                time.sleep(0.25)
            else:
                raise RuntimeError(f"{app} startup timed out")
        for name, app, path, bind_identity in SCENARIOS:
            print(f"Generating and probing {name} …", flush=True)
            folder = output / name
            curls = folder / "curls"
            auth = folder / "auth_curls"
            curls.mkdir(parents=True)
            auth.mkdir()
            base = servers[app][1]
            body = copy.deepcopy(SAMPLE)
            if bind_identity:
                body["agentNo"] = "${env.LAB_AGENT}"
            (curls / "query.txt").write_text(f"curl '{base}{path}' -H 'Authorization: Bearer ${{token}}' --json " +
                                             shlex.quote(json.dumps(body)) + "\n", encoding="utf-8")
            (auth / "query.txt").write_text(f"curl '{base}/token' --json '{{\"client_id\":\"local-client\"}}'\n", encoding="utf-8")
            source = output / f"{app}.openapi.json"
            try:
                command([sys.executable, ROOT / "generate_openapi.py", curls, "--source-openapi", source,
                         "--token-path", "/data/access_token", "--output-dir", folder / "draft"], folder / "generate.log")
            except subprocess.CalledProcessError:
                if name != 'spring_map' or 'does not declare cURL body fields' not in (folder / 'generate.log').read_text():
                    raise
                assert not (folder / 'draft').exists(), 'Failed generation wrote a draft'
                results.append(inspect_untyped_map(base, path, folder, source))
                save_summary(output, results)
                continue
            assert name != 'spring_map', 'Undocumented Map must be blocked before publishing'
            (folder / ".env").write_text("MCP_CONFIG=draft/config.draft.yaml\nMCP_CLIENT_CONFIG_DIR=client\n"
                                         "MCP_TRANSPORT=stdio\nLAB_AGENT=synthetic-agent\n", encoding="utf-8")
            command([sys.executable, ROOT / "probe.py", "--curls", curls, "--env-file", folder / ".env",
                     "--output-dir", folder / "probe"], folder / "probe.log")
            result = asyncio.run(exercise(name, base, path, bind_identity, folder))
            results.append(result)
            save_summary(output, results)
        assert results[1]["issues"], "Map negative control did not detect any contract gaps"
        print(f"Done: {output / 'summary.md'}", flush=True)
    finally:
        for proc, _, _ in servers.values():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        for log in handles:
            log.close()


if __name__ == "__main__":
    main()
