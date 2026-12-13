"""`core.fleet` — what a board row means, and what it refuses to claim.

Pure logic, no I/O. A column with no source must read unknown, and an unknown
must never become a finding or an exit code of its own (ADR §6).
"""

from __future__ import annotations

import shlex
from datetime import UTC, datetime, timedelta

from conftest import load_rest_fixture
from fabricsensei.core import fleet, refresh
from fabricsensei.core.activity import (
    ACTION_PUBLISH,
    ACTION_REFRESH,
    SOURCE_EXTERNAL,
    SOURCE_FS,
    Event,
)
from fabricsensei.core.inventory import ItemInfo

TENANT = "11111111-2222-3333-4444-555555555555"
WORKSPACE = "00000000-0000-0000-0000-0000000000p0"
OPERATOR = "operator@example.invalid"
PUBLISHED = datetime(2026, 8, 24, 9, 15, tzinfo=UTC)
LATER = datetime(2026, 8, 29, tzinfo=UTC)
BLIND = {"refresh": None, "refresh_status": fleet.SOURCE_UNAVAILABLE}
EXTERNAL = {"action": ACTION_REFRESH, "source": SOURCE_EXTERNAL}
DAY, HOUR = timedelta(days=1), timedelta(hours=1)


def health(name: str = "refresh_history", start: int = 0) -> refresh.RefreshHealth:
    rows = load_rest_fixture(name)["value"][start:]
    return refresh.summarize(refresh.parse_refresh_history(rows))


def event(**kwargs) -> Event:
    base = {
        "profile": "acme",
        "tenant_id": TENANT,
        "workspace_id": WORKSPACE,
        "action": ACTION_PUBLISH,
        "source": SOURCE_FS,
        "when": PUBLISHED,
        "model": "Sales",
        "item_id": "item-sales",
        "who": OPERATOR,
    }
    return Event(**{**base, **kwargs})


def journal(**kwargs) -> fleet.JournalView:
    return fleet.JournalView(**{"status": fleet.SOURCE_READ, **kwargs})


def row(**kwargs) -> fleet.BoardRow:
    base = {
        "profile": "acme",
        "workspace": "prod",
        "workspace_id": WORKSPACE,
        "model": "Sales",
        "item_id": "item-sales",
        "refresh": health(),
        "refresh_status": fleet.SOURCE_READ,
        "owner": OPERATOR,
        "expected_owner": OPERATOR,
        "modified_utc": PUBLISHED,
        "journal": journal(last_activity=event(), last_publish=event()),
    }
    return fleet.BoardRow(**{**base, **kwargs})


def failing(**kwargs) -> fleet.BoardRow:
    """A row whose latest refresh failed: the recording without its first run."""
    return row(refresh=health(start=1), **kwargs)


def joined(events: list[Event], item_id: str, workspace_id: str = WORKSPACE):
    return fleet.journal_for(
        fleet.index_events(events),
        profile="acme",
        workspace_id=workspace_id,
        item_id=item_id,
        model="Sales",
    )


def test_a_refresh_nobody_could_read_or_map_is_unknown_not_healthy() -> None:
    blind = row(**BLIND)
    assert (blind.refresh_known, blind.refresh_failed) == (False, False)
    assert "refresh" in blind.unknowns
    assert blind.health == fleet.HEALTH_UNKNOWN
    # Unknown never exits 1: it is not an answer, and 1 means findings.
    assert blind.findings == ()
    assert row(**BLIND, owner=None).findings == ()
    assert blind.stale(0.001) is False
    # The endpoint answered 200; the word it used means nothing to us.
    puzzled = row(refresh=health("refresh_history_unknown_status"))
    assert (puzzled.refresh_read, puzzled.refresh_known) == (True, False)
    assert "refresh" in puzzled.unknowns
    assert (puzzled.refresh_failed, puzzled.anomaly) == (False, False)
    # A failure that cannot be ordered must still reach the board.
    assert puzzled.undated_failure is True
    assert "undated_failure" in puzzled.findings
    assert puzzled.health == fleet.HEALTH_WARN


def test_a_disabled_schedule_is_known_and_leaves_the_row_healthy() -> None:
    """An unmapped word makes the row unknown, and an operator who is told a model
    they deliberately unscheduled is `⚠ unknown` learns to ignore the column."""
    off = row(refresh=health("refresh_history_disabled"))
    assert off.refresh_known is True
    assert (off.refresh_failed, off.anomaly) == (False, False)
    assert "refresh" not in off.unknowns
    assert off.findings == ()
    assert off.health == fleet.HEALTH_OK
    assert off.to_dict()["refresh"]["state"] == "disabled"


def test_a_column_with_no_source_is_unknown() -> None:
    assert row(owner=None).owner_drift is None
    assert "owner" in row(owner=None).unknowns
    no_publish = row(journal=journal())
    assert no_publish.drift is None
    assert "drift" in no_publish.unknowns
    unreadable = row(journal=journal(status=fleet.SOURCE_UNAVAILABLE))
    assert unreadable.journal.known is False
    assert "activity" in unreadable.unknowns


def test_a_finding_sets_the_health_of_its_row() -> None:
    clean = row()
    assert (clean.health, clean.findings, clean.unknowns) == (fleet.HEALTH_OK, (), ())
    drifted = row(modified_utc=LATER)
    assert drifted.drift is True
    assert "drift" in drifted.findings
    assert drifted.health == fleet.HEALTH_WARN
    # Two clocks, seconds apart. Without tolerance every publish self-drifts.
    for seconds, drift in ((-1, False), (1, True)):
        skew = timedelta(seconds=fleet.DRIFT_SKEW_SECONDS + seconds)
        assert row(modified_utc=PUBLISHED + skew).drift is drift, seconds
    other = row(owner="someone.else@example.invalid")
    assert other.owner_drift is True
    assert "owner_drift" in other.findings
    assert row(owner="OPERATOR@example.invalid").owner_drift is False
    assert failing().refresh_failed is True
    assert failing().health == fleet.HEALTH_FAIL
    slow = row(refresh=health("refresh_history_anomaly"))
    assert (slow.anomaly, slow.health) == (True, fleet.HEALTH_WARN)
    # Fail over warn over unknown, and the worst row sorts first.
    assert fleet.worst_health([row(**BLIND), drifted]) == fleet.HEALTH_WARN
    assert fleet.worst_health([drifted, failing()]) == fleet.HEALTH_FAIL
    assert fleet.worst_health([clean]) == fleet.HEALTH_OK
    assert fleet.sort_rows([row(model="Alpha"), failing(model="Zed")])[0].model == "Zed"


def test_the_journal_joins_on_item_id_and_on_name_only_without_one() -> None:
    by_id = [event(), event(item_id="other", when=LATER)]
    assert joined(by_id, "item-sales").last_publish.item_id == "item-sales"
    # Publish `Sales`, delete it, publish a new `Sales`: the new item starts with
    # an empty history. A drift column on a deleted item is worse than none.
    recreated = joined([event(item_id="deleted-item")], "recreated-item")
    assert (recreated.last_activity, recreated.last_publish) == (None, None)
    # A sweep that recorded a name and no id must not be orphaned, but a model
    # name is display data, never a key on its own (ADR §6): one workspace only.
    unkeyed = [event(item_id="")]
    assert joined(unkeyed, "whatever").last_publish is not None
    elsewhere = "00000000-0000-0000-0000-0000000000d0"
    assert joined(unkeyed, "", workspace_id=elsewhere).last_activity is None
    # The last activity is the newest row of any action.
    view = joined([event(), event(**EXTERNAL, when=LATER)], "item-sales")
    assert view.last_activity.action == ACTION_REFRESH
    assert view.last_publish.action == ACTION_PUBLISH


def test_changed_only_counts_external_activity_inside_the_window() -> None:
    """The documented window is applied, not merely documented."""
    now = datetime.now(UTC)
    recent = row(journal=journal(last_activity=event(**EXTERNAL, when=now - DAY)))
    old = row(journal=journal(last_activity=event(**EXTERNAL, when=now - 90 * DAY)))
    assert recent.changed() is True
    assert old.changed() is False
    assert old.changed(180) is True
    # An `fs` row is never a changed row.
    assert row(journal=journal(last_activity=event(when=now))).changed() is False


def test_filters_union_and_say_when_nothing_could_answer_them() -> None:
    drifted, clean, blind = row(modified_utc=LATER), row(), row(**BLIND)
    both = fleet.Filters(drift=True, anomaly=True)
    assert fleet.apply_filters([drifted, clean], both) == [drifted]
    assert len(fleet.apply_filters([clean, row()], fleet.Filters())) == 2
    failed = fleet.Filters(failed=True)
    assert fleet.unanswered_filters([blind], failed) == ("failed",)
    assert fleet.unanswered_filters([blind, clean], failed) == ()


def test_stale_is_measured_from_the_last_refresh() -> None:
    now = datetime.now(UTC)
    recent = refresh.RefreshRun(
        id="1", state=refresh.STATE_OK, start_utc=now - 2 * HOUR, end_utc=now - HOUR
    )
    assert row(refresh=refresh.summarize([recent])).stale(1) is False
    assert row().stale(1) is True


def test_the_bottom_line_always_names_a_command() -> None:
    none = fleet.Filters()
    assert "fs logs" in fleet.next_command([failing()], none)
    assert "fs ws audit" in fleet.next_command([row(modified_utc=LATER)], none)
    assert fleet.next_command([row()], none).startswith("fs ")
    assert fleet.next_command([], none).startswith("fs connect")
    # Rows exist; the filter matched none. `fs connect` answers a different fault.
    failed = fleet.Filters(failed=True)
    line = fleet.next_command([], failed, scoped=4)
    assert "drop the filters" in line
    assert "fs connect" not in line
    # Bare `fs` is the start screen. The command with no filter is `fs blip`.
    cases = {"nothing matched": ([], 4), "no model": ([], None)}
    cases["every match clean"] = ([row()], None)
    for label, (board, scoped) in cases.items():
        line = fleet.next_command(board, failed, scoped=scoped)
        assert line.startswith("fs blip  —  "), label
        assert "whole board" not in line, label


def test_the_bottom_line_quotes_what_it_interpolates() -> None:
    """A model name reaches a shell prompt, so it leaves here as one argument."""
    line = fleet.next_command([failing(model="Sales; rm -rf ~")], fleet.Filters())
    # The scope survives as exactly one argument, semicolon and all.
    assert shlex.split(line) == ["fs", "logs", "acme/Sales; rm -rf ~", "--failed"]


def test_only_semantic_models_get_a_board_row() -> None:
    items = (
        ItemInfo(id="1", name="Sales", type="SemanticModel"),
        ItemInfo(id="2", name="Sales Overview", type="Report"),
    )
    assert [item.name for item in fleet.publishable_models(items)] == ["Sales"]
