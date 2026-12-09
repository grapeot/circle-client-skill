"""Evaluate saved usage counters and optionally hand alerts to a local notifier."""

import json
import os
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

GROUP = ("GET", "/api/admin/v2/access_groups/{id}/community_members")


def _time(value):
    return datetime.fromisoformat(value)


def evaluate(db, origin, now, hour_limit=5000, day_limit=10000):
    db.row_factory = sqlite3.Row
    rows = db.execute("""SELECT * FROM api_usage_snapshots WHERE community_origin=?
        ORDER BY sampled_at DESC LIMIT 40""", (origin,)).fetchall()
    if not rows or not 0 <= (now - _time(rows[0]["sampled_at"])).total_seconds() <= 900:
        return {"status": "no_fresh_sample", "windows": {}}
    end = rows[0]
    windows = {}
    for hours, limit in ((1, hour_limit), (24, day_limit)):
        def elapsed(row):
            return (_time(end["sampled_at"]) - _time(row["sampled_at"])).total_seconds()

        candidates = rows[1:2] if hours == 1 else rows[1:]
        start = min(candidates, key=lambda row: abs(elapsed(row) - hours * 3600), default=None)
        if (start is None or abs(elapsed(start) - hours * 3600) > 300
                or (start["cycle_start"], start["cycle_end"]) != (end["cycle_start"], end["cycle_end"])
                or end["admin_requests"] < start["admin_requests"]):
            windows[str(hours)] = None
            continue
        delta = end["admin_requests"] - start["admin_requests"]
        windows[str(hours)] = {
            "start": start["sampled_at"], "end": end["sampled_at"], "requests": delta,
            "threshold": limit, "triggered": delta >= limit,
        }
        if delta < limit:
            continue
        def endpoints(snapshot_id):
            return {(m, p): n for m, p, n in db.execute(
                "SELECT method, endpoint, requests FROM api_usage_endpoints WHERE snapshot_id=?", (snapshot_id,)
            )}

        before, after = endpoints(start["id"]), endpoints(end["id"])
        changes = {key: n - before[key] for key, n in after.items() if key in before}
        top = sorted(changes.items(), key=lambda item: (-item[1], item[0]))[:5]
        windows[str(hours)].update(
            endpoint_start=start["endpoints_sampled_at"], endpoint_end=end["endpoints_sampled_at"],
            newly_listed_count=len(after.keys() - before.keys()),
            top_endpoints=[{"method": m, "endpoint": p, "requests": n}
                           for (m, p), n in top if n > 0],
            access_group_reads=changes[GROUP] if GROUP in before and changes.get(GROUP, -1) >= 0 else None,
        )
    return {"status": "threshold_crossed" if any(w and w["triggered"] for w in windows.values()) else "quiet",
            "sampled_at": end["sampled_at"], "windows": windows}


def check_alert(path: Path, origin: str, notifier: Path | None, hour_limit: int, day_limit: int):
    now = datetime.now(UTC)
    path = path.resolve()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db, db:
        db.execute("BEGIN")
        result = evaluate(db, origin, now, hour_limit, day_limit)
    if notifier is None:
        return result
    # Keep the notifier's write lock away from the sampler database.
    state = path.with_name(path.name + ".alerts.sqlite3")
    fd = os.open(state, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    with closing(sqlite3.connect(state)) as db:
        db.row_factory = sqlite3.Row
        # Reserve a frozen payload before calling the notifier, so a later retry can reuse its ID.
        db.execute("""CREATE TABLE IF NOT EXISTS api_usage_alerts (
            origin TEXT PRIMARY KEY, reserved_at TEXT NOT NULL, payload TEXT NOT NULL, sent_at TEXT)""")
        with db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT * FROM api_usage_alerts WHERE origin=?", (origin,)).fetchone()
            if prior is None or (now - _time(prior["sent_at"] or prior["reserved_at"])).total_seconds() >= (
                21600 if prior and prior["sent_at"] else 43200
            ):
                if result["status"] != "threshold_crossed":
                    return result
                event_id = sha256(f"{origin}/{result['sampled_at']}".encode()).hexdigest()
                payload = json.dumps({**result, "event_id": event_id, "origin": origin})
                db.execute("INSERT OR REPLACE INTO api_usage_alerts VALUES (?, ?, ?, NULL)",
                           (origin, now.isoformat(), payload))
        with db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT * FROM api_usage_alerts WHERE origin=?", (origin,)).fetchone()
            if prior["sent_at"]:
                return {**result, "delivery": "cooldown"} if result["status"] == "threshold_crossed" else result
            try:
                subprocess.run([str(notifier.resolve())], input=prior["payload"], text=True, timeout=45,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            except (OSError, subprocess.SubprocessError):
                raise ValueError("Circle usage alert notifier failed; reserved alert can be retried") from None
            db.execute("UPDATE api_usage_alerts SET sent_at=? WHERE origin=?", (datetime.now(UTC).isoformat(), origin))
        return {**result, "delivery": "sent", "delivered_event_id": json.loads(prior["payload"])["event_id"]}
