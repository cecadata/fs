"""`fs logs` — the Logs screen on the activity journal (ADR 0003 §6).

Every test reads a throwaway journal in a throwaway config home, and drives the
screen with Textual's headless pilot. The one read of a tenant is `R`, and it
goes to the recorded transport (`httpx.MockTransport`). No socket is opened.
"""

from __future__ import annotations

import io
import json
import shutil
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from conftest import FIXTURE_TOKEN, load_rest_fixture, screen_text, settle, tap
from fabricsensei.cli.activity import DEFAULT_LIMIT
from fabricsensei.cli.screens import host, logs
from fabricsensei.cli.tokens import NONE_DASH
from fabricsensei.core import activity, radar
from fabricsensei.core import budget as budget_ledger
from fabricsensei.core import sweep as sweep_port
from fabricsensei.core.config import state_path
from fabricsensei.core.profiles import Profile, ProfileStore
from fabricsensei.core.state import state
from fabricsensei.fabric import estate as estate_port
from fabricsensei.fabric.client import (
    DEFAULT_CALL_LIMIT,
    AuthRequiredError,
    FabricClient,
)

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
SIZE = (160, 44)
NOW = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
#: The recorded refresh history ends on 2026-08-28. The clock sits just after.
SWEEP_NOW = datetime(2026, 8, 29, 12, 0, tzinfo=UTC)

TENANT = "11111111-2222-3333-4444-555555555555"
DEV_WS = "00000000-0000-0000-0000-0000000000d0"
PROD_WS = "00000000-0000-0000-0000-0000000000p0"
#: A workspace id that no `workspace_map` holds.
LOST_WS = "00000000-0000-0000-0000-0000000000x9"
SALES = "dddddddd-1111-2222-3333-444444444444"
STOCK = "dddddddd-1111-2222-3333-555555555555"
#: A point on the `action` header: the third column of the table.
ACTION_HEADER = (14, 0)
ITEMS = load_rest_fixture("items")


# -- helpers ------------------------------------------------------------


@pytest.fixture
def home(config_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The fixture profiles in a throwaway home: acme (dev, prod) and beta."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    return config_home


@pytest.fixture
def estate(home: Path, estate_client):
    """The fixture profiles, reading recorded responses."""
    return estate_client


def profiles() -> list[Profile]:
    return list(ProfileStore.load().profiles.values())


def event(
    action: str = activity.ACTION_REFRESH,
    *,
    days: float = 1.0,
    profile: str = "acme",
    ws: str = PROD_WS,
    model: str | None = "Sales",
    item: str = SALES,
    who: str | None = None,
    source: str = activity.SOURCE_EXTERNAL,
    result: str = "ok",
    detail: dict | None = None,
) -> activity.Event:
    """One synthetic journal row, `days` before `NOW`."""
    if detail is None and action == activity.ACTION_REFRESH:
        detail = {
            "basis": activity.BASIS_REFRESH_HISTORY,
            "result": result,
            "duration_s": 192,
        }
    return activity.Event(
        profile=profile,
        tenant_id=TENANT,
        workspace_id=ws,
        action=action,
        source=source,
        when=NOW - timedelta(days=days),
        model=model,
        item_id=item,
        who=who,
        detail=detail or {},
    )


def write(*events: activity.Event) -> None:
    for row in events:
        if row.source == activity.SOURCE_FS:
            activity.record(row)
    activity.ingest_external(
        [row for row in events if row.source == activity.SOURCE_EXTERNAL]
    )


def raw_row(row: activity.Event, **changes: object) -> None:
    """Write one row past the write guard, as a hand edit would."""
    columns = [
        "when", "profile", "tenant_id", "workspace_id", "model", "item_id",
        "action", "source", "who", "detail",
    ]
    values = {**dict(zip(columns, row.row(), strict=True)), **changes}
    with state() as connection:
        connection.execute(
            activity._INSERT.format(conflict=""), [values[c] for c in columns]
        )
        connection.commit()


def a_week() -> list[activity.Event]:
    """A small timeline: refreshes, a failure, a publish by `fs`, a person,
    and one views row in each scope. A views row never shows or counts."""
    views = activity.ACTION_VIEWS
    return [
        event(days=0.1, who="schedule"),
        event(days=1.1, who="schedule", result="failed"),
        event(days=2.1, model="Stock", item=STOCK),
        event(
            activity.ACTION_PUBLISH,
            days=3,
            source=activity.SOURCE_FS,
            who="ana@example.invalid",
            detail={"verify": "ok"},
        ),
        event(
            activity.ACTION_PERMISSION,
            days=4,
            ws=DEV_WS,
            model="Budget",
            item="eeeeeeee-1111-2222-3333-444444444444",
            who="ben@example.invalid",
            detail={"basis": "configuredBy"},
        ),
        event(
            views,
            days=0.01,
            model="Sales report",
            who="cara@example.invalid",
            detail={"count": 34, "window": "7d", "result": "failed"},
        ),
        event(views, days=0.02, ws=DEV_WS, detail={"count": 4}),
        event(views, days=0.03, profile="beta", detail={"count": 5}),
    ]


def app(clock=lambda: NOW) -> host.ScreenApp:
    return host.ScreenApp(lambda: logs.LogsScreen(profiles(), clock=clock))


def drawn(widget) -> str:
    """What a widget shows, as plain text."""
    console = Console(file=io.StringIO(), width=120, color_system=None)
    console.print(widget.content)
    return console.file.getvalue()


def hint(screen) -> str:
    return drawn(screen.query_one("#l-hint"))


def pane(screen) -> str:
    return drawn(screen.query_one(logs.EventView))


def table_rows(screen) -> list[list[str]]:
    table = screen.query_one(logs.EventTable)
    return [
        [cell.plain.strip() for cell in table.get_row_at(n)]
        for n in range(table.row_count)
    ]


def estate_of() -> radar.Estate:
    return logs.skeleton(profiles())


def rows_of(scope: radar.Scope = radar.ALL) -> list[logs.Row]:
    return logs.rows_in(estate_of(), scope, logs.load(profiles(), NOW))


def frame(scope: radar.Scope = radar.ALL) -> list[str]:
    """The lines of the frame, with its border cut off."""
    text = logs.head(estate_of(), scope, rows_of(scope), NOW).plain
    return [line.strip("│ ") for line in text.splitlines()]


def layout(screen) -> tuple[int, int, int, int, int]:
    """Where the moving parts sit: scope list, table, pane, frame, hint."""
    return (
        screen.query_one(logs.LogScopes).region.y,
        screen.query_one(logs.EventTable).region.y,
        screen.query_one(logs.EventView).region.y,
        screen.query_one("#l-headbox").region.height,
        screen.query_one("#l-hint").region.y,
    )


async def to_row(pilot, n: int) -> None:
    """Put the table cursor on row `n`, with no key."""
    pilot.app.screen.query_one(logs.EventTable).move_cursor(row=n)
    await settle(pilot)


async def press_r(pilot) -> str:
    """`R`, the whole sweep, and the status line it left."""
    await tap(pilot, "R")
    return hint(pilot.app.screen)


def clean_slate(estate) -> None:
    """Drop the journal, the budget and the cache, and what the transport saw."""
    for leftover in state_path().parent.glob(state_path().name + "*"):
        leftover.unlink()
    estate.requests.clear()
    estate.scripted.clear()


@pytest.fixture
def no_rest(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """A transport that fails on any request, and the requests it saw."""
    seen: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        raise AssertionError(f"the screen sent {request.method} {request.url.path}")

    def opener(profile, *, fresh=False, cached_only=False, token_provider=None):
        return FabricClient(
            profile,
            fresh=fresh,
            cached_only=cached_only,
            token_provider=token_provider or (lambda: FIXTURE_TOKEN),
            transport=httpx.MockTransport(refuse),
        )

    monkeypatch.setattr(estate_port, "open_client", opener)
    return seen


# -- the frame and the window -------------------------------------------


def test_the_frame_counts_its_scope_and_never_a_views_row(home: Path) -> None:
    write(*a_week())
    assert len(activity.query(limit=None)) == 8
    assert activity.ACTION_VIEWS not in {row.action for row in rows_of()}
    estate = estate_of()
    everything = frame()
    for words in ("fs · logs", "L O G S", "every client"):
        assert words in "\n".join(everything)
    # ana and ben. `schedule` is not a person, and cara only viewed.
    assert {"5  events", "1  failed", "2  people", "2h  newest"} <= set(everything)
    prod = frame(estate.find("acme", "prod"))
    assert "A C M E" in "\n".join(prod) and "prod" in "\n".join(prod)
    assert "4  events" in prod
    assert "1  events" in frame(estate.find("acme", "dev"))
    empty = frame(estate.find("beta"))
    assert "no activity" in "\n".join(empty) and "events" not in "\n".join(empty)
    assert len(empty) == len(everything), "an empty scope keeps the frame height"
    floor = logs.head(estate, radar.ALL, rows_of(), NOW).split("\n")[-1]
    red = [span for span in floor.spans if str(span.style) == logs.KPI_BAD]
    # One failed refresh of three: a third of the 26 cells.
    assert sum(span.end - span.start for span in red) == 9


async def test_the_screen_reads_30_days_with_no_row_cap(home: Path) -> None:
    """More rows than the `fs logs` limit, and one that is too old."""
    many = DEFAULT_LIMIT + 25
    write(*(event(days=0.2 + n * 0.3) for n in range(many)))
    write(event(days=31, model="Old", item=STOCK))
    write(event(days=29.9, model="Edge", item=STOCK))
    models = {row.model for row in rows_of()}
    assert len(rows_of()) == many + 1 > DEFAULT_LIMIT
    assert "Old" not in models and "Edge" in models
    assert f"{many + 1}  events" in frame()
    async with app().run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        assert screen.query_one(logs.EventTable).row_count == many + 1
        assert "Old" not in {row[3] for row in table_rows(screen)}


# -- the table, the scope list and the pane -----------------------------


async def test_the_screen_shows_a_week_and_sorts_it(home: Path) -> None:
    write(*a_week())
    async with app().run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        table = screen.query_one(logs.EventTable)
        assert [str(c.label).split()[0] if str(c.label) else "" for c in
                table.columns.values()] == ["", "when", "action", "model", "who"]
        assert table_rows(screen) == [
            ["✓", "2h", "refresh", "Sales", "schedule"],
            ["✗", "1d", "refresh", "Sales", "schedule"],
            ["✓", "2d", "refresh", "Stock", ""],
            ["•", "3d", "publish", "Sales", "ana"],
            ["•", "4d", "permission", "Budget", "ben"],
        ]
        scopes = drawn(screen.query_one(logs.LogScopes)).splitlines()
        assert [line.split() for line in scopes if line.strip()] == [
            ["All", "clients", "5"],
            ["acme", "5"],
            ["dev", "1"],
            ["prod", "4"],
            ["beta"],
        ]
        find = screen.estate.find
        assert screen.counts == {
            radar.ALL: 5,
            find("acme"): 5,
            find("acme", "dev"): 1,
            find("acme", "prod"): 4,
            find("beta"): 0,
        }
        for scope in screen.estate.scopes():
            in_scope = logs.rows_in(screen.estate, scope, screen.all_rows)
            assert activity.ACTION_VIEWS not in {row.action for row in in_scope}

        # The pane: six rows, and one of the two source words.
        words = [line.split()[0] for line in pane(screen).splitlines() if line.split()]
        known = {"when", "who", "source", "model", "where", "change", "data"}
        assert [word for word in words if word in known] == [
            "when", "who", "source", "model", "where", "change",
        ]
        assert "⚠ inferred from the tenant" in pane(screen)
        assert "acme › prod" in pane(screen)
        assert "ok · took 3m12s" in pane(screen)
        assert "simulated" not in pane(screen)
        # The cell and the pane say `schedule`. It is not a person.
        assert "schedule" in pane(screen) and "Only schedule" not in pane(screen)
        await to_row(pilot, 1)
        assert "✗ refresh" in pane(screen)
        assert "failed · took 3m12s" in pane(screen)
        assert "https://" not in pane(screen)
        await to_row(pilot, 3)
        assert "fs · exact" in pane(screen)
        assert "ana@example.invalid" in pane(screen)
        assert "inferred" not in pane(screen)

        # A header click sorts, a second click reverses. `r` and `s` do too.
        assert (table.sort_col, table.reverse) == (1, True)
        await pilot.click(logs.EventTable, offset=ACTION_HEADER)
        await settle(pilot)
        assert (table.sort_col, table.reverse) == (2, False)
        assert table_rows(screen)[0][2] == "permission"
        assert "sorted by action ▲" in hint(screen)
        await pilot.click(logs.EventTable, offset=ACTION_HEADER)
        await settle(pilot)
        assert (table.sort_col, table.reverse) == (2, True)
        assert table_rows(screen)[-1][2] == "permission"
        await tap(pilot, "r")
        assert [row[2] for row in table_rows(screen)] == [
            "permission", "publish", "refresh", "refresh", "refresh",
        ]
        await tap(pilot, "s")
        assert (table.sort_col, table.reverse) == (3, False)
        assert [row[3] for row in table_rows(screen)] == [
            "Budget", "Sales", "Sales", "Sales", "Stock",
        ]


async def test_a_workspace_id_never_shows_anywhere_on_the_screen(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logs.webbrowser, "open", lambda url: None)
    write(event(days=1, ws=LOST_WS, model="Ghost", item=STOCK), event(days=2))
    where = {row.model: row.where for row in rows_of()}
    assert where == {"Sales": "acme › prod", "Ghost": f"acme › {NONE_DASH}"}
    async with app().run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen

        def everything() -> str:
            return "".join(drawn(widget) for widget in screen.query("Static")) + (
                "".join(" ".join(row) for row in table_rows(screen))
            )

        assert f"acme › {NONE_DASH}" in pane(screen)
        said = set()
        for key in ("enter", "o", "c", "escape", "down", "enter", "o", "c"):
            await tap(pilot, key)
            said.add(hint(screen).split()[1])
            for raw in (LOST_WS, PROD_WS, DEV_WS, STOCK, SALES, TENANT):
                assert raw not in everything(), key
        assert {"opened", "copied"} <= said, "the walk did open and copy"


async def test_copy_says_copied_only_when_the_system_clipboard_took_it(
    home: Path, monkeypatch: pytest.MonkeyPatch, system_clipboard: list[str]
) -> None:
    """#184: OSC 52 alone is no proof, and no copy at all says so."""
    from fabricsensei.cli.screens import clipboard

    write(event(days=1))
    async with app().run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        url = screen.query_one(logs.EventView).row.url
        await tap(pilot, "enter", "c")
        assert system_clipboard == [url]
        assert hint(screen).strip() == "› copied the link to Sales"
        monkeypatch.setattr(clipboard, "system_copy", lambda text: False)
        await tap(pilot, "c")
        said = hint(screen).strip()
        assert said == "› sent to the terminal clipboard · paste to check"
        monkeypatch.setattr(clipboard, "osc52", lambda app, text: False)
        await tap(pilot, "c")
        assert hint(screen).strip() == "› could not copy"


# -- the filters, and nothing moves --------------------------------------


async def test_m_and_p_filter_esc_clears_and_nothing_moves(home: Path) -> None:
    write(*a_week())
    async with app().run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        table = screen.query_one(logs.EventTable)
        scopes = screen.estate.scopes()
        first = layout(screen)
        frame_y = screen.query_one("#l-headbox").region.y
        assert frame_y == table.region.y - 2
        assert frame_y == screen.query_one(logs.EventView).region.y

        async def walk_every_scope(filtered: bool) -> None:
            """Every scope, empty ones too: no part of the screen moves."""
            screen.action_to_scope()
            seen = set()
            for _ in scopes:
                screen.query_one(logs.LogScopes).action_move(1)
                screen.refill()
                await settle(pilot)
                assert layout(screen) == first, screen.scope
                assert (screen.only is not None) is filtered
                seen.add(screen.scope)
            assert seen == set(scopes)
            screen.action_to_table()
            await settle(pilot)

        await walk_every_scope(filtered=False)
        assert screen.counts[screen.estate.find("beta")] == 0, "an empty scope"

        screen.action_to_pane()
        await settle(pilot)
        await tap(pilot, "m")
        assert {row[3] for row in table_rows(screen)} == {"Sales"}
        assert table.row_count == 3
        assert "only Sales" in drawn(screen.query_one("#l-bar"))
        assert table.has_focus
        assert layout(screen) == first
        await walk_every_scope(filtered=True)
        await tap(pilot, "escape")
        assert table.row_count == 5
        assert screen.only is None
        assert table.has_focus, "the first esc clears the filter and stays put"
        assert pilot.app.return_code is None

        await to_row(pilot, 3)
        screen.action_to_pane()
        await settle(pilot)
        await tap(pilot, "p")
        assert table_rows(screen) == [["•", "3d", "publish", "Sales", "ana"]]
        await tap(pilot, "escape")
        assert table.row_count == 5

        # No who, and `schedule`: neither is a person, so `p` does nothing.
        for n, who in ((2, ""), (0, "schedule")):
            await to_row(pilot, n)
            assert table_rows(screen)[n][4] == who
            screen.action_to_pane()
            await settle(pilot)
            await tap(pilot, "p")
            assert screen.only is None, who
            assert [label for label, _, _ in logs.actions_for(rows_of()[n])] == [
                "Open in portal", "Copy link", "Only this model", "Back",
            ]


async def test_quick_scope_moves_make_one_fill(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(*a_week())
    # The real delay is shorter than three key presses on a slow runner: the
    # timer then fires between the last key and the assert. A longer delay
    # keeps the rule (the timer starts again on every move) and drops the race.
    monkeypatch.setattr(logs, "FILL_DELAY", 0.6)
    async with app().run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        table = screen.query_one(logs.EventTable)
        screen.action_to_scope()
        await settle(pilot)
        fills: list[int] = []
        fill = table.fill

        def counted(rows, now, keep=None) -> None:
            fills.append(len(rows))
            fill(rows, now, keep)

        monkeypatch.setattr(table, "fill", counted)
        frames = set()
        for _ in range(3):  # All → acme → dev → prod, with no rest between
            await pilot.press("down")
            frames.add(drawn(screen.query_one("#l-headbox")))
        assert fills == [], "no fill while the cursor moves"
        assert len(frames) == 3, "the frame follows every step at once"
        await pilot.pause(logs.FILL_DELAY * 2)
        assert fills == [4], "one fill, for the scope the cursor rests on"
        assert table.row_count == 4
        # Entering the table fills it for the scope at once.
        await pilot.press("up", "right")
        assert screen.scope == screen.estate.find("acme", "dev")
        assert table_rows(screen) == [["•", "4d", "permission", "Budget", "ben"]]


# -- zero tenant calls --------------------------------------------------


async def test_opening_and_walking_every_key_makes_zero_rest_calls(
    home: Path, no_rest: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(logs.webbrowser, "open", opened.append)
    write(*a_week())
    start = datetime(2000, 1, 1, tzinfo=UTC)
    async with app().run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        table = screen.query_one(logs.EventTable)
        scopes = set()
        await tap(
            pilot,
            # the table, the sorts, the pane and every action in it
            "down", "j", "up", "k", "s", "s", "r", "r", "enter",
            "down", "up", "j", "k", "o", "c", "m", "escape",
            "down", "down", "down", "right", "p", "escape", "l",
            "enter", "h", "enter", "left", "left",
        )
        # the scope list, every scope
        for key in ("down", "down", "down", "down", "down", "j", "k", "up"):
            await tap(pilot, key)
            scopes.add(screen.scope)
        assert scopes == set(screen.estate.scopes())
        await tap(pilot, "right", "h", "enter", "escape")
        # a header click, twice, then a resize, and the scope fill that waits
        await pilot.click(logs.EventTable, offset=ACTION_HEADER)
        await pilot.click(logs.EventTable, offset=ACTION_HEADER)
        await settle(pilot)
        assert table.sort_col == 2
        await pilot.resize_terminal(132, 40)
        await pilot.pause(logs.FILL_DELAY * 2)
        await pilot.app.workers.wait_for_complete()
        assert screen.busy is False
    assert no_rest == []
    assert opened, "the walk did run the pane's actions"
    assert budget_ledger.spent_since("acme", start) == 0


# -- a journal that is not clean -----------------------------------------


async def test_a_bad_journal_row_costs_only_itself(home: Path) -> None:
    first = event(days=1)
    write(first)
    # Two stamps that differ only in precision are one row.
    raw_row(first, when=first.display_stamp(), model="Sales again")
    assert len(activity.query(limit=None)) == 2
    assert len(rows_of()) == 1
    # A duration that is not a length draws no `took`.
    lengths = [float("inf"), float("nan"), -5, -1e999]
    assert json.loads("1e999") == float("inf")
    for n, seconds in enumerate(lengths):
        took = {"basis": "refresh history", "result": "ok", "duration_s": seconds}
        raw_row(event(days=2 + n, item=STOCK), detail=json.dumps(took))
    # Sorts inside the window as text, and is not a time.
    raw_row(event(model="Broken", item=STOCK), when="2026-09-19Tnot-a-time")
    with pytest.raises(activity.ActivityError):
        activity.query(limit=None)
    assert len(rows_of()) == 5
    async with app().run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        table = screen.query_one(logs.EventTable)
        assert table.row_count == 5
        assert screen.counts[radar.ALL] == 5
        assert screen.skipped == 1 and screen.unread is False
        assert "⚠ 1 journal row could not be read · not shown" in hint(screen)
        assert "ok · took 3m12s" in pane(screen)
        for n, seconds in enumerate(lengths, start=1):
            await to_row(pilot, n)
            assert "took" not in pane(screen), seconds
            assert "change   ok" in pane(screen), seconds
        # The fill never passes a duplicate key: a second one would raise.
        one = logs.Row(first, "prod")
        two = logs.Row(event(days=1, model="Other"), "prod")
        assert one.key == two.key
        table.fill([one, two], NOW)
        assert table.row_count == 1
        assert table.rows_by_key[one.key] is one


async def test_a_journal_file_that_will_not_open_is_said_not_raised(
    home: Path,
) -> None:
    state_path().write_bytes(b"this is not a database file" * 64)
    async with app().run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        assert screen.unread is True
        assert screen.query_one(logs.EventTable).row_count == 0
        assert "⚠ the activity journal could not be read" in hint(screen)
        assert "no activity" in drawn(screen.query_one("#l-headbox"))


# -- R: the sweep -------------------------------------------------------


@pytest.mark.parametrize("width", [60, 80, 120, 160])
async def test_r_sweeps_the_scope_in_view_and_shows_the_new_rows(estate, width) -> None:
    async with app(lambda: SWEEP_NOW).run_test(size=(width, SIZE[1])) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        table = screen.query_one(logs.EventTable)
        scopes = screen.query_one(logs.LogScopes)
        find = screen.estate.find
        # A journal with no rows draws the layout of one with rows.
        empty = layout(screen)
        assert table.row_count == 0
        assert "no activity" in drawn(screen.query_one("#l-headbox"))
        assert "R sweeps it" in hint(screen)
        assert estate.requests == []
        # Every client: both workspaces of acme. One list and one history each.
        assert "swept 2 workspaces · 4 new" in await press_r(pilot)
        assert len(estate.requests) == 4
        assert {request.method for request in estate.requests} == {"GET"}
        assert table.row_count == 4
        assert screen.counts[radar.ALL] == 4
        assert {row[2] for row in table_rows(screen)} == {"refresh"}
        assert "⚠ inferred from the tenant" in pane(screen)
        assert layout(screen) == empty
        assert "swept 2 workspaces · 0 new" in await press_r(pilot)
        assert table.row_count == 4

        # One workspace in view: that workspace only.
        clean_slate(estate)
        scopes.action_move(screen.estate.scopes().index(find("acme", "prod")))
        assert screen.scope == find("acme", "prod")
        assert "swept 1 workspace · 2 new" in await press_r(pilot)
        assert len(estate.requests) == 2
        assert all(PROD_WS in request.url.path for request in estate.requests)
        assert screen.counts[find("acme", "dev")] == 0

        # A client with no workspace: no call.
        estate.requests.clear()
        scopes.action_move(1)
        assert screen.scope == find("beta")
        assert "no workspace to sweep" in await press_r(pilot)
        assert estate.requests == []


async def test_r_shows_the_run_of_a_run_item_in_the_row_shape_of_a_refresh(
    estate,
) -> None:
    """A run event has no column and no pane row of its own (ADR 0003 §6):
    the mark, the action word and the six pane rows of a refresh."""
    pipeline = "aaaaaaaa-aaaa-aaaa-aaaa-000000000002"
    dataflow = "aaaaaaaa-aaaa-aaaa-aaaa-000000000003"
    listed = [*ITEMS["value"],
              {"id": pipeline, "displayName": "Orders Ingest", "type": "DataPipeline"},
              {"id": dataflow, "displayName": "Vendors Clean", "type": "Dataflow"}]
    async with app(lambda: SWEEP_NOW).run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        table = screen.query_one(logs.EventTable)
        find = screen.estate.find
        empty = layout(screen)
        screen.query_one(logs.LogScopes).action_move(
            screen.estate.scopes().index(find("acme", "prod"))
        )
        estate.queue(200, body={"value": listed})
        estate.queue(200, body=load_rest_fixture("refresh_history"))
        estate.queue(200, body=load_rest_fixture("job_instances_pipeline"))
        estate.queue(200, body=load_rest_fixture("job_instances_dataflow"))
        assert "swept 1 workspace · 5 new" in await press_r(pilot)
        assert estate.scripted == [] and len(estate.requests) == 4
        assert {request.method for request in estate.requests} == {"GET"}
        assert [str(c.label).split()[0] if str(c.label) else "" for c in
                table.columns.values()] == ["", "when", "action", "model", "who"]
        runs = [row for row in table_rows(screen) if row[3] == "Orders Ingest"]
        assert runs == [
            ["✗", "1d", "refresh", "Orders Ingest", "schedule"],
            ["✓", "2d", "refresh", "Orders Ingest", "schedule"],
        ]
        assert layout(screen) == empty, "nothing moves"
        await to_row(pilot, [row[3] for row in table_rows(screen)].index(
            "Orders Ingest"))
        words = [line.split()[0] for line in pane(screen).splitlines() if line.split()]
        known = {"when", "who", "source", "model", "where", "change", "data", "type"}
        assert [word for word in words if word in known] == [
            "when", "who", "source", "model", "where", "change",
        ]
        assert "✗ refresh" in pane(screen)
        # The reason of a run item's failure too (#184): its code, as no class
        # of `fs why` knows the message. Never the message itself.
        assert "failed · UserError · took 40s" in pane(screen)
        assert "⚠ inferred from the tenant" in pane(screen)
        assert "source table" not in pane(screen), "no raw tenant text"
        # The link of every run item is the workspace page: no item path is
        # proven for one yet. A Dataflow Gen2 does not open `dataflows/{id}`.
        for item in (pipeline, dataflow):
            row = next(r for r in screen.all_rows if r.event.item_id == item)
            assert row.url.endswith(PROD_WS), item
            assert "datasets" not in row.url and "dataflows" not in row.url, item
        model = next(r for r in screen.all_rows if r.event.item_id == SALES)
        assert model.url.endswith(f"datasets/{SALES}/details")


async def test_a_failed_refresh_shows_its_reason_from_the_history_on_this_machine(
    estate,
) -> None:
    """#184, the default of 2026-10-05: `change` says the reason of a failure.
    It comes from the run history snapshot through the `fs why` matcher, and
    the screen sends no call for it."""
    acme = ProfileStore.load().profiles["acme"]
    failed = load_rest_fixture("refresh_history_failed")
    estate.queue(200, body=failed)
    estate_port.list_refreshes(acme, PROD_WS, SALES, fresh=True, model="Sales")
    # A second model whose failure names a code no class knows, and a third
    # whose failure has no payload at all.
    unknown = json.loads(json.dumps(failed))
    unknown["value"][0]["serviceExceptionJson"] = json.dumps(
        {"errorCode": "Made_Up_Code", "errorDescription": "see https://x.example"}
    )
    estate.queue(200, body=unknown)
    estate_port.list_refreshes(acme, PROD_WS, STOCK, fresh=True, model="Stock")
    bare = json.loads(json.dumps(failed))
    del bare["value"][0]["serviceExceptionJson"]
    estate.queue(200, body=bare)
    budget = "eeeeeeee-1111-2222-3333-444444444444"
    estate_port.list_refreshes(acme, PROD_WS, budget, fresh=True, model="Budget")
    estate.requests.clear()

    async with app(lambda: SWEEP_NOW).run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        rows = table_rows(screen)
        said, hints, shown = {}, {}, {}
        for n, row in enumerate(rows):
            if row[0] == "✗":
                await to_row(pilot, n)
                said[row[3]] = pane(screen)
                hints[row[3]] = hint(screen)
                shown[row[3]] = screen_text(pilot.app)
        assert set(said) == {"Sales", "Stock", "Budget"}
        # The pane is 44 columns: the reason is in it, the rest is on the hint.
        assert "change   failed · credentials expired" in shown["Sales"]
        assert "failed · credentials expired · took 1m10s" in said["Sales"]
        assert "refresh · failed · credentials expired · took 1m10s" in hints["Sales"]
        assert "failed · Made_Up_Code · took 1m10s" in said["Stock"]
        assert "failed · took 1m10s" in said["Budget"]
        for text in said.values():
            assert "https://" not in text and "x.example" not in text
        # A good run says what it said before.
        good = next(n for n, row in enumerate(rows) if row[0] == "✓")
        await to_row(pilot, good)
        assert "ok · took" in pane(screen)
    assert estate.requests == [], "the reason costs no call"


def test_r_on_the_whole_client_resumes_and_r_on_a_part_keeps_the_point(
    estate,
) -> None:
    """#184: `R` on a client is `fs logs --sweep` of that client, so it starts
    where the last sweep stopped. `R` on one workspace reads that workspace
    and leaves the point of the whole client as it was."""
    acme = ProfileStore.load().profiles["acme"]
    ids = sweep_port.linked_ids(acme)
    assert ids == [DEV_WS, PROD_WS]
    sweep_port.keep_resume(
        "acme", ids, ids, sweep_port.SweepResult(workspaces=(DEV_WS,), stopped="budget")
    )
    assert sweep_port.resume_order("acme", ids) == [PROD_WS]

    part = logs.sweep(acme, [DEV_WS])
    assert part.asked == 1 and part.workspaces == (DEV_WS,)
    assert sweep_port.resume_order("acme", ids) == [PROD_WS], "the point stays"

    estate.requests.clear()
    whole = logs.sweep(acme, ids)
    assert whole.asked == 1 and whole.workspaces == (PROD_WS,)
    assert all(DEV_WS not in request.url.path for request in estate.requests)
    assert sweep_port.resume_order("acme", ids) == ids, "a full pass resets it"


async def test_r_sweeps_a_workspace_linked_under_two_names_once(estate) -> None:
    """An id is one id in any letter case."""
    for second in (PROD_WS, PROD_WS.upper()):
        clean_slate(estate)
        store = ProfileStore.load()
        store.profiles["acme"].workspace_map["live"] = second
        store.save()
        async with app(lambda: SWEEP_NOW).run_test(size=SIZE) as pilot:
            await settle(pilot)
            (target,) = pilot.app.screen.targets()
            folded = sorted(workspace.casefold() for workspace in target[1])
            assert folded == [DEV_WS, PROD_WS], second
            assert "swept 2 workspaces · 4 new" in await press_r(pilot), second
            # One list and one history for each workspace, not for each name.
            assert len(estate.requests) == 4, second


async def test_a_sweep_that_fails_is_a_note_on_the_status_line(
    estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = load_rest_fixture("refresh_history")
    async with app(lambda: SWEEP_NOW).run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        table = screen.query_one(logs.EventTable)

        async def sweep_after(*answers: object) -> str:
            """`R` on a clean state. `answers` come before the recordings."""
            clean_slate(estate)
            for answer in answers:
                if isinstance(answer, int):
                    estate.queue(answer, headers={"Retry-After": "600"})
                else:
                    estate.queue(200, body=answer)
            return await press_r(pilot)

        for _ in range(DEFAULT_CALL_LIMIT):
            budget_ledger.record("acme", datetime.now(UTC))
        said = await press_r(pilot)
        assert estate.requests == []
        assert "⚠ swept 0 of 2 workspaces · 0 new" in said
        assert "acme: call budget spent" in said
        assert "Traceback" not in said
        assert screen.busy is False

        # Every history call answers 401: never a clean line.
        said = await sweep_after(ITEMS, 401, ITEMS, 401)
        assert "⚠ swept 0 of 2 workspaces · 0 new" in said
        assert "acme: dev: refresh history unavailable for 1 of 1" in said
        assert "+1 more" in said and "✓" not in said
        assert DEV_WS not in said and PROD_WS not in said
        assert table.row_count == 0

        said = await sweep_after(ITEMS, 403)
        assert "⚠ swept 1 of 2 workspaces · 2 new" in said
        assert "acme: dev: refresh history unavailable for 1 of 1" in said
        assert DEV_WS not in said and "https://" not in said
        assert table.row_count == 2

        # A throttle: the rows already read stay.
        said = await sweep_after(ITEMS, history, 429)
        assert len(estate.requests) == 3
        assert "acme: the tenant throttled the sweep" in said
        assert table.row_count == 2

        def boom(**_: object) -> None:
            raise RuntimeError("https://example.invalid/?sig=abc")

        def signed_out(profile, **_: object):
            raise AuthRequiredError("no session")

        with monkeypatch.context() as patch:
            patch.setattr(logs.sweep_port, "sweep_profile", boom)
            said = await sweep_after()
        assert "acme: sweep failed (RuntimeError)" in said
        assert "sig=" not in said and "https://" not in said
        assert screen.busy is False

        monkeypatch.setattr(estate_port, "open_client", signed_out)
        said = await sweep_after()
        assert "⚠ swept 0 of 2 workspaces" in said
        assert "acme: sign-in needed" in said
        assert "+1 more" not in said


async def test_r_pressed_twice_while_the_first_sweep_runs_is_one_sweep(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, gate = threading.Event(), threading.Event()
    calls: list[list[str]] = []

    def slow(profile, workspace_ids) -> sweep_port.SweepResult:
        calls.append(list(workspace_ids))
        started.set()
        assert gate.wait(10)
        return sweep_port.SweepResult(workspaces=tuple(workspace_ids))

    monkeypatch.setattr(logs, "sweep", slow)
    # `fs logs` opens the real screen.
    screen_app = host.ScreenApp(host.SCREENS["logs"])
    async with screen_app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        screen = pilot.app.screen
        assert isinstance(screen, logs.LogsScreen)
        assert "R sweep now" in drawn(screen.query_one("#l-foot"))
        try:  # the real `pilot.press`: a worker is held open here
            await pilot.press("R")
            for _ in range(200):
                if started.is_set():
                    break
                await pilot.pause(0.01)
            assert started.is_set() and screen.busy is True
            assert "sweeping 2 workspaces" in hint(screen)
            await pilot.press("R")
            await pilot.pause()
            assert "already sweeping" in hint(screen)
            assert len(calls) == 1
        finally:
            gate.set()
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()
        assert len(calls) == 1
        assert screen.busy is False
        assert "swept 2 workspaces · 0 new" in hint(screen)


async def test_no_profile_at_all_still_opens() -> None:
    async with app().run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert pilot.app.screen.estate.scopes() == [radar.ALL]
        assert "no workspace to sweep" in await press_r(pilot)


def test_a_link_into_my_workspace_is_groups_me(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The portal link of a row in "My workspace" is `groups/me`, the helper
    of the board (`board.portal_url`): the portal does not take its id. A
    shared workspace keeps its id. Reverting `personal=` in `logs.load` or in
    `Row.url` fails the personal rows."""
    monkeypatch.setattr(logs, "is_personal", lambda profile, ws: ws == DEV_WS)
    write(
        event(days=1),
        event(days=2, ws=DEV_WS, model="Budget", item=STOCK),
        event(activity.ACTION_PUBLISH, days=3, ws=DEV_WS, source=activity.SOURCE_FS,
              detail={"verify": "ok"}),
    )  # fmt: skip
    base = "https://app.powerbi.com/groups"
    refresh, publish = activity.ACTION_REFRESH, activity.ACTION_PUBLISH
    rows = [
        # (workspace, action, the link)
        (PROD_WS, refresh, f"{base}/{PROD_WS}/datasets/{SALES}/details"),
        (DEV_WS, refresh, f"{base}/me/datasets/{STOCK}/details"),
        (DEV_WS, publish, f"{base}/me"),
    ]
    loaded = logs.load(profiles(), NOW)
    for ws, action, link in rows:
        (row,) = [r for r in loaded if (r.event.workspace_id, r.action) == (ws, action)]
        assert row.url == link, (ws, action)


def test_no_simulated_row_remains() -> None:
    source = Path(logs.__file__).read_text(encoding="utf-8")
    for word in ("simulated", "random", "ESTATE"):
        assert word not in source
