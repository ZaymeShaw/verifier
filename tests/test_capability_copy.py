"""Scene copying uses the real save API and isolated user data; no model calls."""
import copy
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from impl.core import capability_store, materials_store, pipeline
from impl.server import service
from impl.server.app import create_app

PROJECT = "llm_probe_loop"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def scene_app(tmp_path, monkeypatch):
    monkeypatch.delenv("VERIFIER_INSTANCE_ID", raising=False)
    root = tmp_path / "impl"
    monkeypatch.setattr(capability_store, "ROOT", root)
    monkeypatch.setattr(materials_store, "ROOT", root)
    monkeypatch.setattr(pipeline, "IMPL_ROOT", root)
    package = root / "projects" / PROJECT
    package.mkdir(parents=True)
    (package / "materials.yaml").write_text("stores: [capability_map]\n", encoding="utf-8")
    monkeypatch.setattr(service, "projects", lambda: {"projects": [PROJECT]})
    materials_store.save_material(PROJECT, "guide", content="Shared source", title="Guide")
    registry = capability_store.store_path(PROJECT).with_name("knowledge_sources.json")
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"trace-demo": {"type": "agno", "config": {
        "base_url": "http://127.0.0.1:7777", "timeout_seconds": 15,
    }}}), encoding="utf-8")
    source = {
        "capability": "Answer questions using {material://llm_probe_loop/guide}",
        "criterion": "  Preserve requirement text.\n",
        "description": "Background", "downstream": ["consumer"],
        "service": {"url": "http://127.0.0.1:18000/answer", "method": "POST",
                    "timeout_seconds": 90, "headers": {"Authorization": "${BIZ_TOKEN}"},
                    "response_mode": "sse_last_frame", "start_hint": "start target"},
        "mock_body": {"query": "{query}", "null_value": None, "empty_list": [], "empty_object": {},
                      "raw_text": "user-defined business key", "nested": [{"nothing": None}]},
        "business_failure": {"http_status": [503], "body": {"pointer": "/code", "values": ["ERR"]}},
        "business_trace": {"source": "trace-demo", "bindings": {
            "session_id": {"source": "request", "pointer": "/body/session_id"},
            "user_id": {"source": "request", "pointer": "/body/user_id"},
            "business_trace_id": {"source": "response", "pointer": "/trace_id"},
        }},
        "axes": [{"type": "expectations", "enabled": True, "description": ""},
                 {"type": "blocking", "enabled": True, "description": ""},
                 {"type": "fulfillment", "enabled": True, "description": "Check delivery"},
                 {"type": "carryability", "enabled": False, "description": "Keep disabled note"}],
    }
    saved = service.save_capability({"project": PROJECT, "name": "source", "entry": source, "create_only": True})
    app = create_app()
    return app, saved["entry"]


@pytest.fixture
def scene_cases(scene_app):
    request = {"capability_ref": "source", "method": "POST", "url": "http://127.0.0.1:18000/explicit",
               "headers": {"X-Case": "keep"}, "capability": "explicit capability",
               "body": {"query": "source", "capability_ref": "business-data", "empty": None},
               "business_trace_association": {"headers": {"traceparent": "old-run"}}}
    base = {"id": "original", "project_id": PROJECT, "scenario": "source", "live_request": request,
            "intent": {"scenario": "source", "query": "source", "user_context": {"name": "source"}},
            "output": {"answer": "old result"}, "reference": {"answer": "provided reference"}}
    multiturn = copy.deepcopy(base)
    multiturn["id"] = "multi"
    multiturn["seed"] = {"level": "transcript", "mode": "replay", "prefix_mode": "context",
                         "prefix": [{"role": "assistant", "content": "history input"},
                                    {"role": "user", "request": copy.deepcopy(request)}],
                         "turns": [{"turn_index": 1, "request": copy.deepcopy(request),
                                    "message": {"type": "request", "payload": copy.deepcopy(request)},
                                    "extracted_output": {"answer": "old"}, "assistant": "old",
                                    "error": "old error", "status": "done"},
                                   {"turn_index": 2, "message": {"type": "text", "text": "source"},
                                    "request": copy.deepcopy(request), "extracted_output": {"answer": "old"}}]}
    replay = {**copy.deepcopy(base), "id": "from-trace", "live_request": {
        "capability_ref": "source", "from_trace": {"trace_id": "recorded-input"}}}
    unrelated = {**copy.deepcopy(base), "id": "other", "live_request": {"capability_ref": "other", "body": {"q": "x"}}}
    # A misleading display label must not select an unrelated scene's request.
    cases = [base, multiturn, replay, unrelated]
    path = capability_store.store_path(PROJECT).with_name("mock_cases.json")
    path.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
    return cases


def test_copy_associated_mock_cases_and_dataset_loading(scene_app, scene_cases):
    app, source = scene_app
    path = capability_store.store_path(PROJECT).with_name("mock_cases.json")
    with TestClient(app) as client:
        body = {"project": PROJECT, "name": "variant", "entry": source, "create_only": True,
                "copy_cases_from": "source"}
        response = client.post("/api/capability/save", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["copied_case_count"] == 3
        all_cases = json.loads(path.read_text())
        assert all_cases[:4] == scene_cases
        copied = all_cases[4:]
        assert len({c["id"] for c in all_cases}) == 7
        for old, new in zip(scene_cases, copied):
            assert new["scenario"] == new["intent"]["scenario"] == "variant"
            assert new["live_request"]["capability_ref"] == "variant"
            assert new["output"] is None and new["reference"] == old["reference"]
            assert "business_trace_association" not in new["live_request"]
        assert copied[0]["live_request"]["body"] == scene_cases[0]["live_request"]["body"]
        for key in ("url", "headers", "method", "capability"):
            assert copied[0]["live_request"][key] == scene_cases[0]["live_request"][key]
        for turn in copied[1]["seed"]["turns"]:
            assert turn["request"]["capability_ref"] == "variant"
            assert not {"extracted_output", "assistant", "status", "error"}.intersection(turn)
        assert copied[1]["seed"]["turns"][0]["message"]["payload"]["capability_ref"] == "variant"
        assert copied[1]["seed"]["turns"][1]["message"]["text"] == "source"
        assert copied[1]["seed"]["prefix"][0] == scene_cases[1]["seed"]["prefix"][0]
        assert copied[1]["seed"]["prefix"][1]["request"]["capability_ref"] == "variant"
        assert copied[2]["live_request"]["from_trace"] == {"trace_id": "recorded-input"}
        datasets = client.post("/api/mock_datasets", json={"project": PROJECT, "count": 500}).json()["datasets"]
        dataset = next(d for d in datasets if d["dimension_type"] == "variant")
        assert len(dataset["cases"]) == 3
        assert all(c["output"] is None for c in dataset["cases"])
        before = path.read_bytes()
        assert client.post("/api/capability/save", json=body).status_code == 409
        assert path.read_bytes() == before


def test_copy_cases_is_opt_in_and_empty_matches_are_reported(scene_app, scene_cases):
    _, source = scene_app
    path = capability_store.store_path(PROJECT).with_name("mock_cases.json")
    before = path.read_bytes()
    saved = service.save_capability({"project": PROJECT, "name": "without-cases", "entry": source, "create_only": True})
    assert saved["copied_case_count"] == 0 and path.read_bytes() == before
    saved = service.save_capability({"project": PROJECT, "name": "empty-copy", "entry": source,
                                    "create_only": True, "copy_cases_from": "without-cases"})
    assert saved["copied_case_count"] == 0 and path.read_bytes() == before
    for extra in ({"create_only": False, "copy_cases_from": "source"},
                  {"create_only": True, "copy_cases_from": "missing"}):
        with pytest.raises(ValueError):
            service.save_capability({"project": PROJECT, "name": "invalid", "entry": source, **extra})
        assert "invalid" not in capability_store.load_capability_map(PROJECT)
        assert path.read_bytes() == before


def test_case_write_failure_rolls_back_new_scene(scene_app, scene_cases, monkeypatch):
    _, source = scene_app
    before = capability_store.load_capability_map(PROJECT)
    path = capability_store.store_path(PROJECT).with_name("mock_cases.json")
    raw = path.read_bytes()
    write = capability_store.write_active_artifact

    def fail_cases(family, *args, **kwargs):
        if family == "project_mock_cases":
            raise OSError("disk write failed")
        return write(family, *args, **kwargs)

    monkeypatch.setattr(capability_store, "write_active_artifact", fail_cases)
    with pytest.raises(OSError, match="disk write failed"):
        service.save_capability({"project": PROJECT, "name": "failed-copy", "entry": source,
                                 "create_only": True, "copy_cases_from": "source"})
    assert capability_store.load_capability_map(PROJECT) == before
    assert path.read_bytes() == raw


def test_concurrent_scene_copies_preserve_all_fixed_cases(scene_app, scene_cases):
    _, source = scene_app
    gate = threading.Barrier(2)

    def create(name):
        gate.wait(timeout=10)
        return service.save_capability({"project": PROJECT, "name": name, "entry": source,
                                        "create_only": True, "copy_cases_from": "source"})

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(create, ["copy-a", "copy-b"]))
    assert [r["copied_case_count"] for r in results] == [3, 3]
    cases = json.loads(capability_store.store_path(PROJECT).with_name("mock_cases.json").read_text())
    assert cases[:4] == scene_cases and len(cases) == 10
    assert len({c["id"] for c in cases}) == 10


def test_copy_api_roundtrip_and_duplicate_rejection(scene_app):
    app, source = scene_app
    with TestClient(app) as client:
        listed = client.post("/api/capabilities", json={"project": PROJECT}).json()
        assert listed["capabilities"]["source"] == source
        overview = client.post("/api/materials", json={"project": PROJECT}).json()
        section = next(s for s in overview["sections"] if s["kind"] == "capability_map")
        assert section["capabilities"]["source"] == source
        entry = copy.deepcopy(source)
        entry["service"]["url"] = "http://127.0.0.1:18001/variant"
        payload = {"project": PROJECT, "name": "source-copy", "entry": entry, "create_only": True}
        response = client.post("/api/capability/save", json=payload)
        assert response.status_code == 200, response.text
        assert response.json()["entry"] == entry
        before = capability_store.store_path(PROJECT).read_bytes()
        for name in ("source", "source-copy"):
            response = client.post("/api/capability/save", json={**payload, "name": name})
            assert response.status_code == 409
            assert "已存在" in response.json()["error"]
            assert capability_store.store_path(PROJECT).read_bytes() == before
        payload["create_only"] = False
        payload["entry"]["capability"] = "Edited copy"
        assert client.post("/api/capability/save", json=payload).status_code == 200
        stored = capability_store.load_capability_map(PROJECT)
        assert stored["source"] == source
        assert stored["source-copy"]["capability"] == "Edited copy"
        assert stored["source-copy"]["mock_body"] == source["mock_body"]
        invalid = {**payload, "name": "invalid-copy", "create_only": True, "entry": {**source, "boundary": "obsolete"}}
        assert client.post("/api/capability/save", json=invalid).status_code != 200
        assert "invalid-copy" not in capability_store.load_capability_map(PROJECT)


def test_concurrent_creates_do_not_overwrite_or_lose_scenes(scene_app):
    _, source = scene_app
    gate = threading.Barrier(4)

    def create(name):
        gate.wait(timeout=10)
        try:
            capability_store.save_capability(PROJECT, name, source, create_only=True)
            return "created"
        except capability_store.CapabilityExists:
            return "conflict"

    with ThreadPoolExecutor(max_workers=4) as executor:
        outcomes = list(executor.map(create, ["same", "same", "variant-a", "variant-b"]))
    assert outcomes.count("created") == 3 and outcomes.count("conflict") == 1
    assert set(capability_store.load_capability_map(PROJECT)) == {"source", "same", "variant-a", "variant-b"}


def test_scene_copy_browser(scene_app, scene_cases, tmp_path):
    cli = shutil.which("playwright-cli")
    if not cli:
        pytest.skip("requires playwright-cli")
    module = Path(cli).resolve().parent / "node_modules" / "playwright"
    if not module.exists():
        pytest.skip("requires Playwright library")
    app, source = scene_app
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(.02)
        assert server.started
        result = subprocess.run(["node", str(ROOT / "tests" / "capability_copy_browser.js")],
            env={**os.environ, "PLAYWRIGHT_MODULE": str(module),
                 "SCENE_TEST_URL": f"http://127.0.0.1:{sock.getsockname()[1]}",
                 "SCENE_SCREENSHOT": str(tmp_path / "copy-scene.png")},
            capture_output=True, text=True, timeout=300)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "scene-copy: passed" in result.stdout
        assert capability_store.load_capability_map(PROJECT)["source"] == source
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()
