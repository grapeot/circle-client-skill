import fcntl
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


@pytest.mark.parametrize("age,cycle,total,day_valid", [
    (120, "current", 0, True), (60, "old", 0, True), (60, "current", 10001, False),
])
def test_gap_or_reset(tmp_path, age, cycle, total, day_valid):
    path = tmp_path / "usage.sqlite3"
    now = datetime.now(UTC)
    add(path, now - timedelta(days=1), 0)
    add(path, now - timedelta(minutes=age), total, cycle=cycle)
    add(path, now, 10000)
    with closing(sqlite3.connect(path)) as db:
        result = evaluate(db, ORIGIN, now)
        assert result["windows"]["1"] is None
        assert (result["windows"]["24"] is not None) == day_valid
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
    assert result["delivery"] == "retried"
    assert result["delivered_alert"] == json.loads(payloads[0])
    assert check_alert(path, ORIGIN, notify, 5000, 10000)["delivery"] == "cooldown"
    assert len(payloads) == 2


def test_frequent_sampling_and_nearer_other_cycle(tmp_path):
    path = tmp_path / "usage.sqlite3"
    now = datetime.now(UTC)
    add(path, now - timedelta(days=1, minutes=5), 100)
    for n in range(1, 72):
        add(path, now - timedelta(minutes=20 * n), 6000 - n)
    add(path, now - timedelta(days=1), 0, cycle="other")
    add(path, now, 11100)
    result = check_alert(path, ORIGIN, None, 5000, 10000)
    assert result["windows"]["1"]["triggered"]
    assert result["windows"]["24"]["requests"] == 11000


@pytest.mark.parametrize("hours,predecessor_minutes", [(1, 4), (1, 6), (24, 4), (24, 6)])
def test_rebound_from_depressed_baseline_is_not_usage(tmp_path, hours, predecessor_minutes):
    path = tmp_path / "usage.sqlite3"
    now = datetime.now(UTC)
    add(path, now - timedelta(hours=hours, minutes=predecessor_minutes), 20000)
    add(path, now - timedelta(hours=hours), 100)
    add(path, now, 12000)
    result = check_alert(path, ORIGIN, None, 5000, 10000)
    assert result["windows"][str(hours)] is None
    assert result["status"] == "quiet"


def test_concurrent_delivery_returns_busy(tmp_path):
    path = tmp_path / "usage.sqlite3"
    now = datetime.now(UTC)
    add(path, now - timedelta(hours=1), 0)
    add(path, now, 5100)
    with (tmp_path / "usage.sqlite3.alerts.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert check_alert(path, ORIGIN, tmp_path / "notify", 5000, 10000)["delivery"] == "busy"


def test_snapshot_symlink_rejected(tmp_path):
    path = tmp_path / "usage.sqlite3"
    add(path, datetime.now(UTC), 0)
    link = tmp_path / "link.sqlite3"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="requires an existing regular snapshot database"):
        check_alert(link, ORIGIN, None, 5000, 10000)
