"""The snapshot cache — ageing, replacement, and the corrupt-row path."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from fabricsensei.core import snapshots, state

TENANT = "11111111-2222-3333-4444-555555555555"
URL = "https://api.fabric.microsoft.com/v1/workspaces"
NOW = datetime(2026, 8, 29, 12, 0, 0, tzinfo=UTC)
KEY = {"tenant_id": TENANT, "endpoint": "workspaces", "url": URL}


def _write(fetched: datetime, payload: object | None = None, profile: str = "acme"):
    payload = payload if payload is not None else {"value": [{"id": "ws-1"}]}
    return snapshots.write(profile=profile, payload=payload, fetched_utc=fetched, **KEY)


def _read(profile: str = "acme"):
    return snapshots.read(profile=profile, **KEY)


def test_a_cached_response_round_trips_and_ages_through_three_states() -> None:
    ttl = snapshots.ttl_for("workspaces")
    _write(NOW)
    entry = _read()
    assert entry is not None
    assert entry.payload == {"value": [{"id": "ws-1"}]}
    assert entry.fetched_utc == NOW
    assert entry.state(now=NOW + timedelta(seconds=ttl - 1)) == snapshots.FRESH
    assert entry.state(now=NOW + timedelta(seconds=ttl + 1)) == snapshots.STALE
    past_grace = NOW + timedelta(seconds=ttl + snapshots.STALE_GRACE_SECONDS + 1)
    assert entry.state(now=past_grace) == snapshots.EXPIRED
    assert entry.servable(now=past_grace) is False
    # A row stamped in the future is stale, not fresh: a clock that moved must
    # not turn an unknown-age row into a current one.
    rolled_back = NOW - timedelta(hours=1)
    assert entry.age_seconds(now=rolled_back) < 0
    assert entry.state(now=rolled_back) == snapshots.STALE
    # Still shown — the answer is not wrong, its age is unknown.
    assert entry.servable(now=rolled_back) is True


def test_a_write_replaces_the_row_for_that_url() -> None:
    _write(NOW)
    _write(NOW + timedelta(minutes=5), payload={"value": []})
    entry = _read()
    assert entry is not None
    assert entry.payload == {"value": []}
    with state.state() as connection:
        rows = connection.execute("SELECT count(*) AS n FROM rest_cache").fetchone()
    assert rows["n"] == 1


def test_a_corrupt_row_reads_as_no_row() -> None:
    """A cache is refetchable: a bad row must not fail a read command."""
    _write(NOW)
    with state.state() as connection:
        connection.execute("UPDATE rest_cache SET payload = 'not json'")
        connection.commit()
    assert _read() is None


def test_two_profiles_never_share_a_row() -> None:
    """The same URL under two profiles is two answers, from two tenants."""
    _write(NOW)
    _write(NOW, payload={"value": []}, profile="beta")
    mine, theirs = _read(), _read("beta")
    assert mine is not None and theirs is not None
    assert mine.payload != theirs.payload


def test_an_unserializable_or_oversized_payload_is_refused() -> None:
    with pytest.raises(snapshots.SnapshotError):
        _write(NOW, payload={"when": object()})
    # The cache is a local convenience, not a home for an unbounded body.
    oversized = "x" * (snapshots.MAX_PAYLOAD_BYTES + 1)
    with pytest.raises(snapshots.SnapshotError) as caught:
        _write(NOW, payload={"value": [{"blob": oversized}]})
    assert "cache limit" in str(caught.value)
    assert _read() is None
