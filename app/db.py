from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "config.json"
EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "config.example.json"


def load_config() -> dict[str, Any]:
    path = CONFIG_PATH if CONFIG_PATH.exists() else EXAMPLE_CONFIG_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def database_configs() -> dict[str, dict[str, str]]:
    return load_config()["paper_databases"]


def get_engine(source: str) -> Engine:
    configs = database_configs()
    if source not in configs:
        valid = ", ".join(sorted(configs))
        raise KeyError(f"unknown data source '{source}'. Valid sources: {valid}")
    return create_engine(configs[source]["url"], pool_pre_ping=True)


def fetch_all(source: str, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    with get_engine(source).connect() as conn:
        result = conn.execute(text(query), params or {})
        return [dict(row._mapping) for row in result]


def fetch_one(source: str, query: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
    rows = fetch_all(source, query, params)
    return rows[0] if rows else None

