"""
Lambda behind API Gateway HTTP API (API Gateway v2) — POST /normalize

Expects JSON in the request body. Common shapes from Okta Workflows:
- { "report_a": "csv text...", "report_b": "csv text..." }
- { "reports": [ { "id": "hires", "csv": "..." }, ... ] }
- { "rows": [ {...}, ... ] }  (pass-through with light normalization)

Set OKTA_WEBHOOK_API_KEY and send matching X-Api-Key from Okta.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import logging
import os
import re
from typing import Any

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)


def _response(
    status: int, body: dict[str, Any] | str, err: str | None = None
) -> dict[str, Any]:
    if isinstance(body, dict) and err:
        body = {**body, "error": err}
    payload = body if isinstance(body, str) else json.dumps(body, default=str)
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json; charset=utf-8"},
        "body": payload,
    }


def _check_api_key(event: dict[str, Any]) -> bool:
    key = (os.environ.get("OKTA_WEBHOOK_API_KEY") or "").strip()
    if not key:
        LOG.error("OKTA_WEBHOOK_API_KEY is not configured")
        return False
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if headers.get("x-api-key") == key:
        return True
    if headers.get("x-apikey") == key:  # occasional proxies
        return True
    return False


def _read_body(event: dict[str, Any]) -> str:
    body = event.get("body")
    if body is None:
        return ""
    if event.get("isBase64Encoded"):
        return base64.b64decode(body).decode("utf-8", errors="replace")
    return body if isinstance(body, str) else str(body)


def _snake(s: str) -> str:
    s = s.strip()
    s = re.sub(r"[\s/]+", "_", s, flags=re.UNICODE)
    s = re.sub(r"[^0-9a-zA-Z_]+", "", s)
    s = re.sub(r"_+", "_", s)
    return s.lower().strip("_") or "column"


def csv_text_to_rows(csv_text: str) -> list[dict[str, str]]:
    """Parse CSV text; header row is required. Empty cells become ''."""
    text = csv_text.strip("\ufeff")  # strip BOM
    if not text.strip():
        return []
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return []
    fieldmap = {name: _snake(name) for name in reader.fieldnames if name is not None}
    out: list[dict[str, str]] = []
    for row in reader:
        if row is None:
            continue
        out.append(
            {fieldmap[k]: (v or "").strip() for k, v in row.items() if k in fieldmap}
        )
    return out


def _maybe_csv_string(val: Any) -> bool:
    if not isinstance(val, str):
        return False
    t = val.strip()
    if len(t) < 2 or "\n" not in t:
        return False
    return "," in t


def normalize(input_obj: Any) -> dict[str, Any]:
    """
    Map Okta/CSV payloads into a stable structure for the rest of the workflow.

    Replace the body of this function with your real field mapping and join logic.
    """
    if input_obj is None:
        return {"version": 1, "reports": [], "extras": {}}

    if not isinstance(input_obj, dict):
        return {"version": 1, "reports": [], "extras": {"raw": input_obj}}

    data: dict[str, Any] = dict(input_obj)
    result: dict[str, Any] = {
        "version": 1,
        "meta": {k: data.pop(k) for k in list(data) if k.startswith("_")},
    }

    reports: list[dict[str, Any]] = []

    if "reports" in data and isinstance(data["reports"], list):
        for i, r in enumerate(data["reports"]):
            if not isinstance(r, dict):
                continue
            name = r.get("id") or r.get("name") or f"r{i}"
            c = r.get("csv") or r.get("data") or r.get("text")
            if isinstance(c, str) and c.strip():
                reports.append(
                    {
                        "name": str(name),
                        "source_key": f"reports[{i}]",
                        "rows": csv_text_to_rows(c),
                    }
                )
        data.pop("reports", None)

    named_csv_keys = (
        "report1",
        "report2",
        "report_a",
        "report_b",
        "a",
        "b",
        "hires",
        "changes",
        "csv",
        "hires_csv",
        "terms_csv",
        "transfers_csv",
    )
    for key in list(data):
        if key not in named_csv_keys:
            continue
        val = data.get(key)
        if not _maybe_csv_string(val):
            continue
        if key in ("hires_csv", "terms_csv", "transfers_csv"):
            label = key.replace("_csv", "")
        elif key in ("a", "report_a"):
            label = "report_a"
        elif key in ("b", "report_b"):
            label = "report_b"
        else:
            label = key
        reports.append(
            {
                "name": label,
                "source_key": key,
                "rows": csv_text_to_rows(str(val)),
            }
        )
        data.pop(key, None)

    for key, val in list(data.items()):
        if not isinstance(key, str) or key in result.get("meta", {}):
            continue
        if _maybe_csv_string(val):
            reports.append(
                {
                    "name": key,
                    "source_key": key,
                    "rows": csv_text_to_rows(str(val)),
                }
            )
            data.pop(key, None)

    result["reports"] = reports
    result["extras"] = data
    return result


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    if not _check_api_key(event):
        return _response(401, {"ok": False, "error": "unauthorized"})

    raw = _read_body(event)
    if not raw or not raw.strip():
        return _response(
            400, {"ok": False, "error": "empty body; send JSON in request body"}
        )

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        return _response(
            400,
            {"ok": False, "error": "invalid json", "detail": str(e)},
        )

    try:
        out = normalize(parsed)
        out["ok"] = True
    except Exception as e:
        LOG.exception("normalize failed")
        return _response(500, {"ok": False, "error": "normalize failed", "detail": str(e)})

    return _response(200, out)
