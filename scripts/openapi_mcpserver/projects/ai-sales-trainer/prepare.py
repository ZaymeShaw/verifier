"""Extract upstream documentation examples; never read or edit generated drafts."""
import argparse
import json
from pathlib import Path
import re
import shlex
import sys
import subprocess
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from curl_mcp.generate import parse_curl


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--base-url", default="http://127.0.0.1:18080")
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).parent / "inputs")
    parser.add_argument("--examples", choices=["docs", "tests"], default="docs",
                        help="tests uses four repository fixtures through the upstream request models; other routes use docs")
    parser.add_argument("--source-python", type=Path, help="Upstream service Python, required with --examples tests")
    args = parser.parse_args()
    if args.examples == "tests" and not args.source_python:
        parser.error("--examples tests requires --source-python")
    if args.output_dir.exists():
        parser.error("Input snapshot already exists; choose a new --output-dir")
    with urlopen(args.base_url.rstrip("/") + "/openapi.json", timeout=10) as response:
        contract = json.load(response)
    samples = {}
    provenance = {}
    fixtures = {"evaluation/detail-review": "evaluation_detail_request.json",
                "evaluation/overall-review": "evaluation_overall_request.json",
                "evaluation/score": "evaluation_score_request.json", "hint/content": "hint_request.json"}
    for doc in sorted((args.repo / "docs" / "接口文档").glob("算法服务-接口*.md")):
        text = doc.read_text(encoding="utf-8")
        if "### 3.5 请求示例" not in text:
            continue
        example = re.search(r"```(?:bash|json)\s*\n(.*?)```", text.split("### 3.5 请求示例", 1)[1], re.S)
        endpoint = re.search(r"http://127\.0\.0\.1:8000(/api/[^`\s\"']+)", text)
        if not example or not endpoint:
            raise ValueError(f"No unambiguous request example: {doc.name}")
        path = endpoint[1]
        if path not in contract["paths"]:
            raise ValueError(f"Documentation route absent from live service: {path}")
        raw = example[1].strip()
        # -N is cURL console buffering, not a different request body.
        if raw.startswith("{"):
            body = json.loads(raw)
        elif re.search(r"(?:-d|--data(?:-raw|-binary)?)\s+['\"]?@", raw):
            # These docs show curl -d @request.json followed by that JSON inline.
            inline = re.search(r"```json\s*\n(.*?)```", text.split("### 3.5 请求示例", 1)[1].split("## 4.", 1)[0], re.S)
            if not inline:
                raise ValueError(f"Referenced request JSON missing: {doc.name}")
            body = json.loads(inline[1])
        else:
            body = parse_curl(raw.replace("curl -N ", "curl "))[1]
        suffix = path.split("/ai-sales-trainer/", 1)[1]
        provenance[path] = {"document": str(doc.relative_to(args.repo))}
        if args.examples == "tests" and suffix in fixtures:
            fixture = "tests/fixtures/" + fixtures[suffix]
            # Canonical serialization is owned by the upstream model, not guessed
            # by the MCP generator. Some upstream fixtures use legacy input shapes.
            code = '''import json, sys
from pathlib import Path
from main import app
route = next(r for r in app.routes if r.path == sys.argv[1])
try:
    value = route.body_field.type_.model_validate(json.loads(Path(sys.argv[2]).read_text()))
except Exception as exc:
    print(type(exc).__name__, file=sys.stderr)
    sys.exit(1)
print(value.model_dump_json())
'''
            result = subprocess.run([str(args.source_python.absolute()), "-c", code, path, fixture],
                                    cwd=args.repo, capture_output=True, text=True, encoding="utf-8")
            if result.returncode:
                raise ValueError(f"Upstream model rejected fixture: {fixture}")
            body = json.loads(result.stdout)
            provenance[path].update(fixture=fixture, normalization="upstream request model model_validate + model_dump")
        for field, binding in {"session_id": "${session_id}", "trace_id": "${trace_id}",
                               "user_id": "${env.TRAINER_USER_ID}"}.items():
            if field in body:
                body[field] = binding
        name = path.split("/ai-sales-trainer/", 1)[1].replace("/", "_").replace("-", "_")
        command = ("curl -X POST " + shlex.quote(args.base_url.rstrip("/") + path)
                   + " -H 'Content-Type: application/json'"
                   + " -H 'Authorization: Bearer ${env.ALGO_API_TOKEN}' --data-raw "
                   + shlex.quote(json.dumps(body, ensure_ascii=False, indent=2)) + "\n")
        if name in samples:
            raise ValueError(f"Duplicate sample: {name}")
        samples[name] = command
    curls = args.output_dir / "curls"
    curls.mkdir(parents=True)
    for name, command in samples.items():
        (curls / f"{name}.txt").write_text(command, encoding="utf-8")
    (args.output_dir / "upstream.openapi.json").write_text(json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.output_dir / "sources.json").write_text(json.dumps(provenance, ensure_ascii=False, indent=2), encoding="utf-8")
    omitted = sorted(p for p, item in contract["paths"].items() if "post" in item
                     and p.split("/ai-sales-trainer/", 1)[-1].replace("/", "_").replace("-", "_") not in samples)
    print(f"Extracted {len(samples)} documented examples. Routes without examples: {omitted}")


if __name__ == "__main__":
    main()
