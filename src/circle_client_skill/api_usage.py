"""Read Developer usage counters and optionally save a local snapshot."""

from __future__ import annotations

import math
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .client import CircleClientError
from .config import CircleSettings

_ANALYTICS = "/internal_api/admin/api_analytics"


def _integer(value: object) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("Unexpected Circle API usage counter or timestamp")
    return value


def _timestamp(value: object) -> datetime:
    try:
        return datetime.fromtimestamp(_integer(value), UTC)
    except (OverflowError, OSError) as exc:
        raise ValueError("Invalid Circle billing timestamp") from exc


def fetch_usage(settings: CircleSettings, *, timeout: float = 10) -> dict:
    base = settings.base_url
    url = urlsplit(base)
    if url.scheme != "https" or not url.hostname or url.username is not None:
        raise ValueError("API usage requires a configured HTTPS community origin")
    if not settings.cookie:
        raise ValueError("API usage requires a saved administrator browser session")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Timeout must be finite and positive")

    with requests.Session() as session:
        session.trust_env = False

        def get(path, params):
            try:
                response = session.get(
                    base + path, params=params, timeout=timeout, allow_redirects=False,
                    headers={"Accept": "application/json", "Cookie": settings.cookie},
                )
            except requests.RequestException:
                raise CircleClientError("Circle API usage request failed") from None
            if response.status_code != 200:
                raise CircleClientError(
                    "Could not read Circle API usage; check the saved administrator session",
                    status_code=response.status_code,
                )
            try:
                return response.json()
            except ValueError:
                raise CircleClientError("Circle API usage did not return JSON") from None

        billing = get("/internal_api/account_subscriptions/auxiliary_billing_cycles", [
            ("limit", 5), ("products[]", "admin_api"), ("products[]", "headless_api"),
        ])
        now = datetime.now(UTC)
        cycles = billing.get("billing_cycles") if isinstance(billing, dict) else None
        if not isinstance(cycles, list) or any(not isinstance(c, dict) for c in cycles):
            raise ValueError("Unexpected Circle billing cycles response")
        active = [c for c in cycles if _timestamp(c.get("start_date")) <= now < _timestamp(c.get("end_date"))]
        if len(active) != 1:
            raise ValueError("Circle did not return exactly one active API billing cycle")
        cycle = active[0]
        start, end = (_timestamp(cycle[key]) for key in ("start_date", "end_date"))
        params = {"start_date_time": start.strftime("%Y-%m-%d %H:%M:%S"),
                  "end_date_time": end.strftime("%Y-%m-%d %H:%M:%S")}
        admin_plan, headless_plan = cycle.get("admin_api"), cycle.get("headless_api")
        if not isinstance(admin_plan, dict) or (headless_plan is not None and not isinstance(headless_plan, dict)):
            raise ValueError("Unexpected Circle API plan response")
        usage = get(f"{_ANALYTICS}/usage_counts", params)
        sampled_at = datetime.now(UTC)
        rows = get(f"{_ANALYTICS}/endpoint_metrics", {**params, "api_type": "admin"})
        endpoints_sampled_at = datetime.now(UTC)
        mau = get(f"{_ANALYTICS}/mau_count", params) if headless_plan is not None else None
        finished_at = datetime.now(UTC)

    if not isinstance(usage, dict) or not isinstance(rows, list) or (headless_plan is not None and not isinstance(mau, dict)):
        raise ValueError("Unexpected Circle API usage response")
    admin_requests = _integer(_integer(usage.get("admin_v2")) + _integer(usage.get("legacy")))
    if admin_requests and not rows:
        raise ValueError("Circle returned no endpoints for nonzero Admin API usage")
    endpoints = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid Circle API usage endpoint")
        method, endpoint = row.get("method"), row.get("endpoint")
        if (method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
                or not isinstance(endpoint, str) or not endpoint.startswith("/api/")
                or any(c.isspace() or c in "?#" for c in endpoint) or (method, endpoint) in seen):
            raise ValueError("Invalid or duplicate Circle API usage endpoint")
        seen.add((method, endpoint))
        endpoints.append({"method": method, "endpoint": endpoint, "requests": _integer(row.get("request_count"))})
    if not start <= now <= sampled_at <= endpoints_sampled_at <= finished_at < end:
        raise ValueError("Circle billing period ended during collection")
    return {
        "community_origin": base, "sampled_at": sampled_at.isoformat(timespec="microseconds"),
        "collection_started_at": now.isoformat(timespec="microseconds"),
        "endpoints_sampled_at": endpoints_sampled_at.isoformat(timespec="microseconds"),
        "collection_finished_at": finished_at.isoformat(timespec="microseconds"),
        "cycle_start": start.isoformat(), "cycle_end": end.isoformat(),
        "admin_requests": admin_requests, "admin_limit": _integer(admin_plan.get("limit")),
        "headless_mau": None if mau is None else _integer(mau.get("mau_count")),
        "headless_limit": None if headless_plan is None else _integer(headless_plan.get("limit")),
        "endpoints": endpoints,
    }


def save_snapshot(path: Path, snapshot: dict) -> None:
    # Create privately before SQLite opens the file. Callers own the parent directory.
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS api_usage_snapshots (
                id INTEGER PRIMARY KEY, community_origin TEXT NOT NULL, sampled_at TEXT NOT NULL,
                collection_started_at TEXT NOT NULL, endpoints_sampled_at TEXT NOT NULL,
                collection_finished_at TEXT NOT NULL,
                cycle_start TEXT NOT NULL, cycle_end TEXT NOT NULL, admin_requests INTEGER NOT NULL,
                admin_limit INTEGER NOT NULL, headless_mau INTEGER, headless_limit INTEGER,
                UNIQUE(community_origin, sampled_at)
            );
            CREATE TABLE IF NOT EXISTS api_usage_endpoints (
                snapshot_id INTEGER NOT NULL REFERENCES api_usage_snapshots(id),
                method TEXT NOT NULL, endpoint TEXT NOT NULL, requests INTEGER NOT NULL,
                PRIMARY KEY(snapshot_id, method, endpoint)
            );
        """)
        with db:
            row = db.execute("""INSERT INTO api_usage_snapshots
                (community_origin, sampled_at, collection_started_at, endpoints_sampled_at,
                 collection_finished_at, cycle_start, cycle_end, admin_requests, admin_limit,
                 headless_mau, headless_limit) VALUES
                (:community_origin, :sampled_at, :collection_started_at, :endpoints_sampled_at,
                 :collection_finished_at, :cycle_start, :cycle_end, :admin_requests, :admin_limit,
                 :headless_mau, :headless_limit)""", snapshot)
            db.executemany("INSERT INTO api_usage_endpoints VALUES (?, ?, ?, ?)", (
                (row.lastrowid, e["method"], e["endpoint"], e["requests"]) for e in snapshot["endpoints"]
            ))
