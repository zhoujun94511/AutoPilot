"""Limit HTTP response data exposed to the authoring model."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit, urlunsplit


def public_request_url(value: str) -> str:
    try:
        url = urlsplit(value)
        return urlunsplit((url.scheme, url.netloc.rsplit("@", 1)[-1], url.path, "", ""))
    except ValueError:
        return ""


def history_for_model(rows: list[dict]) -> list[dict]:
    safe = []
    for row in rows:
        params = row.get("params")
        entry = {"keyword_id": str(row.get("keyword_id") or ""), "failed": bool(row.get("error") or row.get("failed"))}
        if isinstance(params, dict):
            entry["params"] = {k: public_request_url(str(v)) if k in ("url", "base_url") else type(v).__name__
                               for k, v in params.items()}
        safe.append(entry)
    return safe


def _shape(value, depth: int = 0):
    if depth >= 6:
        return "…"
    if isinstance(value, dict):
        return {str(key)[:80]: _shape(item, depth + 1) for key, item in list(value.items())[:24]}
    if isinstance(value, list):
        return [_shape(value[0], depth + 1)] if value else []
    if value is None:
        return "null"
    return {str: "string", bool: "boolean", int: "number", float: "number"}.get(type(value), "value")


def for_model(elements: str) -> str:
    try:
        observation = json.loads(elements)
    except (TypeError, ValueError, RecursionError):
        observation = {}
    if not isinstance(observation, dict):
        observation = {}
    session = observation.get("session")
    if not isinstance(session, dict):
        session = {}
    result = {
        "kind": "http_observation",
        "session": {"begun": session.get("begun") is True, "base_url": public_request_url(str(session.get("base_url") or ""))},
        "last_request": None,
    }
    last = observation.get("last_request")
    if isinstance(last, dict):
        headers = last.get("headers")
        media_type = ""
        if isinstance(headers, dict):
            media_type = next((str(v).split(";", 1)[0].strip().lower()
                               for k, v in headers.items() if str(k).lower() == "content-type"), "")
        # Only schema information is needed to plan assertions. Truncated JSON / plain text
        # contains arbitrary application data, so describe its type without quoting it.
        try:
            shape = _shape(json.loads(last.get("body") or ""))
        except (ValueError, TypeError, RecursionError):
            shape = "text" if last.get("body") else None
        result["last_request"] = {
            "status": last.get("status") if type(last.get("status")) is int else None,
            "elapsed_ms": last.get("elapsed_ms") if type(last.get("elapsed_ms")) in (int, float) else None,
            "url": public_request_url(str(last.get("url") or "")),
            "body_schema": shape,
            "headers": {"content-type": media_type} if re.fullmatch(r"[a-z]+/[a-z0-9.+-]+", media_type) else {},
        }
    return json.dumps(result, ensure_ascii=False)
