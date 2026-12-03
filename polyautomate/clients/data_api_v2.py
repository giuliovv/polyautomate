"""Read-only Polymarket Data API v2 client with strict cursor pagination."""

from typing import Any

import requests


BASE_URL = "https://data-api.polymarket.com/v2"


def fetch_pages(path: str, params: dict[str, Any], *, timeout: float = 20) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    query = dict(params)
    seen_cursors: set[str] = set()

    for _ in range(1000):
        response = requests.get(f"{BASE_URL}/{path}", params=dict(query), timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ValueError(f"invalid v2 {path} data envelope")
        pagination = payload.get("pagination")
        if not isinstance(pagination, dict):
            raise ValueError(f"invalid v2 {path} pagination envelope")
        batch = payload["data"]
        if any(not isinstance(row, dict) for row in batch):
            raise ValueError(f"invalid v2 {path} row")
        rows.extend(batch)

        if not isinstance(pagination.get("has_more"), bool):
            raise ValueError(f"invalid v2 {path} has_more flag")
        cursor = pagination.get("next_cursor")
        if cursor is None:
            if pagination["has_more"]:
                raise ValueError(f"v2 {path} has_more without next_cursor")
            return rows
        if not pagination["has_more"]:
            raise ValueError(f"v2 {path} cursor without has_more")
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ValueError(f"invalid or repeated v2 {path} cursor")
        seen_cursors.add(cursor)
        query["cursor"] = cursor

    raise ValueError(f"v2 {path} exceeded pagination limit")


def fetch_value(user: str, *, timeout: float = 20) -> dict[str, Any]:
    response = requests.get(f"{BASE_URL}/value", params={"user": user}, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    value = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(value, dict) or not isinstance(value.get("value"), (int, float)):
        raise ValueError("invalid v2 value response")
    return value
