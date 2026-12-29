"""
Read-only query API (Lambda Function URL behind CloudFront). Runs the shared dashboard SQL
with DuckDB over the current Parquet snapshot, which is cached in /tmp and refreshed when
curated/CURRENT.json changes.

GET /api/query?name=duration_summary&phase=PHASE2&year=2020&country=Germany&multicountry=true&healthy_volunteers=false
"""

import hashlib
import json
import logging
import os
import secrets
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from .build import attach_snapshot
from .config import CURRENT_KEY, Settings
from .db import connect
from .queries import ALL_QUERIES, run_query
from .storage import Store, open_store

logger = logging.getLogger(__name__)

API_TABLES = ("studies", "study_locations", "study_conditions", "study_interventions")
OPTIONAL_API_TABLES = (
    "study_condition_codes",  # absent until the first reference build
    "study_registry_links",  # absent until the first registry-publish run
    "study_approval_links",
    "study_drug_products",
    "regulatory_approvals",  # absent until the first approval-catalog publish
    "approval_trial_links",  # absent until the first reverse label-citation publish
)
REFRESH_SECONDS = 300
HEADERS = {"Content-Type": "application/json", "Cache-Control": "public, max-age=900"}

_state = {"run_id": None, "con": None, "checked_at": 0.0}
_INSTANCE_SALT = secrets.token_hex(16)


def _connection(settings: Settings, store: Store):
    now = time.monotonic()
    if _state["con"] is not None and now - _state["checked_at"] < REFRESH_SECONDS:
        return _state["con"]
    _state["checked_at"] = now
    current = store.get_json(CURRENT_KEY)
    if current is None:
        raise RuntimeError("No snapshot published yet")
    if current["run_id"] == _state["run_id"]:
        return _state["con"]

    base = Path(settings.work_dir) / "snapshot"
    target = base / current["run_id"]
    tables = API_TABLES + tuple(t for t in OPTIONAL_API_TABLES if t in current["tables"])
    for table in tables:
        store.download(current["tables"][table], target / table / "data.parquet")
    con = connect(Path(settings.work_dir) / "duckdb")
    attach_snapshot(con, target, tables)
    if _state["con"] is not None:
        _state["con"].close()
    for old in base.iterdir():
        if old != target:
            shutil.rmtree(old, ignore_errors=True)
    _state.update(run_id=current["run_id"], con=con)
    logger.info("Loaded snapshot %s", current["run_id"])
    return con


def _bool(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    return str(value).lower() in ("1", "true", "yes")


def parse_request(event: dict):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET").upper()
    if method == "POST":
        body = json.loads(event.get("body") or "{}")
        params = {**(body.get("filters") or {}), "name": body.get("name") or body.get("query")}
    else:
        params = dict(event.get("queryStringParameters") or {})
        params["name"] = params.get("name") or params.get("query")
    filters = {
        "phase": params.get("phase") or None,
        "year": int(params["year"]) if params.get("year") else None,
        "country": params.get("country") or None,
        "multicountry": _bool(params.get("multicountry")),
        "healthy_volunteers": _bool(params.get("healthy_volunteers")),
        "status": params.get("status") or None,
        "sponsor_class": params.get("sponsor_class") or None,
        "regulator": params.get("regulator") or None,
        "approval_status": params.get("approval_status") or None,
        "verified_by": params.get("verified_by") or None,
        "search": params.get("search") or None,
        "nct_id": params.get("nct_id") or None,
        "agency": params.get("agency") or None,
        "region": params.get("region") or None,
        "record_id": params.get("record_id") or None,
        "application_type": params.get("application_type") or None,
        "novel_only": _bool(params.get("novel_only")),
        "link_tier": params.get("link_tier") or None,
        "icd10_chapter": int(params["icd10_chapter"]) if params.get("icd10_chapter") else None,
        "limit": int(params["limit"]) if params.get("limit") else None,
        "offset": int(params["offset"]) if params.get("offset") is not None and params.get("offset") != "" else None,
    }
    return params.get("name") or "", {k: v for k, v in filters.items() if v is not None}


def _response(status: int, body, cache: bool = True) -> dict:
    headers = HEADERS if cache else {**HEADERS, "Cache-Control": "no-store"}
    return {"statusCode": status, "headers": headers, "body": json.dumps(body, default=str)}


def _client_meta(event: dict) -> dict:
    """Extract non-PII client metadata (ephemeral hashed IP, referer host, UA family) for usage telemetry."""
    headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    forwarded = headers.get("x-forwarded-for", "").split(",")[0].strip()
    source_ip = forwarded or (event.get("requestContext") or {}).get("http", {}).get("sourceIp", "")
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    salt = os.environ.get("CT_TELEMETRY_SALT") or _INSTANCE_SALT
    visitor_hash = hashlib.sha256(f"{day}:{salt}:{source_ip}".encode()).hexdigest()[:12] if source_ip else ""

    referer = headers.get("referer", "")
    try:
        referer_host = urlparse(referer).hostname or "" if referer else ""
    except ValueError:
        referer_host = ""

    ua = headers.get("user-agent", "").lower()
    if any(tok in ua for tok in ("bot", "crawler", "spider", "slurp", "headless")):
        ua_family = "bot"
    elif any(tok in ua for tok in ("curl", "python", "httpx", "wget", "postman")):
        ua_family = "script"
    elif any(tok in ua for tok in ("mozilla", "chrome", "safari", "firefox", "edg")):
        ua_family = "browser"
    else:
        ua_family = "other"

    return {"visitor_hash": visitor_hash, "referer_host": referer_host, "ua_family": ua_family}


def _log_query(event: dict, name: str, filters: dict, status: int, duration_ms: float, result=None) -> None:
    try:
        row_count = len(result["rows"]) if isinstance(result, dict) and isinstance(result.get("rows"), list) else None
        payload = {
            "event_type": "api_query",
            "query": name,
            "filters": filters,
            "status": status,
            "duration_ms": round(duration_ms, 1),
            "rows": row_count,
            **_client_meta(event),
        }
        logger.info(json.dumps(payload, default=str, sort_keys=True))
    except Exception:
        logger.debug("Query telemetry logging failed", exc_info=True)


def handle(event: dict, settings: Settings, store: Store) -> dict:
    started = time.monotonic()
    try:
        name, filters = parse_request(event)
    except (ValueError, json.JSONDecodeError):
        return _response(400, {"error": "Invalid request parameters"}, cache=False)
    if name not in ALL_QUERIES:
        return _response(400, {"error": f"Unknown query {name!r}", "available": ALL_QUERIES}, cache=False)
    try:
        cur = _connection(settings, store).cursor()
        try:
            result = run_query(cur, name, filters)
        finally:
            cur.close()
        _log_query(event, name, filters, 200, (time.monotonic() - started) * 1000, result)
        return _response(200, result)
    except Exception:
        _log_query(event, name, filters, 500, (time.monotonic() - started) * 1000)
        logger.exception("Query %s failed (filters=%s)", name, filters)
        return _response(500, {"error": "Query failed"}, cache=False)


def lambda_handler(event, context):
    settings = Settings.from_env()
    return handle(event, settings, open_store(settings.data_uri))
