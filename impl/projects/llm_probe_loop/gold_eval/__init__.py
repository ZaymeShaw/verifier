"""llm_probe_loop 离线 Gold 基准集管理、复评运行与分数制评分模块。"""
from __future__ import annotations

from pathlib import Path

PROJECT_ID = "llm_probe_loop"
DEFAULT_DATASET = "dataset-a-120"
LABELS = ("fulfilled", "not_fulfilled", "not_evaluable")
REPO_ROOT = Path(__file__).resolve().parents[4]


def dataset_dir(dataset: str = DEFAULT_DATASET, *, repo_root: Path | None = None) -> Path:
    root = Path(repo_root or REPO_ROOT).resolve()
    path = root / "impl" / "data" / PROJECT_ID / "gold" / dataset
    if not path.is_dir():
        raise FileNotFoundError(f"Gold 数据集目录不存在: {path}")
    return path
