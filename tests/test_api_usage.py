import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from circle_client_skill.api_usage import fetch_usage, save_snapshot
from circle_client_skill.client import CircleClientError
from circle_client_skill.config import CircleSettings


@pytest.fixture
def source(monkeypatch):
    now = int(datetime.now(UTC).timestamp())
    plan = {"admin_api": {"limit": 500}, "headless_api": {"limit": 20}}
    cycle = {**plan, "start_date": now - 3600, "end_date": now + 3600}
    past = {**plan, "start_date": now - 7200, "end_date": now - 3600}
    billing = {"billing_cycles": [past, cycle]}
    counts = {"admin_v2": 6, "legacy": 1}
    endpoints = [{"method": "GET", "endpoint": "/api/admin/v2/posts", "request_count": 7}]
    settings = CircleSettings("https://community.example.com/internal_api/notifications", "", "",
                              authorization="Bearer unused", cookie="example=synthetic")
    session = Mock()
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=False)
    session.get.side_effect = [Mock(status_code=200, **{"json.return_value": item}) for item in
                               (billing, counts, endpoints, {"mau_count": 2})]
    monkeypatch.setattr("circle_client_skill.api_usage.requests.Session", lambda: session)
    return settings, session, endpoints


def test_usage_contract_and_sqlite_transaction(source, tmp_path):
    settings, session, _ = source
    result = fetch_usage(settings)
    assert result["admin_requests"] == 7
    assert result["headless_mau"] == 2
    assert result["cycle_start"] < result["sampled_at"] < result["cycle_end"]
    assert (result["collection_started_at"] <= result["sampled_at"] <= result["endpoints_sampled_at"]
            <= result["collection_finished_at"] < result["cycle_end"])
    calls = session.get.call_args_list
    assert len(calls) == 4
    assert all(not c.kwargs["allow_redirects"] for c in calls)
    assert all(c.kwargs["headers"] == {"Accept": "application/json", "Cookie": "example=synthetic"} for c in calls)
    assert calls[2].kwargs["params"]["api_type"] == "admin"
    assert calls[1].kwargs["params"]["start_date_time"] == result["cycle_start"][:19].replace("T", " ")

    path = tmp_path / "usage.sqlite3"
    save_snapshot(path, result)
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(sqlite3.IntegrityError):
        save_snapshot(path, {**result, "sampled_at": "other", "endpoints": result["endpoints"] * 2})
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT admin_requests FROM api_usage_snapshots").fetchall() == [(7,)]
        assert db.execute("SELECT method, requests FROM api_usage_endpoints").fetchall() == [("GET", 7)]


def test_invalid_counters_fail_instead_of_recording_zero(source):
    settings, _, endpoints = source
    endpoints[0]["request_count"] = False
    with pytest.raises(ValueError, match="counter"):
        fetch_usage(settings)


def test_auth_error_does_not_follow_redirect_or_read_body(source):
    settings, session, _ = source
    response = Mock(status_code=302)
    session.get.side_effect = [response]
    with pytest.raises(CircleClientError) as e:
        fetch_usage(settings)
    assert e.value.status_code == 302
    assert session.get.call_count == 1
    response.json.assert_not_called()
