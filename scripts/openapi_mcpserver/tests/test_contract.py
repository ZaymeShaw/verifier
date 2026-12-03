import json
import shlex

import httpx2 as httpx
import pytest
from fastmcp import Client
from jsonschema import Draft202012Validator

from curl_mcp.config import Settings
from curl_mcp.contract import read_contract
from curl_mcp.generate import generate_project
from curl_mcp.http import request_json, UpstreamFailure
from curl_mcp.probe import observations
from curl_mcp.runtime import Runtime


def inputs(tmp_path, body=None):
    curls = tmp_path / 'curls'
    curls.mkdir()
    body = body or {'identity': '${env.USER_ID}', 'criteria': {'kind': 'male'}, 'page': 1}
    (curls / 'query.txt').write_text("curl https://example.invalid/query -H 'Authorization: Bearer ${env.KEY}' --json " + shlex.quote(json.dumps(body)))
    contract = {'openapi': '3.1.0', 'paths': {'/query': {'post': {
        'summary': 'Search', 'requestBody': {'content': {'application/json': {'schema': {'$ref': '#/components/schemas/Request'}}}}
    }}}, 'components': {'schemas': {'Request': {
        'type': 'object', 'additionalProperties': False, 'required': ['identity', 'criteria'],
        'properties': {'identity': {'type': 'string'}, 'page': {'type': 'integer', 'minimum': 1, 'default': 1},
                       'criteria': {'type': 'object', 'required': ['kind'],
                                    'properties': {'kind': {'type': 'string', 'enum': ['male', 'female']}}}}
    }}}}
    source = tmp_path / 'upstream.json'
    source.write_text(json.dumps(contract))
    return curls, source


async def test_source_contract_survives_build_and_mcp_request(tmp_path):
    curls, source = inputs(tmp_path)
    # Old files must never participate in generation.
    (tmp_path / 'config.local.yaml').write_text('invalid: stale deployment')
    spec, config = generate_project(curls, source_openapi=source, no_auth_curl=True, timeout_seconds=70)
    op = spec['paths']['/query']['post']
    schema = op['requestBody']['content']['application/json']['schema']
    assert op['summary'] == 'Search'
    assert schema['required'] == ['criteria']
    assert 'identity' not in schema['properties']
    assert not Draft202012Validator(schema).is_valid({'criteria': {}})
    assert not Draft202012Validator(schema).is_valid({'criteria': {'kind': 'unknown'}})
    assert config['operations']['query']['auth'] is None
    sent = []

    async def upstream(request):
        sent.append((json.loads(request.content), request.headers['Authorization']))
        return httpx.Response(200, json={'ok': True})

    runtime = Runtime(Settings.model_validate(config), spec, httpx.MockTransport(upstream), env={'USER_ID': 'test-user', 'KEY': 'test-key'})
    try:
        async with Client(runtime.server) as client:
            tools = await client.list_tools()
            assert tools[0].input_schema == schema
            extra = await client.call_tool('query', {'criteria': {'kind': 'male'}, 'unexpected': 1}, raise_on_error=False)
            assert extra.is_error and not sent
            failed = await client.call_tool('query', {'criteria': {}}, raise_on_error=False)
            assert failed.is_error and not sent
            result = await client.call_tool('query', {'criteria': {'kind': 'male'}})
            assert not result.is_error
        assert sent == [({'identity': 'test-user', 'criteria': {'kind': 'male'}, 'page': 1}, 'Bearer test-key')]
    finally:
        await runtime.aclose()


@pytest.mark.parametrize('body, rule', [
    ({'identity': '${env.USER_ID}', 'criteria': {}}, 'required'),
    ({'identity': '${env.USER_ID}', 'criteria': {'kind': 'unknown'}}, 'enum'),
    ({'identity': '${env.USER_ID}', 'criteria': {'kind': 'male'}, 'page': '1'}, 'type'),
])
def test_invalid_source_sample_is_rejected(tmp_path, body, rule):
    curls, source = inputs(tmp_path, body)
    with pytest.raises(ValueError, match=rule):
        generate_project(curls, source_openapi=source, no_auth_curl=True)


def test_no_auth_exchange_does_not_swallow_token_reference(tmp_path):
    curls, source = inputs(tmp_path, {'identity': '${token}', 'criteria': {'kind': 'male'}})
    with pytest.raises(ValueError, match='requires a matching auth'):
        generate_project(curls, no_auth_curl=True)


def test_free_form_map_cannot_silently_drop_sample_arguments(tmp_path):
    curls, source = inputs(tmp_path, {'page': 1, 'conditions': [{'kind': 'male'}]})
    doc = json.loads(source.read_text())
    doc['components']['schemas']['Request'] = {'type': 'object', 'additionalProperties': {}}
    source.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match='does not declare cURL body fields: conditions, page'):
        generate_project(curls, source_openapi=source, no_auth_curl=True)


def test_tool_rejects_unmapped_root_fields_without_rewriting_upstream_contract(tmp_path):
    curls, source = inputs(tmp_path)
    doc = json.loads(source.read_text())
    doc['components']['schemas']['Request']['additionalProperties'] = True
    source.write_text(json.dumps(doc))
    spec, _ = generate_project(curls, source_openapi=source, no_auth_curl=True)
    operation = spec['paths']['/query']['post']
    schema = operation['requestBody']['content']['application/json']['schema']
    assert not Draft202012Validator(schema).is_valid({'criteria': {'kind': 'male'}, 'unknown': 1})
    assert operation['x-upstream-request-schema']['additionalProperties'] is True


async def test_sse_uses_standard_decoder_and_retains_business_errors():
    content = 'event: chunk\r\ndata: {"text":"你好"}\r\n\r\nevent: error\ndata: {"code":-1}\n\n'
    async def upstream(request):
        return httpx.Response(200, headers={'content-type': 'text/event-stream; charset=utf-8'}, content=content.encode())
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        result = await request_json(client, 'POST', 'http://example.invalid', allow_sse=True)
        assert result['events'][0]['data'] == {'text': '你好'}
        assert observations(result)[0] == '疑似业务失败'
        # Auth still requires a JSON token document.
        with pytest.raises(UpstreamFailure, match='invalid_json_response'):
            await request_json(client, 'POST', 'http://example.invalid')


@pytest.mark.parametrize('reference', ['https://example.invalid/schema', '#/components/schemas/Request'])
def test_source_references_do_not_fetch_or_recurse_forever(tmp_path, reference):
    curls, source = inputs(tmp_path)
    doc = json.loads(source.read_text())
    doc['components']['schemas']['Request'] = {'$ref': reference}
    source.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match='Cannot inline'):
        read_contract(source)


async def test_injected_env_type_is_checked_again_before_http(tmp_path):
    curls, source = inputs(tmp_path)
    doc = json.loads(source.read_text())
    doc['components']['schemas']['Request']['properties']['identity'] = {'type': 'integer'}
    source.write_text(json.dumps(doc))
    spec, config = generate_project(curls, source_openapi=source, no_auth_curl=True)
    calls = []
    async def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={'ok': True})
    runtime = Runtime(Settings.model_validate(config), spec, httpx.MockTransport(upstream), env={'USER_ID': '123', 'KEY': 'test-key'})
    try:
        async with Client(runtime.server) as client:
            result = await client.call_tool('query', {'criteria': {'kind': 'male'}}, raise_on_error=False)
            assert result.is_error
            assert not calls
    finally:
        await runtime.aclose()
