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
    config = load_config()
    result: dict[str, dict[str, str]] = {}
    if "database" in config:
        result["general"] = {
            "label": "Overview",
            "url": _sync_mysql_url(config["database"]["url"]),
        }
    for key, value in config.get("paper_databases", {}).items():
        result[key] = {
            "label": value.get("label", key.replace("_", " ").title()),
            "url": _sync_mysql_url(value["url"]),
        }
    return result


def _sync_mysql_url(url: str) -> str:
    return url.replace("mysql+aiomysql://", "mysql+pymysql://", 1)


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
