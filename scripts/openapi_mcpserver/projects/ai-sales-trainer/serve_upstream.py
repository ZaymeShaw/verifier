"""Run the actual algorithm server in the foreground; MCP clients start separately."""
import argparse
import os
from pathlib import Path

from dotenv import dotenv_values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path, help='ai-sales-trainer source repository')
    parser.add_argument('--env-file', type=Path, default=Path(__file__).with_name('.env'))
    args = parser.parse_args()
    repo = args.repo.resolve()
    python = repo / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if not python.is_file() or not (repo / 'main.py').is_file():
        parser.error('Source main.py or source .venv Python is missing')
    values = {**dotenv_values(args.env_file), **os.environ}
    token = values.get('ALGO_API_TOKEN')
    if not token:
        parser.error('ALGO_API_TOKEN is required in the project .env or process environment')
    os.environ['ALGO_API_TOKEN'] = token
    os.chdir(repo)
    # Use the upstream environment and entry point; do not copy its model config.
    code = ('from app.core.config import get_settings; '
            'get_settings()["api"]["auth_required"] = True; '
            'import uvicorn; from main import app; '
            'uvicorn.run(app, host="127.0.0.1", port=18080)')
    print('启动算法上游 http://127.0.0.1:18080；请保持本进程运行，stdio MCP 由客户端另行启动。', flush=True)
    os.execv(str(python), [str(python), '-c', code])


if __name__ == '__main__':
    main()
