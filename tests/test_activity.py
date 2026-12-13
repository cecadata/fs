"""The activity log core: writes, the secret guard, queries, export, sweeps."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from conftest import FixtureSweep
from fabricsensei.core import activity, sweep
from fabricsensei.core.activity import ActivityError, Event

TENANT = "11111111-2222-3333-4444-555555555555"
WORKSPACE = "00000000-0000-0000-0000-0000000000p0"
SECRET_WORDS = ("token", "secret", "password", "bearer", "authorization")


def an_event(**overrides) -> Event:
    base = {
        "profile": "acme",
        "tenant_id": TENANT,
        "workspace_id": WORKSPACE,
        "action": activity.ACTION_PUBLISH,
        "when": datetime(2026, 8, 24, 9, 15, tzinfo=UTC),
        "model": "Sales",
        "item_id": "item-sales",
        "who": "operator@example.invalid",
        "detail": {"commit": "a1b2c3d4", "env": "prod", "verify": "pass"},
    }
    return Event(**{**base, **overrides})


def refused(overrides: dict, words: str = "never stores secrets") -> None:
    """The row with these fields does not validate, and says `words`."""
    try:
        an_event(**overrides).validate()
    except ActivityError as exc:
        assert words in str(exc), overrides
    else:
        pytest.fail(f"not refused: {overrides!r}")


# -- validation ---------------------------------------------------------


def test_a_row_that_is_not_whole_is_refused() -> None:
    for overrides, words in [
        ({"profile": ""}, "profile"),
        ({"tenant_id": ""}, "tenant_id"),
        ({"workspace_id": ""}, "workspace_id"),
        ({"action": "vibes"}, "unknown action"),
        ({"source": "guessed"}, "unknown source"),
        ({"when": datetime(2026, 8, 24, 9, 15)}, "timezone-aware"),  # noqa: DTZ001
    ]:
        refused(overrides, words)


# -- the secret guard ---------------------------------------------------


def test_a_secret_shaped_key_is_refused_not_redacted() -> None:
    for detail in [
        {"access_token": "x"},
        {"verify": {"headers": {"Authorization": "Bearer abc"}}},
        {"client_secret": "x"},
        {"connection_string": "x"},
        {"steps": [{"api_key": "x"}]},
        {"dsn": "x"},
        {"connstr": "x"},
        {"conn_string": "x"},
        {"connection": "x"},
        {"AccountKey": "x"},
        {"pwd": "x"},
        # Fullwidth homoglyphs normalise to the plain spelling under NFKC.
        {"ｐａｓｓｗｏｒｄ": "x"},
        {"ＴＯＫＥＮ": "x"},
    ]:
        refused({"detail": detail})


#: The standard JWT header, `{"alg":"HS256","typ":"JWT"}`: a token shape the
#: guard must refuse. Written once: the public mirror allows this one line.
JWT_HEADER = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"


def test_a_token_shaped_value_is_refused() -> None:
    for value in [
        # The anchored rule caught only these two, and only at position 0.
        "Bearer abcdef",
        JWT_HEADER,
        "authorization: Bearer abcdef",
        f"header={JWT_HEADER}",
        # A connection string under an innocent key — the whole point.
        "Server=tcp:example.invalid;Database=db;User ID=me;Password=hunter2;",
        "Data Source=x;Pwd=hunter2;",
        "client_secret=abc123",
        "some-secret=abc123",
        # An Azure SAS and a storage account key.
        "https://example.invalid/c?sv=2021&sig=aBc123%2Fxyz&se=2026",
        "DefaultEndpointsProtocol=https;AccountKey=abc123==;",
        # Personal access tokens, old and new shapes.
        "ghp_" + "a1B2c3D4e5F6g7H8i9J0" * 2,
        "github_pat_" + "a1B2c3D4e5" * 4,
        # Long opaque runs: hex, and mixed-class base64.
        "digest " + "a1b2c3d4" * 6,
        "value=" + "aB3dE6gH9j" * 5,
    ]:
        refused({"detail": {"note": value}})


def test_a_secret_in_any_field_is_refused_not_just_detail() -> None:
    for field in ("profile", "model", "item_id", "who", "workspace_id", "tenant_id"):
        refused({field: "Bearer abcdefghijklmnop"})


def test_ordinary_detail_still_writes() -> None:
    """The broadened guard must not refuse the payloads the tool itself writes."""
    for detail in [
        {"commit": "a1b2c3d4e5f6", "env": "prod", "verify": "pass"},
        {"duration_s": 724, "result": "ok", "trigger": "scheduled"},
        {"basis": "modifiedDate"},
        {"count": 34, "window": "7d"},
        {"cadence": "daily 06:00 UTC", "changed": "time"},
        {"note": "passed the review"},
    ]:
        an_event(detail=detail).validate()


def test_the_guard_runs_again_on_export(tmp_path: Path) -> None:
    """A row read back from a hand-edited database is scanned before it leaves."""
    leaky = an_event(model="Server=x;Password=hunter2;", detail={})
    with pytest.raises(ActivityError, match="never stores secrets"):
        activity.export([leaky], tmp_path / "log.json")


def test_no_stored_row_and_no_export_carries_credential_material(
    seeded_journal: list, tmp_path: Path
) -> None:
    rows = activity.query(limit=None)
    stored = json.dumps([event.to_dict() for event in rows]).lower()
    target = activity.export(rows, tmp_path / "out" / "log.json")
    exported = target.read_text(encoding="utf-8")
    for forbidden in SECRET_WORDS:
        assert forbidden not in stored, forbidden
        assert forbidden not in exported.lower(), forbidden
    document = json.loads(exported)
    assert document["schema"] == activity.EXPORT_SCHEMA_VERSION
    assert len(document["events"]) == len(seeded_journal)
    assert document["events"][0]["source"] in activity.SOURCE_VALUES
    if os.name != "nt":  # Windows keeps no POSIX mode bits.
        assert target.stat().st_mode & 0o777 == 0o600


# -- writes -------------------------------------------------------------


def test_each_source_has_one_way_in_and_writes_once() -> None:
    activity.record(an_event())
    stored = activity.query()
    assert len(stored) == 1
    assert stored[0].source == activity.SOURCE_FS
    assert stored[0].inferred is False
    assert stored[0].detail["commit"] == "a1b2c3d4"
    with pytest.raises(ActivityError, match="already exists"):
        activity.record(an_event())
    outside = an_event(
        source=activity.SOURCE_EXTERNAL,
        action=activity.ACTION_REFRESH,
        detail={"basis": "modifiedDate"},
    )
    with pytest.raises(ActivityError, match="ingest_external"):
        activity.record(outside)
    with pytest.raises(ActivityError, match="external rows only"):
        activity.ingest_external([an_event()])
    # A sweep reads the same modifiedDate again: a rerun adds no row.
    assert len(activity.ingest_external([outside])) == 1
    assert activity.ingest_external([outside]) == ()
    assert len(activity.query()) == 2


def test_the_key_keeps_microseconds_and_an_unknown_item_id() -> None:
    from fabricsensei.core.state import state

    base = datetime(2026, 8, 24, 9, 15, 0, tzinfo=UTC)
    fine = an_event(when=base.replace(microsecond=123456))
    assert fine.stamp() == "2026-08-24T09:15:00.123456Z"
    assert fine.display_stamp() == "2026-08-24T09:15:00Z"
    # Two actions in one second are two rows.
    activity.record(an_event(when=base))
    activity.record(fine)
    assert [row.when for row in activity.query()] == [fine.when, base]
    activity.record(an_event(item_id=""))
    activity.record(an_event(item_id="", action=activity.ACTION_REFRESH))
    assert len(activity.query()) == 4
    # A row written before the key carried microseconds still loads.
    with state() as connection:
        connection.execute(
            activity._INSERT.format(conflict=""),
            ("2026-08-25T09:15:00Z", "acme", TENANT, WORKSPACE, "Sales",
             "item-sales", "publish", "fs", None, None),
        )
        connection.commit()
    assert activity.query()[0].when == datetime(2026, 8, 25, 9, 15, tzinfo=UTC)


# -- queries ------------------------------------------------------------


def test_a_query_sorts_filters_and_caps(seeded_journal: list) -> None:
    rows = activity.query(limit=None)
    assert len(rows) == len(seeded_journal)
    assert {row.source for row in rows} == {"fs", "external"}
    stamps = [row.stamp() for row in rows]
    assert stamps == sorted(stamps, reverse=True), "newest first"
    for filters, field, want in [
        ({"action": "refresh"}, "action", "refresh"),
        ({"source": "external"}, "source", "external"),
        ({"model": "finance"}, "model", "Finance"),
    ]:
        found = activity.query(**filters, limit=None)
        assert found and {getattr(row, field) for row in found} == {want}, filters
    assert len(activity.query(limit=2)) == 2
    # SQLite reads a negative LIMIT as "no limit" — a typo, not the estate.
    for bad, words in [
        ({"limit": 0}, "positive number"),
        ({"limit": -1}, "positive number"),
        ({"action": "vibes"}, "unknown action"),
        ({"source": "guessed"}, "unknown source"),
    ]:
        with pytest.raises(ActivityError, match=words):
            activity.query(**bad)


def test_since_cuts_by_age_and_failed_only_looks_past_the_page() -> None:
    now = datetime.now(UTC)
    for offset in range(5):
        activity.record(
            an_event(
                when=now - timedelta(minutes=offset),
                action=activity.ACTION_REFRESH,
                detail={"result": "ok"},
            )
        )
    for days, result in ((1, "failed"), (30, "ok")):
        activity.record(
            an_event(
                when=now - timedelta(days=days),
                action=activity.ACTION_REFRESH,
                detail={"result": result},
            )
        )
    assert len(activity.query(since=activity.since_days(7), limit=None)) == 6
    found = activity.query(failed_only=True, limit=2)
    assert [row.detail["result"] for row in found] == ["failed"]
    # A `--since` no date can hold is refused, never an overflow or a crash.
    for days, words in [
        (-3, "not a negative"),
        (float("nan"), "not nan or inf"),
        (float("inf"), "not nan or inf"),
        (float("-inf"), "not nan or inf"),
        (1e12, "the calendar can hold"),
        (1e6, "the calendar can hold"),
    ]:
        with pytest.raises(ActivityError, match=words):
            activity.since_days(days)


def test_a_scope_parses_and_a_half_written_one_is_not_a_wildcard() -> None:
    for scope, expected in [
        (None, (None, None)),
        ("acme", ("acme", None)),
        ("acme/sales", ("acme", "sales")),
    ]:
        assert activity.parse_scope(scope) == expected, scope
    for scope in ("acme/", "/sales", "/"):
        with pytest.raises(ActivityError, match="invalid scope"):
            activity.parse_scope(scope)


# -- inference ----------------------------------------------------------


def test_inference_makes_rows_only_from_what_the_tenant_said(sweeper) -> None:
    """No modifiedDate means no event — never a publish stamped at sweep time."""
    metadata = sweeper.items(tenant_id=TENANT, workspace_id=WORKSPACE)
    events = sweep.infer_events(metadata, profile="acme", tenant_id=TENANT)
    assert [event.model for event in events] == ["Sales"]
    assert all(event.source == activity.SOURCE_EXTERNAL for event in events)
    aggregates = sweeper.usage(tenant_id=TENANT, workspace_id=WORKSPACE, window_days=7)
    events, notes = sweep.usage_events(aggregates, profile="acme", tenant_id=TENANT)
    assert events[0].detail == {"count": 34, "window": "7d"}
    assert events[0].action == activity.ACTION_VIEWS
    assert notes == []


def test_a_usage_row_is_keyed_on_its_window_not_the_sweep_time() -> None:
    """Two sweeps a second apart read the same window: one row, not two."""
    aggregate = sweep.UsageAggregate(
        workspace_id=WORKSPACE, item_id="item-sales", count=34, name="Sales"
    )
    at = datetime(2026, 8, 28, 23, 59, 59, tzinfo=UTC)
    first, second = (
        sweep.usage_events(
            [aggregate], profile="acme", tenant_id=TENANT, observed=observed
        )[0]
        for observed in (at, at.replace(microsecond=900_000))
    )
    assert first[0].key() == second[0].key()
    activity.ingest_external(first)
    assert activity.ingest_external(second) == ()
    assert len(activity.query()) == 1
    # No window and no time: nothing to key on, so nothing is stored.
    blank = sweep.UsageAggregate(
        workspace_id=WORKSPACE, item_id="item-sales", count=34, window=""
    )
    events, notes = sweep.usage_events([blank], profile="acme", tenant_id=TENANT)
    assert events == []
    assert len(notes) == 1 and "not stored" in notes[0]


# -- the sweep ----------------------------------------------------------


def swept(setup=lambda backend, ids: None, **options) -> sweep.SweepResult:
    """One sweep of both fixture workspaces, on a backend `setup` has changed."""
    backend = FixtureSweep()
    ids = sorted(backend.document)
    setup(backend, ids)
    return sweep.sweep_profile(
        profile="acme", tenant_id=TENANT, workspace_ids=ids, sweeper=backend, **options
    )


def test_the_usage_answer_of_a_sweep_has_four_states() -> None:
    ids = sorted(FixtureSweep().document)
    closed = sweep.UsageUnavailableError("not an admin")
    result = swept()
    assert result.usage_status == sweep.USAGE_AVAILABLE
    assert result.usage_available is True and result.metadata_answered is True
    assert len(result.workspaces) == 2
    assert {event.action for event in result.events} >= {"publish", "views"}

    result = swept(lambda backend, _: setattr(backend, "usage_error", closed))
    assert result.usage_status == sweep.USAGE_UNAVAILABLE
    assert result.usage_available is False
    assert result.usage_events == ()
    assert result.events, "publish rows survive a closed admin API"
    assert result.notes

    # One closed workspace is degradation; it is not "no usage data".
    result = swept(lambda backend, _: backend.usage_errors.update({ids[0]: closed}))
    assert result.usage_status == sweep.USAGE_PARTIAL
    assert result.usage_failures == (ids[0],)
    assert result.usage_events, "the workspace that answered still has views"

    result = swept(include_usage=False)
    assert result.usage_status == sweep.USAGE_NOT_REQUESTED
    assert result.usage_available is True


def test_an_unreadable_workspace_is_counted_and_named_never_quoted() -> None:
    from fabricsensei.fabric.estate import RestSweep

    ids = sorted(FixtureSweep().document)
    boom = RuntimeError("GET https://api.invalid/ws?sig=aBc123secret failed")
    result = swept(lambda backend, _: backend.item_errors.update({ids[0]: boom}))
    assert result.workspaces == (ids[1],)
    assert result.failed_workspaces == (ids[0],)
    assert result.metadata_answered is True
    assert result.events

    # The bug: every metadata read failed and usage still reported available.
    result = swept(lambda backend, _: setattr(backend, "item_error", boom))
    assert result.workspaces == ()
    assert len(result.notes) == 2
    assert result.metadata_answered is False
    assert result.usage_status == sweep.USAGE_UNAVAILABLE
    # Backend prose can carry a URL with a SAS in it — only the class survives.
    joined = " ".join(result.notes)
    assert "RuntimeError" in joined
    assert "sig=" not in joined and "api.invalid" not in joined

    class Boom(RuntimeError):
        status_code = 403

    assert sweep.describe_failure(Boom("secret prose")) == "Boom, status 403"
    assert sweep.describe_failure(RuntimeError("secret prose")) == "RuntimeError"
    assert isinstance(sweep.resolve_sweeper(), RestSweep)
