"""`core/board.py` — the watch tree's model, proved without a tenant.

Nothing here starts an app, opens a socket, or draws a terminal: every glyph,
sort order and portal URL an operator reads is decided by a pure function.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from conftest import load_rest_fixture
from fabricsensei.core import board
from fabricsensei.core.refresh import (
    STATE_DISABLED,
    STATE_FAILED,
    STATE_OK,
    STATE_RUNNING,
    STATE_UNKNOWN,
    RefreshHealth,
    RefreshRun,
    parse_refresh_history,
    summarize,
)

WS = "00000000-0000-0000-0000-0000000000p0"
REPORT = board.TYPE_REPORT
UNKNOWN = "⚠ unknown"
#: A Tuesday morning, fixed: a pane that depends on the day the suite runs is
#: a pane nobody can change.
NOW = datetime(2026, 9, 8, 13, 0, tzinfo=UTC)
MIDDAY = datetime(2026, 9, 7, 12, 41, tzinfo=UTC)


def row(**overrides) -> board.ItemRow:
    """One item row, with only the field under test spelled out."""
    fields = {
        "name": "Sales",
        "type": board.TYPE_SEMANTIC_MODEL,
        "item_id": "dddddddd-1111-2222-3333-444444444444",
        "workspace": "prod",
        "workspace_id": WS,
        "profile": "acme",
        "state": STATE_OK,
        "ago": "2h ago",
    }
    fields.update(overrides)
    return board.ItemRow(**fields)


def report(name: str = "Overview", **kw) -> board.ItemRow:
    return row(name=name, type=REPORT, **{"item_id": "r1", **kw})


def health(name: str = "refresh_history", skip: int = 0):
    """The recorded history, through the one function the board uses."""
    return summarize(parse_refresh_history(load_rest_fixture(name)["value"][skip:]))


def schedule(name: str = "refresh_schedule") -> tuple[dict, ...]:
    return (load_rest_fixture(name),)


def pane(item=None, summary="recorded", plan="recorded", reports=()) -> dict[str, str]:
    """The model pane's lines as plain text, by label."""
    detail = board.build_model_detail(
        item or row(),
        health() if summary == "recorded" else summary,
        schedule() if plan == "recorded" else plan,
        None if reports is None else list(reports),
        NOW,
    )
    return values(detail)


def values(detail: board.ItemDetail) -> dict[str, str]:
    return {label: text.plain for label, text in detail.lines}


def links(text) -> list[str]:
    return [text.plain[s.start : s.end] for s in text.spans if "link" in str(s.style)]


# -- scope grammar and the type cycle -----------------------------------


def test_the_scope_grammar_is_client_workspace_item() -> None:
    for text in (None, "", "   "):
        assert board.parse_watch_scope(text) == board.WatchScope(), repr(text)
    assert not board.parse_watch_scope(None).any, "no scope is the whole fleet"
    parsed = {
        "acme": ("acme",),
        "acme/prod": ("acme", "prod"),
        "acme/prod/Sales": ("acme", "prod", "Sales"),
        " acme / prod ": ("acme", "prod"),
    }
    for text, parts in parsed.items():
        assert board.parse_watch_scope(text) == board.WatchScope(*parts), text
    # An empty side is a typo, not a wildcard, and nothing is below an item.
    for text in ("acme/", "/prod", "acme//Sales", "acme/prod/", " / ", "a/b/c/d"):
        with pytest.raises(board.BoardError):
            board.parse_watch_scope(text)
    scope = board.parse_watch_scope("acme/PROD/Sales")
    assert scope.matches_workspace("prod") and scope.matches_item("sales")
    assert not scope.matches_workspace("dev")
    # A scope that named no workspace must not match every workspace.
    unscoped = board.parse_watch_scope("acme")
    assert not unscoped.matches_workspace("prod")
    assert not unscoped.matches_item("Sales")


def test_the_type_cycle_is_locked_wraps_and_every_type_has_a_glyph() -> None:
    assert board.TYPE_CYCLE == (
        None,
        "SemanticModel",
        "Report",
        "PaginatedReport",
        "Dashboard",
        "Dataflow",
    )
    step, seen = None, []
    for _ in board.TYPE_CYCLE:
        step = board.next_type(step)
        seen.append(step)
    assert seen[-1] is None, "the cycle must return to `all`"
    assert seen[:-1] == list(board.TYPE_CYCLE[1:])
    # `t` is a key on a screen, and a screen has nowhere to put a traceback.
    assert board.next_type("Lakehouse") is None
    for item_type in board.TYPE_CYCLE[1:]:
        glyph = board.type_glyph(item_type)
        assert glyph != board.TYPE_GLYPH_OTHER and len(glyph) == 1, item_type
    # An unmapped type is listed with a neutral dot, never hidden.
    assert board.type_glyph("Lakehouse") == board.TYPE_GLYPH_OTHER
    assert board.type_glyph("") == board.TYPE_GLYPH_OTHER


# -- glyphs and row text ------------------------------------------------


def test_a_model_carries_its_refresh_state_as_a_one_cell_glyph() -> None:
    cases = [
        ({"state": STATE_OK}, "✓"),
        ({"state": STATE_FAILED}, "✗"),
        ({"state": STATE_RUNNING}, "…"),
        ({"state": STATE_DISABLED}, "○"),
        ({"state": STATE_UNKNOWN}, "⚠"),
        ({"state": None}, "⚠"),  # never refreshed is an answer, not a blank
        ({"state": STATE_OK, "state_read": False}, "⚠"),  # unread is never healthy
        # A report has no state, but it keeps the cell or the names stop lining up.
        ({"type": REPORT, "state": None}, " "),
    ]
    for fields, glyph in cases:
        assert board.state_glyph(row(**fields)) == glyph, fields
    assert row(state=STATE_FAILED).failed
    assert not row(state=STATE_FAILED, state_read=False).failed
    assert not row(type=REPORT, state=STATE_FAILED).failed, "only a read model fails"
    assert row(modified_utc=NOW).modified_utc == NOW


def test_a_row_reads_state_type_name_age_owner() -> None:
    owned = row(owner="operator@example.invalid")
    assert board.row_text(owned) == "✓ ◆ Sales  2h ago  operator"
    assert board.row_text(row(state=STATE_DISABLED)).startswith("○ ◆ ")
    assert board.row_text(report("Sales Overview")) == "  ▤ Sales Overview  2h ago"
    assert board.row_text(row(owner=None)).endswith("2h ago"), "omitted, not guessed"
    # Three parts, so the hyperlink covers the name and stops there.
    assert board.row_parts(row(owner="a@b.invalid")) == (
        "✓ ◆ ",
        "Sales",
        "  2h ago  a",
    )
    text = board.row_text(row(name="Finance " + ("x" * 40) + " Reporting"))
    assert "…" in text and "Reporting" in text, "a long name loses its middle"
    assert text.startswith("✓ ◆ Finance")


def test_a_tenant_name_cannot_paint_the_tree_or_the_pane() -> None:
    """Control characters are stripped and markup is escaped at the boundary;
    the renderer parses it back, so `[red]` stays five characters."""
    nasty = "Sa\x1b[31mles [red]"
    text = board.row_text(row(name=nasty))
    assert "\x1b" not in text
    assert "\\[red]" in text
    item = report(nasty, owner="ev\x1bil@example.invalid")
    body = board.detail_text(board.build_report_detail(item, None, NOW))
    assert "\x1b" not in body.plain
    assert "[red]" in body.plain
    assert "\\[red]" not in body.plain


def test_workspace_and_profile_rows_count_only_what_was_read() -> None:
    cases = [
        ({}, "prod"),  # collapsed: it made no call, so it has no count
        ({"failed": 2}, "prod  2 ✗"),
        ({"failed": 0}, "prod"),
        ({"unread": 3}, "prod  ⚠ 3 unread"),
        ({"failed": 1, "unread": 2}, "prod  1 ✗  ⚠ 2 unread"),
    ]
    for counts, want in cases:
        assert board.workspace_text("prod", **counts) == want, counts
    rows = [
        row(state=STATE_FAILED),
        row(name="Ops", state=STATE_OK),
        row(name="Blind", state_read=False),
        report(state=None),
    ]
    assert board.failed_models(rows) == 1
    assert board.unread_models(rows) == 1
    text = board.profile_text("acme", "operator@example.invalid")
    assert text.startswith("acme  ·  ") and "operator@example.invalid" in text
    assert "unknown" in board.profile_text("acme", "")


def test_rows_sort_by_name_and_filter_by_name_and_type() -> None:
    rows = [
        row(name="zebra", type=REPORT, item_id="1"),
        row(name="Alpha", item_id="2"),
        row(name="beta", type=board.TYPE_DASHBOARD, item_id="3"),
    ]
    # One flat run per workspace, as the portal lists it: no grouping by type.
    assert [item.name for item in board.sort_rows(rows)] == ["Alpha", "beta", "zebra"]
    twins = [row(item_id="b"), row(item_id="a")]
    assert [item.item_id for item in board.sort_rows(twins)] == ["a", "b"]
    rows = [row(name="Sales"), row(name="Sales Overview"), row(name="Finance")]
    assert len(board.name_filter(rows, "sal")) == 2
    assert len(board.name_filter(rows, "OVERVIEW")) == 1
    assert board.name_filter(rows, "") == rows
    assert board.name_filter(rows, None) == rows
    rows = [row(), report()]
    assert len(board.type_filter(rows, REPORT)) == 1
    assert len(board.type_filter(rows, "semanticmodel")) == 1
    assert board.type_filter(rows, None) == rows


def test_portal_links_go_to_the_item_or_fall_back_to_the_workspace() -> None:
    home = f"https://app.powerbi.com/groups/{WS}"
    assert board.portal_url(WS) == home
    tails = {
        "SemanticModel": "datasets/i1/details",
        "Report": "reports/i1",
        "PaginatedReport": "rdlreports/i1",
        "Dashboard": "dashboards/i1",
        "Dataflow": "dataflows/i1",
    }
    for item_type, tail in tails.items():
        assert board.portal_url(WS, item_type, "i1").endswith(tail), item_type
    # A wrong deep link lands on an error page; the workspace page never does.
    assert board.portal_url(WS, "Lakehouse", "i1") == home
    assert board.portal_url(WS, "Report", "") == home
    assert report().url == f"{home}/reports/r1"
    url = board.portal_url("ws/../evil", "Report", "id?x=1&y=2")
    assert "ws%2F..%2Fevil" in url, "an id cannot leave its segment"
    assert "id%3Fx%3D1%26y%3D2" in url
    assert url.count("?") == 0
    # "My workspace" is `groups/me` in the portal, never its id (dogfood gap
    # 19). The row carries it, so every link of the row agrees.
    me = "https://app.powerbi.com/groups/me"
    assert board.portal_url(WS, personal=True) == me
    assert board.portal_url(WS, "Report", "i1", personal=True) == f"{me}/reports/i1"
    assert report(personal=True).url == f"{me}/reports/r1"


def test_reports_are_joined_to_a_model_by_id_and_never_by_name() -> None:
    """Two items in one workspace may share a name, and a join on a name gives
    one team's report to another team's model."""
    model, twin = row(item_id="m1"), row(item_id="m2")
    mine = report(dataset_id="m1")
    theirs = report("Ledger", item_id="r2", dataset_id="m2")
    rows = [model, twin, mine, theirs]
    assert board.reports_on(rows, "m1") == [mine]
    assert board.parent_model(rows, mine) is model
    assert board.parent_model(rows, theirs) is twin
    orphan = report("Ledger")
    assert board.parent_model([model], orphan) is None, "no join, no guess"
    assert board.reports_on([orphan], "") == []
    assert board.reports_on([model], "m1") == [], "an empty list, not a missing answer"


# -- the detail pane ----------------------------------------------------


def test_a_model_pane_is_eight_rows_in_the_locked_order() -> None:
    """ADR 0003 §4: `started` at row 2, `portal` last. The order freezes when
    `fs show` ships; after that rows are appended, never reordered."""
    item = row(item_id="m1", owner="sarah@example.invalid")
    reports = [report(dataset_id="m1"), report("Detail", item_id="r2", dataset_id="m1")]
    detail = board.build_model_detail(item, health(), schedule(), reports, NOW)
    assert detail.labels == board.MODEL_LABELS
    assert detail.labels == (
        "state",
        "started",
        "runs",
        "next",
        "owner",
        "reports",
        "failure",
        "portal",
    )
    shown = values(detail)
    state = shown["state"]
    assert state.startswith("✓ ok · ") and "(2h ago)" in state
    assert state.endswith(" · 6m31s")
    assert shown["started"] == "schedule"
    # One failure then one success: one point, so the lowest step. The failure
    # is not plotted as a fast refresh.
    assert shown["runs"] == "▁"
    assert shown["next"] == "2026-09-09 06:00 EDT", "the tenant's own zone"
    assert shown["owner"] == "sarah@example.invalid", "the full UPN: a pane has room"
    assert shown["failure"] == "—"
    lines = dict(detail.lines)
    assert lines["portal"].plain == item.url
    assert item.url in str(lines["portal"].style)
    assert lines["reports"].plain == "Overview, Detail"
    assert links(lines["reports"]) == ["Overview", "Detail"]
    assert reports[0].url in str(lines["reports"].spans[0].style)
    assert pane()["reports"] == "none", "zero reports is a word, not an unknown"


def test_started_maps_the_tenants_refresh_type() -> None:
    """A type this version cannot map is still shown: it is the tenant's fact."""
    words = {
        "Scheduled": "schedule",
        "ViaApi": "api",
        "ViaEnhancedApi": "api",
        "OnDemand": "on demand",
        "ViaXmlaEndpoint": "xmla",
        "SomethingNew": "somethingnew",
        "": UNKNOWN,
    }
    for refresh_type, word in words.items():
        run = RefreshRun(id="1", state=STATE_OK, refresh_type=refresh_type)
        shown = pane(summary=RefreshHealth(latest=run, runs=1))
        assert shown["started"] == word, refresh_type


def test_a_failed_or_disabled_model_says_why_in_the_pane() -> None:
    failed_row = row(state=STATE_FAILED)
    shown = pane(failed_row, health(skip=1))
    assert shown["failure"] == "ModelRefreshFailed", "the tenant's own reason"
    assert shown["state"].startswith("✗ failed · ")
    run = RefreshRun(id="1", state=STATE_FAILED, status="Failed")
    only_failed = RefreshHealth(latest=run, states=(STATE_FAILED,), runs=1)
    shown = pane(failed_row, only_failed)
    assert shown["runs"] == "—", "no success to plot"
    assert shown["failure"] == board.NO_REASON, 'not "—": that reads as nothing wrong'
    # `○`, never `⚠`: a setting somebody chose is not a thing to warn about.
    shown = pane(row(state=STATE_DISABLED), health("refresh_history_disabled"))
    assert shown["state"] == shown["next"] == "○ schedule off"
    assert pane(plan=schedule("refresh_schedule_disabled"))["next"] == "○ schedule off"


def test_what_would_not_read_is_unknown_in_the_pane_and_never_a_claim() -> None:
    # `○ schedule off` is earned by `enabled: false` only. A `403` on the
    # endpoint says nothing about whether a schedule exists (ADR 0001 §6).
    assert pane(plan=None)["next"] == UNKNOWN
    shown = pane(row(state=None), summarize(()))
    assert (shown["state"], shown["runs"]) == ("⚠ never", "never refreshed")
    # One closed endpoint is three unknowns and two facts, not an empty pane.
    shown = pane(row(state_read=False, owner="sarah@example.invalid"), None)
    assert shown["state"] == shown["runs"] == shown["failure"] == UNKNOWN
    assert shown["owner"] == "sarah@example.invalid"
    assert shown["next"] == "2026-09-09 06:00 EDT"
    shown = pane(row(owner=None), reports=None)
    assert shown["owner"] == shown["reports"] == UNKNOWN


def test_a_moment_today_is_a_clock_time_and_an_older_one_carries_its_date() -> None:
    assert board.when_text(NOW, now=NOW) == NOW.astimezone().strftime("%H:%M")
    older = NOW - timedelta(days=3)
    stamp = older.astimezone().strftime("%m-%d %H:%M")
    assert board.when_text(older, now=NOW) == stamp
    assert board.when_text(None, now=NOW) == ""


def test_a_report_pane_names_its_model_when_the_workspace_can() -> None:
    model = row(item_id="m1")
    item = report(
        dataset_id="m1",
        ago="4h ago",
        modified_utc=datetime(2026, 9, 5, 14, 0, tzinfo=UTC),
        owner="sarah@example.invalid",
    )
    detail = board.build_report_detail(item, model, NOW)
    assert detail.labels == board.REPORT_LABELS == ("model", "modified", "link")
    rendered = values(detail)
    assert rendered["model"] == "Sales"
    assert "(4h ago)" in rendered["modified"]
    assert rendered["modified"].endswith(" · by sarah@example.invalid")
    assert rendered["link"] == item.url
    # The model name is one link and the whole of its line, so it carries the
    # style rather than a span; `detail_text` turns that into a span.
    assert model.url in str(dict(detail.lines)["model"].style)
    assert links(board.detail_text(detail)) == ["Overview", "Sales"]

    rendered = values(board.build_report_detail(report(ago=""), None, NOW))
    assert rendered["model"] == UNKNOWN
    assert rendered["modified"] == "⚠ unknown · by ⚠ unknown", "unknown, not blank"
    # A label whose value is always `⚠ unknown` teaches nobody to read it.
    others = (board.TYPE_PAGINATED_REPORT, board.TYPE_DASHBOARD, board.TYPE_DATAFLOW)
    for item_type in (*others, "Lakehouse"):
        detail = board.build_report_detail(row(name="Thing", type=item_type), None, NOW)
        assert detail.labels == board.OTHER_LABELS == ("modified", "link"), item_type


# -- one object, two renderings -----------------------------------------


def test_the_pane_and_the_board_agree_on_state_for_the_same_read() -> None:
    """Both go through `core.refresh.summarize` on one `list_refreshes` read, so
    a model cannot be `✓` in the tree and something else in the pane."""
    from fabricsensei.cli import status as status_cli
    from fabricsensei.core import fleet

    summary = health()
    item = row(state=summary.state, ago="2h ago")
    detail = board.build_model_detail(item, summary, schedule(), [], NOW)
    board_row = fleet.BoardRow(
        profile="acme",
        workspace="prod",
        workspace_id=WS,
        model="Sales",
        refresh=summary,
        refresh_status=fleet.SOURCE_READ,
    )
    assert detail.state == item.state == summary.state == STATE_OK
    assert board.state_glyph(item) == "✓"
    assert status_cli.refresh_cell(board_row).startswith("✓ ")
    assert values(detail)["state"].startswith("✓ ok")


def test_the_pane_is_a_contract_and_a_body_of_fixed_lines() -> None:
    """`to_dict` is written by the same code that draws the screen, so `fs show
    --json` cannot start by guessing what the pane meant (ADR 0002 §7)."""
    item = row(owner="sarah@example.invalid")
    detail = board.build_model_detail(item, health(), schedule(), [], NOW)
    payload = detail.to_dict()
    assert payload["name"] == "Sales"
    assert payload["type"] == "SemanticModel"
    assert payload["workspace"] == "prod"
    assert payload["state"] == STATE_OK
    assert payload["state_read"] is True
    assert [line["label"] for line in payload["lines"]] == list(board.MODEL_LABELS)
    assert payload["lines"][4]["value"] == "sarah@example.invalid"
    assert all(isinstance(line["value"], str) for line in payload["lines"])

    body = board.detail_text(detail)
    lines = body.plain.splitlines()
    assert lines[:2] == ["Sales", "◆ SemanticModel · prod"]
    assert lines[2].startswith("state     ")
    assert [line[:10].strip() for line in lines[2:]] == list(board.MODEL_LABELS)
    assert links(body) == ["Sales", item.url], "the title and the portal row only"
    assert board.detail_text(None).plain == board.EMPTY_PANE, "says what to press"


# -- the watch set and the poll clock -----------------------------------


def test_the_watch_set_narrows_the_board_and_counts_ids() -> None:
    linked = {"prod": "ws-1", "dev": "ws-2", "uat": "ws-3"}
    # An empty set means every linked workspace: no schema bump (ADR 0002 §4).
    assert board.watch_map({}, linked) == linked
    assert board.watch_map(None, linked) == linked
    assert board.watch_map({"prod": "ws-1"}, linked) == {"prod": "ws-1"}
    cases = [
        ({}, linked, "watch: linked"),
        ({"prod": "ws-1"}, linked, "watch: 1 of 3"),
        # A name is not an identity: two names for one workspace are one.
        ({"prod": "ws-1", "live": "ws-1"}, {"prod": "ws-1"}, "watch: 1 of 1"),
        # A watched workspace that is not linked still counts, so the
        # denominator is what the profile knows about, never `len(linked)`.
        ({"uat": "ws-9"}, {"prod": "ws-1"}, "watch: 1 of 2"),
    ]
    for watch, known, want in cases:
        assert board.watch_text(watch, known) == want, watch


def test_the_poll_clock_shows_one_state_at_a_time_in_priority_order() -> None:
    def local(moment: datetime) -> str:
        return moment.astimezone().strftime("%H:%M")

    later = MIDDAY + timedelta(minutes=10)
    status = board.PollStatus(polled=MIDDAY, next_poll=later)
    assert status.state == board.POLL_LIVE
    assert status.paused is False
    assert status.text == f"● live · polled {local(MIDDAY)} · next {local(later)}"
    assert "next —" in board.PollStatus(polled=MIDDAY).text, "no invented time"
    # The order is not a preference: a signed-out session makes the throttle
    # irrelevant, and a throttle makes the local budget irrelevant.
    wrong = {"auth_required": True, "throttled_until": MIDDAY, "budget_until": MIDDAY}
    cases = [
        (board.POLL_SIGN_IN, "⚠ sign-in needed"),
        (board.POLL_THROTTLED, "⏸ throttled · retry"),
        (board.POLL_BUDGET, "⏸ budget · resumes"),
    ]
    for (state, opening), dropped in zip(cases, list(wrong), strict=False):
        status = board.PollStatus(polled=MIDDAY, **wrong)
        assert status.state == state, state
        assert status.paused is True
        assert status.text.startswith(opening), state
        assert "live" not in status.text
        del wrong[dropped]
