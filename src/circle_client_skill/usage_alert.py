"""Evaluate saved usage counters and optionally hand alerts to a local notifier."""

import fcntl
import json
import os
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

GROUP = ("GET", "/api/admin/v2/access_groups/{id}/community_members")
COOLDOWN = timedelta(hours=6)
RETRY_FOR = timedelta(hours=12)


def _time(value):
    return datetime.fromisoformat(value)


def evaluate(db, origin, now, hour_limit=5000, day_limit=10000):
    db.row_factory = sqlite3.Row
    end = db.execute("""SELECT * FROM api_usage_snapshots WHERE community_origin=?
        ORDER BY sampled_at DESC LIMIT 1""", (origin,)).fetchone()
    if end is None or not timedelta(0) <= now - _time(end["sampled_at"]) <= timedelta(minutes=15):
        return {"status": "no_fresh_sample", "windows": {}}
    end_time = _time(end["sampled_at"])
    lower = (end_time - timedelta(hours=24, minutes=5)).isoformat(timespec="microseconds")
    rows = db.execute("""SELECT * FROM api_usage_snapshots
        WHERE community_origin=? AND sampled_at>=? AND sampled_at<? AND cycle_start=? AND cycle_end=?
        ORDER BY sampled_at DESC""", (origin, lower, end["sampled_at"], end["cycle_start"], end["cycle_end"])).fetchall()
    # Include one look-behind so a drop at the oldest eligible baseline is visible.
    previous = db.execute("""SELECT * FROM api_usage_snapshots
        WHERE community_origin=? AND sampled_at<? AND cycle_start=? AND cycle_end=?
        ORDER BY sampled_at DESC LIMIT 1""", (origin, lower, end["cycle_start"], end["cycle_end"])).fetchone()
    baselines = []
    newer = end
    regression_age = None
    for row in rows + ([previous] if previous is not None else []):
        if row["admin_requests"] > newer["admin_requests"]:
            regression_age = (end_time - _time(newer["sampled_at"])).total_seconds()
            break
        baselines.append((row, (end_time - _time(row["sampled_at"])).total_seconds()))
        newer = row
    windows = {}
    for hours, limit in ((1, hour_limit), (24, day_limit)):
        start, elapsed = min(baselines, key=lambda pair: abs(pair[1] - hours * 3600), default=(None, 0))
        if (start is None or abs(elapsed - hours * 3600) > 300
                or (regression_age is not None and regression_age <= hours * 3600 + 300)):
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


@contextmanager
def _private_file(path):
    try:
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            os.fchmod(fd, 0o600)
            yield fd
        finally:
            os.close(fd)
    except OSError:
        raise ValueError("Could not access private Circle usage alert state") from None


def _deliver(state, origin, notifier, now, result):
    with _private_file(state):
        pass
    with closing(sqlite3.connect(state)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS api_usage_alerts (
            origin TEXT PRIMARY KEY, reserved_at TEXT NOT NULL, payload TEXT NOT NULL, sent_at TEXT)""")
        prior = db.execute("SELECT * FROM api_usage_alerts WHERE origin=?", (origin,)).fetchone()
        triggered = result["status"] == "threshold_crossed"
        if prior and prior["sent_at"] and now - _time(prior["sent_at"]) < COOLDOWN:
            return {**result, "delivery": "cooldown"} if triggered else result
        retry = prior and not prior["sent_at"] and now - _time(prior["reserved_at"]) < RETRY_FOR
        if retry:
            payload = prior["payload"]
        elif triggered:
            event_id = sha256(f"{origin}/{result['sampled_at']}".encode()).hexdigest()
            payload = json.dumps({**result, "event_id": event_id, "origin": origin})
            with db:
                db.execute("INSERT OR REPLACE INTO api_usage_alerts VALUES (?, ?, ?, NULL)",
                           (origin, now.isoformat(), payload))
        else:
            return result
        try:
            subprocess.run([str(notifier.resolve())], input=payload, text=True, timeout=45,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        except (OSError, subprocess.SubprocessError):
            raise ValueError("Circle usage alert notifier failed; reserved alert can be retried") from None
        with db:
            db.execute("UPDATE api_usage_alerts SET sent_at=? WHERE origin=?", (datetime.now(UTC).isoformat(), origin))
    return {**result, "delivery": "retried" if retry else "sent", "delivered_alert": json.loads(payload)}


def check_alert(path: Path, origin: str, notifier: Path | None, hour_limit: int, day_limit: int):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Circle usage alert requires an existing regular snapshot database")
    path = path.absolute()
    now = datetime.now(UTC)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db, db:
        db.execute("BEGIN")
        result = evaluate(db, origin, now, hour_limit, day_limit)
    if notifier is None:
        return result
    state = path.with_name(path.name + ".alerts.sqlite3")
    with _private_file(state.with_suffix(".lock")) as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {**result, "delivery": "busy"}
        return _deliver(state, origin, notifier, now, result)
