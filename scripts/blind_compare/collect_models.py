"""多模型真实交付顺序采集器（内置 OpenAI 兼容本机模型覆写中继 + 业务服务启停与健康探针）。

架构：
1. 本机启动轻量 OpenAI 兼容 HTTP 中继（127.0.0.1:<relay_port>），支持动态切换上游目标模型，
   自动关闭 enable_thinking（对齐线上保险网关配置），并逐次记录真实请求/响应模型审计日志（gateway_audit.jsonl）；
2. 启动隔离端口的业务服务（或复用已就绪服务），通过真实工具链探针（核对「何承琪」且无降级词）后开始采集；
3. 按模型顺序逐题请求 /v1/chat，分别落盘：
   - raw/<safe_model>.json：完整原始响应、耗时、网关调用审计计数（供工程排障）；
   - clean/<safe_model>.json：剥离 trace_id / session_id / 耗时后的纯业务交付包（供 pack 盲化打包）。
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib import request as urlrequest
from urllib.parse import urlsplit

from .pack_unblind import sanitize_delivery_payload

DEGRADED_MARKERS = (
    "本次工具调用失败",
    "未检索到符合条件的保单",
    "暂不支持自动检索",
    "查询服务暂时异常",
    "未命中任何保单记录",
    "Step agent failed but skipped",
    "服务繁忙",
)


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("_") or "model"


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        out[k.strip()] = val
    return out


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _post_local_json(url: str, payload: Mapping[str, Any], *, headers: Optional[Mapping[str, str]] = None, timeout: float = 240.0) -> tuple[int, str]:
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update({str(k): str(v) for k, v in headers.items()})
    req = urlrequest.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=hdrs,
        method="POST",
    )
    with opener.open(req, timeout=timeout) as resp:
        return int(resp.status), resp.read().decode("utf-8")


class _RelayState:
    def __init__(self, upstream_base: str, bearer_tok: str, audit_path: Path) -> None:
        self.upstream_base = upstream_base.rstrip("/")
        self.bearer_tok = bearer_tok
        self.audit_path = audit_path
        self.lock = threading.Lock()
        self.active_model: str = ""
        self.active_case_id: str = ""
        self.call_seq: int = 0

    def set_context(self, model: str, case_id: str = "") -> int:
        with self.lock:
            self.active_model = model
            self.active_case_id = case_id
            return self.call_seq

    def record_audit(self, entry: Mapping[str, Any]) -> None:
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self.lock:
            self.call_seq += 1
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open("a", encoding="utf-8") as f:
                f.write(line)


def _make_relay_handler(state: _RelayState):
    parsed_up = urlsplit(state.upstream_base)
    up_scheme = parsed_up.scheme.lower()
    up_host = parsed_up.hostname or ""
    up_port = parsed_up.port or (443 if up_scheme == "https" else 80)
    up_prefix = parsed_up.path.rstrip("/")

    class RelayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return  # 保持控制台安静，详情全量进 gateway_audit.jsonl

        def do_GET(self) -> None:
            if self.path.rstrip("/") in ("/health", "/v1/models"):
                body = json.dumps({"status": "ok", "active_model": state.active_model}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

        def do_POST(self) -> None:
            t0 = time.monotonic()
            length = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body_obj = json.loads(raw_body.decode("utf-8"))
            except ValueError:
                self.send_error(400, "Invalid JSON")
                return

            with state.lock:
                target_model = state.active_model
                case_id = state.active_case_id

            requested_model = str(body_obj.get("model") or "")
            if target_model:
                body_obj["model"] = target_model
            body_obj["enable_thinking"] = False
            body_obj.pop("thinking_budget", None)
            is_stream = bool(body_obj.get("stream"))

            # 提取相对于 /v1 的后缀路径（如 /chat/completions）
            rel_path = self.path
            if rel_path.startswith("/v1/"):
                rel_path = rel_path[3:]
            target_path = f"{up_prefix}{rel_path}"
            out_bytes = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")

            up_headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {state.bearer_tok}",
                "Accept": "text/event-stream" if is_stream else "application/json",
                "Connection": "close",
            }
            ssl_ctx = ssl.create_default_context()
            conn: http.client.HTTPConnection
            if up_scheme == "https":
                conn = http.client.HTTPSConnection(up_host, up_port, timeout=180, context=ssl_ctx)
            else:
                conn = http.client.HTTPConnection(up_host, up_port, timeout=180)

            response_model = ""
            status_code = 502
            err_preview = ""
            try:
                conn.request("POST", target_path, body=out_bytes, headers=up_headers)
                up_resp = conn.getresponse()
                status_code = int(up_resp.status)

                if is_stream and status_code == 200:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while True:
                        line = up_resp.readline()
                        if not line:
                            break
                        if not response_model and line.startswith(b"data:"):
                            chunk_txt = line[5:].strip()
                            if chunk_txt and chunk_txt != b"[DONE]":
                                try:
                                    c_obj = json.loads(chunk_txt.decode("utf-8", errors="ignore"))
                                    response_model = str(c_obj.get("model") or "")
                                except ValueError:
                                    pass
                        self.wfile.write(line)
                        self.wfile.flush()
                    self.close_connection = True
                else:
                    resp_bytes = up_resp.read()
                    if status_code == 200:
                        try:
                            r_obj = json.loads(resp_bytes.decode("utf-8", errors="ignore"))
                            response_model = str(r_obj.get("model") or "")
                        except ValueError:
                            pass
                    else:
                        err_preview = resp_bytes.decode("utf-8", errors="replace")[:300]
                    ctype = up_resp.getheader("Content-Type") or "application/json"
                    self.send_response(status_code)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(resp_bytes)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(resp_bytes)
                    self.close_connection = True
            except Exception as exc:
                err_preview = repr(exc)
                err_body = json.dumps({"error": {"message": err_preview}}).encode("utf-8")
                try:
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(err_body)
                    self.close_connection = True
                except Exception:
                    pass
            finally:
                conn.close()
                state.record_audit({
                    "ts": round(time.time(), 3),
                    "case_id": case_id,
                    "requested_model": requested_model,
                    "target_model": target_model,
                    "response_model": response_model,
                    "stream": is_stream,
                    "status_code": status_code,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    **({"error": err_preview} if err_preview else {}),
                })

    return RelayHandler


def _wait_ready_and_probe(chat_url: str, state: _RelayState, probe_model: str, timeout_s: float = 90.0) -> None:
    base = chat_url.rsplit("/v1/chat", 1)[0]
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))
    deadline = time.monotonic() + timeout_s
    ready_ok = False
    while time.monotonic() < deadline:
        try:
            with opener.open(f"{base}/ready", timeout=3.0) as r:
                if r.status == 200:
                    ready_ok = True
                    break
        except Exception:
            time.sleep(1.0)
    if not ready_ok:
        raise RuntimeError(f"业务服务在 {timeout_s}s 内未通过 /ready：{base}/ready")

    state.set_context(probe_model, "__readiness_probe__")
    last_probe_err = ""
    for attempt in range(1, 4):
        probe_body = {
            "session_id": f"probe-{uuid.uuid4().hex[:10]}",
            "user_id": "1050900009",
            "empno": "1050900009",
            "agentno": "1050900009",
            "stream": False,
            "messages": [{"role": "user", "content": "查一下伏云平名下有哪些保单？"}],
        }
        status, text = _post_local_json(chat_url, probe_body, timeout=90.0)
        bad = [m for m in DEGRADED_MARKERS if m in text]
        if status == 200 and "P260922000011415" in text and not bad:
            return
        last_probe_err = f"attempt={attempt} HTTP={status} degraded={bad} resp={text[:240]}"
        time.sleep(1.5)
    raise RuntimeError(f"业务服务真实工具链探针未命中 0922 批次保单 P260922000011415：{last_probe_err}")


def collect_multi_models(
    *,
    cases_path: Path,
    models: Sequence[str],
    out_dir: Path,
    upstream_env_file: Path,
    starter_script: Path,
    agent_python: Path,
    agent_root: Path,
    agent_port: int = 18068,
    timeout_s: float = 240.0,
) -> dict[str, Path]:
    """顺序采集所有模型在同一批 cases.json 上的真实交付，返回 {model: clean_json_path}。"""
    if len(models) < 2:
        raise ValueError("至少需要指定 2 个待对比模型")
    env_vars = _parse_env_file(upstream_env_file)
    upstream_base = env_vars.get("UPSTREAM_API_BASE") or ""
    bearer_tok = env_vars.get("UPSTREAM_API_KEY") or ""
    if not upstream_base or not bearer_tok:
        raise ValueError(f"{upstream_env_file} 缺少 UPSTREAM_API_BASE 或 UPSTREAM_API_KEY")

    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    if isinstance(cases, Mapping) and "cases" in cases:
        cases = cases["cases"]

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = out_dir / "raw"
    clean_dir = out_dir / "clean"
    raw_dir.mkdir(parents=True, exist_ok=True)
    clean_dir.mkdir(parents=True, exist_ok=True)
    audit_path = out_dir / "gateway_audit.jsonl"
    if audit_path.exists():
        audit_path.unlink()

    relay_port = _pick_free_port()
    state = _RelayState(upstream_base, bearer_tok, audit_path)
    state.set_context(models[0], "__startup__")
    relay_server = ThreadingHTTPServer(("127.0.0.1", relay_port), _make_relay_handler(state))
    relay_thread = threading.Thread(target=relay_server.serve_forever, daemon=True)
    relay_thread.start()

    log_path = (out_dir / f"agent-{agent_port}.log").resolve()
    db_path = (out_dir / "runtime-collect.db").resolve()
    child_env = dict(os.environ)
    child_env.update({
        "ENV_TYPE": "dev",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "no_proxy": "127.0.0.1,localhost,::1",
        "INSURANCE_UPSTREAM_ALIGN": "0",
        "IQA_EVAL_HEADER_PASSTHROUGH": "1",
        "INSURANCE_QA_ROOT": str(agent_root.resolve()),
        "INSURANCE_QA_PORT": str(agent_port),
        "INSURANCE_QA_DB": str(db_path),
        "INSURANCE_QA_MODEL_BASE_URL": f"http://127.0.0.1:{relay_port}/v1",
    })

    log_fh = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [str(agent_python), str(starter_script)],
        env=child_env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    chat_url = f"http://127.0.0.1:{agent_port}/v1/chat"
    clean_paths: dict[str, Path] = {}

    try:
        print(f"[collect] 中继端口 :{relay_port} -> {upstream_base}；正在等待业务服务 :{agent_port} 就绪...", flush=True)
        _wait_ready_and_probe(chat_url, state, models[0])
        print(f"[collect] 业务服务与真实工具探针已通过（何承琪核验成功）！开始采集 {len(models)} 个模型 × {len(cases)} 题...", flush=True)

        for model_name in models:
            safe_name = _safe_filename(model_name)
            raw_records: dict[str, Any] = {}
            clean_records: dict[str, Any] = {}
            print(f"\n=== 正在采集模型：{model_name} ===", flush=True)

            for idx, case in enumerate(cases, 1):
                cid = str(case.get("case_id") or case.get("id"))
                body = dict((case.get("live_request") or {}).get("body") or {})
                body["session_id"] = f"bc-{safe_name}-{cid}-{uuid.uuid4().hex[:8]}"
                body["trace_id"] = f"tr-{safe_name}-{cid}-{uuid.uuid4().hex[:8]}"
                body["stream"] = False

                last_err = ""
                resp_obj: Any = None
                elapsed_ms = 0.0
                calls_used = 0
                for attempt in range(1, 3):
                    seq_before = state.set_context(model_name, cid)
                    t0 = time.monotonic()
                    try:
                        status, resp_text = _post_local_json(chat_url, body, timeout=timeout_s)
                        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
                        with state.lock:
                            calls_used = state.call_seq - seq_before
                        if status != 200:
                            raise RuntimeError(f"HTTP {status}: {resp_text[:240]}")
                        resp_obj = json.loads(resp_text)
                        ans_text = str(resp_obj.get("answer") or "")
                        if not ans_text.strip():
                            raise RuntimeError("返回 answer 为空")
                        if attempt == 1 and any(k in ans_text for k in ("服务繁忙", "Step agent failed", "本次工具调用失败", "查询服务暂时异常")):
                            raise RuntimeError(f"首轮触发瞬时降级重跑：{ans_text[:100]}")
                        last_err = ""
                        break
                    except Exception as exc:
                        last_err = str(exc)
                        body["session_id"] = f"bc-{safe_name}-{cid}-{uuid.uuid4().hex[:8]}"
                        print(f"  [retry {attempt}/2] {cid} 异常: {last_err}", flush=True)
                        time.sleep(2.0)

                if last_err or resp_obj is None:
                    raise RuntimeError(f"模型 {model_name} 在题目 {cid} 采集失败：{last_err}")

                clean_delivery = sanitize_delivery_payload(resp_obj)
                raw_records[cid] = {
                    "case_id": cid,
                    "model": model_name,
                    "elapsed_ms": elapsed_ms,
                    "llm_calls": calls_used,
                    "raw_response": resp_obj,
                }
                clean_records[cid] = clean_delivery
                ans_preview = str(resp_obj.get("answer") or "").replace("\n", " ")[:55]
                print(
                    f"  [{idx:02d}/{len(cases):02d}] {cid} | {elapsed_ms/1000:.1f}s | "
                    f"llm_calls={calls_used} | {ans_preview}...",
                    flush=True,
                )

            raw_file = raw_dir / f"{safe_name}.json"
            clean_file = clean_dir / f"{safe_name}.json"
            raw_file.write_text(json.dumps(raw_records, ensure_ascii=False, indent=2), encoding="utf-8")
            clean_file.write_text(json.dumps(clean_records, ensure_ascii=False, indent=2), encoding="utf-8")
            clean_paths[model_name] = clean_file
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass
        log_fh.close()
        relay_server.shutdown()
        relay_server.server_close()

    return clean_paths


def add_collect_subparser(sub: Any) -> Any:
    p = sub.add_parser("collect", help="通过本机模型覆写中继与业务服务顺序采集多个模型的真实输出")
    p.add_argument("--cases", required=True, help="冻结的 cases.json 路径")
    p.add_argument("--models", nargs="+", required=True, help="待采集的模型名列表（至少 2 个）")
    p.add_argument("--out-dir", required=True, help="实验目录（输出 raw/、clean/ 与 gateway_audit.jsonl）")
    p.add_argument("--upstream-env-file", required=True, help="含 UPSTREAM_API_BASE 与 UPSTREAM_API_KEY 的环境文件路径")
    p.add_argument("--starter-script", required=True, help="start_insurance_qa_local.py 路径")
    p.add_argument("--agent-python", required=True, help="业务服务 Python 解释器路径")
    p.add_argument("--agent-root", required=True, help="insurance-qa-agent-eval 代码根目录")
    p.add_argument("--agent-port", type=int, default=18068, help="隔离业务服务监听端口（默认 18068）")
    p.add_argument("--timeout", type=float, default=240.0, help="单题请求超时秒数")
    return p


def run_collect_cli(args: argparse.Namespace) -> int:
    clean_paths = collect_multi_models(
        cases_path=Path(args.cases),
        models=list(args.models),
        out_dir=Path(args.out_dir),
        upstream_env_file=Path(args.upstream_env_file),
        starter_script=Path(args.starter_script),
        agent_python=Path(args.agent_python),
        agent_root=Path(args.agent_root),
        agent_port=args.agent_port,
        timeout_s=args.timeout,
    )
    print("\n采集全部完成，纯净交付文件：")
    for m, p in clean_paths.items():
        print(f"  - {m}: {p}")
    return 0
