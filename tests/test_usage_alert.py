import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from subprocess import CalledProcessError

import pytest

from circle_client_skill.api_usage import save_snapshot
from circle_client_skill.usage_alert import GROUP, check_alert, evaluate

ORIGIN = "https://community.example.com"


def add(path, when, total, entries=(), cycle="current", origin=ORIGIN):
    timestamp = when.isoformat(timespec="microseconds")
    save_snapshot(path, {
        "community_origin": origin, "sampled_at": timestamp, "collection_started_at": timestamp,
        "collection_finished_at": timestamp, "endpoints_sampled_at": timestamp,
        "cycle_start": cycle, "cycle_end": "end", "admin_requests": total, "admin_limit": 250_000,
        "headless_mau": None, "headless_limit": None,
        "endpoints": [{"method": m, "endpoint": p, "requests": n} for (m, p), n in entries],
    })


def test_exact_thresholds_and_comparable_endpoints(tmp_path):
    path = tmp_path / "usage.sqlite3"
    now = datetime.now(UTC)
    add(path, now - timedelta(days=1), 100)
    add(path, now - timedelta(minutes=55), 5100, [(GROUP, 52)])
    add(path, now - timedelta(minutes=50), 0, origin="https://other.example.com")
    add(path, now, 10100, [(GROUP, 152), (("GET", "/api/new"), 9000)])
    with closing(sqlite3.connect(path)) as db:
        result = evaluate(db, ORIGIN, now)
    hour, day = (result["windows"][key] for key in ("1", "24"))
    assert hour["triggered"] and hour["requests"] == 5000
    assert hour["access_group_reads"] == 100
    assert hour["newly_listed_count"] == 1
    assert [row["endpoint"] for row in hour["top_endpoints"]] == [GROUP[1]]
    assert day["triggered"] and day["requests"] == 10000


@pytest.mark.parametrize("age,cycle,total", [(120, "current", 0), (60, "old", 0), (60, "current", 10001)])
def test_invalid_hour_does_not_block_day(tmp_path, age, cycle, total):
    path = tmp_path / "usage.sqlite3"
    now = datetime.now(UTC)
    add(path, now - timedelta(days=1), 0)
    add(path, now - timedelta(minutes=age), total, cycle=cycle)
    add(path, now, 10000)
    with closing(sqlite3.connect(path)) as db:
        result = evaluate(db, ORIGIN, now)
        assert result["windows"]["1"] is None
        assert result["windows"]["24"]["triggered"]
        assert evaluate(db, ORIGIN, now + timedelta(minutes=16))["status"] == "no_fresh_sample"


def test_read_only_failure_retry_and_cooldown(tmp_path, monkeypatch):
    path = tmp_path / "usage.sqlite3"
    notify = tmp_path / "notify"
    now = datetime.now(UTC)
    add(path, now - timedelta(hours=1), 0)
    add(path, now, 5100)
    payloads = []

    def run(argv, *, input, **kwargs):
        assert argv == [str(notify)]
        payloads.append(input)
        if len(payloads) == 1:
            raise CalledProcessError(1, argv)

    monkeypatch.setattr("circle_client_skill.usage_alert.subprocess.run", run)
    assert check_alert(path, ORIGIN, None, 5000, 10000)["status"] == "threshold_crossed"
    assert list(tmp_path.glob("*.alerts.sqlite3")) == []
    with pytest.raises(ValueError, match="notifier failed"):
        check_alert(path, ORIGIN, notify, 5000, 10000)
    result = check_alert(path, ORIGIN, notify, 5000, 10000)
    assert payloads[0] == payloads[1]
    assert result["delivery"] == "sent"
    assert result["delivered_event_id"] == json.loads(payloads[0])["event_id"]
    assert check_alert(path, ORIGIN, notify, 5000, 10000)["delivery"] == "cooldown"
    assert len(payloads) == 2
