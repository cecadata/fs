"""Stack navigation in a small terminal (#303).

Under 100 columns one level holds the screen at a time: the list, the table,
the pane. A click or `⏎` goes in, `esc` or `←` goes back. Each screen is
walked at a phone width (40) and a short height (24 rows), by keys and by
clicks; the shape follows each breakpoint exactly.

The arrow keys follow one rule (`layout`): `→` in, `←` out; narrow, nothing
wraps and `↑` on a first row goes up a level, after a rest. They are walked
at 40 and 60 on every screen, and the frame and the Clients bar are drawn at
40, 60 and 80.
"""

from __future__ import annotations

from typing import Any

import pytest
from rich.cells import cell_len

from conftest import settle, tap
from fabricsensei.cli.screens import clients, connect, host, layout, logs, start
from fabricsensei.cli.screens import radar as radar_screen
from test_clients_screen import fleet, ran  # noqa: F401 - fixtures
from test_layout import shown
from test_logs import a_week, home, write  # noqa: F401 - fixtures
from test_logs import app as logs_app

PHONE = (40, 24)


async def walk_the_stack(pilot: Any, table_type: type, list_type: type) -> None:
    """List → table → pane by clicks and keys, then back by `esc` and `←`."""
    s = pilot.app.screen
    await settle(pilot)
    table, scopes = s.query_one(table_type), s.query_one(list_type)
    if not scopes.has_focus:
        await tap(pilot, "left")
    assert scopes.has_focus and shown(scopes) and not shown(table)
    assert s.has_class(layout.LIST_CLASS)
    # A click on the second row picks it and goes in.
    await pilot.click(list_type, offset=(3, 1))
    await settle(pilot)
    assert scopes.s == 1
    assert not scopes.has_focus, "a click goes in"
    if table.has_focus:
        assert shown(table) and not shown(scopes)
        await tap(pilot, "escape")
        assert scopes.has_focus and shown(scopes)
    else:
        # Radar: a workspace row opens its card in the pane.
        assert s.has_class(layout.OPEN_CLASS)
        await tap(pilot, "escape")
    # The keys: `⏎`/`→` in, `←` back.
    await tap(pilot, "right")
    assert table.has_focus and shown(table) and not shown(scopes)
    await tap(pilot, "right")
    assert s.has_class(layout.OPEN_CLASS) and not shown(table)
    await tap(pilot, "escape")
    assert table.has_focus and shown(table)
    await tap(pilot, "left")
    assert scopes.has_focus and shown(scopes)


async def test_radar_on_a_phone() -> None:
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=PHONE) as pilot:
        await walk_the_stack(pilot, radar_screen.ModelTable, radar_screen.ScopeList)


async def test_logs_on_a_phone(home) -> None:  # noqa: F811
    write(*a_week())
    async with logs_app().run_test(size=PHONE) as pilot:
        await walk_the_stack(pilot, logs.EventTable, logs.LogScopes)


@pytest.mark.parametrize("name", ["clients", "auth"])
async def test_clients_and_auth_on_a_phone(fleet, ran, name: str) -> None:  # noqa: F811
    app = host.ScreenApp(host.SCREENS[name])
    async with app.run_test(size=PHONE) as pilot:
        await walk_the_stack(pilot, clients.ClientTable, clients.ClientList)


async def test_connect_on_a_phone() -> None:
    app = host.ScreenApp(host.SCREENS["connect"])
    async with app.run_test(size=PHONE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        steps = s.query_one(connect.StepList)
        assert steps.has_focus and shown(steps)
        await pilot.click(connect.StepList, offset=(3, 2))
        await settle(pilot)
        assert s.step == 2 and s.query_one(connect.StepPane).has_focus
        assert not shown(steps), "the step is the whole screen"
        await tap(pilot, "escape")
        assert steps.has_focus and shown(steps)


async def test_the_start_menu_on_a_phone_by_click() -> None:
    app = start.StartApp(start.StartScreen(sweep=False))
    async with app.run_test(size=PHONE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        assert s.has_class(layout.TINY_CLASS)
        menu = s.query_one(start.Menu)
        await pilot.click(start.Menu, offset=(menu.size.width // 2, 2))
        await settle(pilot)
        assert menu.i == 1


@pytest.mark.parametrize(
    ("width", "shape"),
    [(99, layout.NARROW_CLASS), (100, layout.MEDIUM_CLASS),
     (139, layout.MEDIUM_CLASS), (140, layout.WIDE_CLASS),
     (59, layout.NARROW_CLASS), (60, layout.NARROW_CLASS)],
)  # fmt: skip
async def test_each_breakpoint_is_exact(width: int, shape: str) -> None:
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=(160, 24)) as pilot:
        await settle(pilot)
        await pilot.resize_terminal(width, 24)
        await settle(pilot)
        s = pilot.app.screen
        assert s.has_class(shape), (width, s.classes)
        assert s.has_class(layout.TINY_CLASS) == (width < layout.TINY)
        frame = s.query_one("#r-headbox")
        assert shown(frame), "a phone keeps the frame, as two short lines"
        rows = str(frame.render()).split("\n")
        assert (len(rows) == 2) == (width < layout.TINY), rows


async def test_a_list_taller_than_the_screen_keeps_its_row_in_view() -> None:
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=(40, 10)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        scopes = s.query_one(radar_screen.ScopeList)
        await tap(pilot, "left")
        assert len(scopes.scopes) > s.query_one("#r-left").size.height
        for _ in range(len(scopes.scopes) - 1):
            await tap(pilot, "down")
        left = s.query_one("#r-left")
        top = scopes.virtual_region.y + scopes.s - int(left.scroll_y)
        assert 0 <= top < left.size.height, "the current row is on screen"


async def test_one_click_on_a_table_row_goes_in_on_a_phone() -> None:
    for size, opens in ((PHONE, True), ((160, 24), False)):
        app = radar_screen.RadarApp([], fictional=True)
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            s = pilot.app.screen
            table = s.query_one(radar_screen.ModelTable)
            table.focus()
            await settle(pilot)
            target = table.cursor_row + 1
            await pilot.click(radar_screen.ModelTable, offset=(4, target + 1))
            await settle(pilot)
            assert table.cursor_row == target
            if opens:
                assert s.has_class(layout.OPEN_CLASS), size


# -- the arrow keys (#303) ------------------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The clock of the rest on a first row (`layout.EDGE_REST`), by hand."""
    now = [1000.0]
    monkeypatch.setattr(layout, "monotonic", lambda: now[0])
    return now


#: The phone widths the keys are walked at: under `layout.TINY`, and at it.
SMALL = (40, 60)


async def walk_the_arrows(
    pilot: Any, table_type: type, list_type: type, clock: list[float]
) -> None:
    """Narrow: `↑` past the first row goes up a level, after a rest; nothing
    wraps; `←` on the list of a lone screen keeps `fs` open."""
    s = pilot.app.screen
    await settle(pilot)
    table, scopes = s.query_one(table_type), s.query_one(list_type)
    if not scopes.has_focus:
        await tap(pilot, "left")
    for _ in range(scopes.rows()):
        await tap(pilot, "up")
    assert scopes.has_focus and scopes.s == 0, "↑ stops on the list's first row"
    for _ in range(scopes.rows() + 1):
        await tap(pilot, "down")
    assert scopes.s == scopes.rows() - 1, "↓ stops on the list's last row"
    for _ in range(scopes.rows()):
        await tap(pilot, "up")
    await tap(pilot, "left")
    assert scopes.has_focus and pilot.app.screen is s, "← on the top level: fs stays"

    await tap(pilot, "right")
    assert table.has_focus and table.row_count >= 2, "→ goes in: the table"
    await tap(pilot, "down")
    assert table.cursor_row == 1
    await tap(pilot, "up")
    assert table.has_focus and table.cursor_row == 0
    await tap(pilot, "up")
    assert table.has_focus, "a held ↑ stops on the first row"
    clock[0] += layout.EDGE_REST
    await tap(pilot, "up")
    assert scopes.has_focus and shown(scopes) and not shown(table), "↑ goes up"

    await tap(pilot, "right", "right")
    assert s.has_class(layout.OPEN_CLASS), "→ goes in: the pane"
    for _ in range(20):  # to the pane's first row, then a rest, then up
        clock[0] += layout.EDGE_REST
        await tap(pilot, "up")
        if not s.has_class(layout.OPEN_CLASS):
            break
    assert table.has_focus and shown(table), "↑ on the pane's first row: the table"
    await tap(pilot, "right", "left")
    assert table.has_focus, "← goes out of the pane"
    await tap(pilot, "left")
    assert scopes.has_focus, "← goes out of the table"


@pytest.mark.parametrize("width", SMALL)
async def test_radar_arrows_on_a_phone(width: int, clock: list[float]) -> None:
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=(width, 30)) as pilot:
        await walk_the_arrows(
            pilot, radar_screen.ModelTable, radar_screen.ScopeList, clock
        )


@pytest.mark.parametrize("width", SMALL)
async def test_logs_arrows_on_a_phone(home, width: int, clock: list[float]) -> None:  # noqa: F811
    write(*a_week())
    async with logs_app().run_test(size=(width, 30)) as pilot:
        await walk_the_arrows(pilot, logs.EventTable, logs.LogScopes, clock)


@pytest.mark.parametrize("width", SMALL)
@pytest.mark.parametrize("name", ["clients", "auth"])
async def test_clients_and_auth_arrows_on_a_phone(
    fleet, ran, name: str, width: int, clock: list[float]  # noqa: F811
) -> None:
    app = host.ScreenApp(host.SCREENS[name])
    async with app.run_test(size=(width, 30)) as pilot:
        await walk_the_arrows(pilot, clients.ClientTable, clients.ClientList, clock)


@pytest.mark.parametrize("width", SMALL)
async def test_connect_arrows_on_a_phone(width: int, clock: list[float]) -> None:
    app = host.ScreenApp(host.SCREENS["connect"])
    async with app.run_test(size=(width, 30)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        steps, pane = s.query_one(connect.StepList), s.query_one(connect.StepPane)
        await tap(pilot, "up")
        assert steps.has_focus and s.step == 0, "↑ stops on the first step"
        await tap(pilot, "right")
        assert pane.has_focus, "→ goes in"
        await tap(pilot, "down", "up")
        assert pane.has_focus and pane.k == 0
        await tap(pilot, "up")
        assert pane.has_focus, "a held ↑ stops on the first row"
        clock[0] += layout.EDGE_REST
        await tap(pilot, "up")
        assert steps.has_focus and shown(steps), "↑ goes up to the steps"
        await tap(pilot, "right", "left")
        assert steps.has_focus, "← goes out"


@pytest.mark.parametrize("width", SMALL)
async def test_a_held_up_never_runs_through_two_levels(
    width: int, clock: list[float]
) -> None:
    """The table rested on its first row long ago. A held `↑` in the pane
    goes up to the table, and the next repeat stops there: a level that just
    took the keys starts its rest again."""
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=(width, 30)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        table = s.query_one(radar_screen.ModelTable)
        assert table.has_focus and table.cursor_row == 0
        await tap(pilot, "right")
        assert s.has_class(layout.OPEN_CLASS)
        clock[0] += layout.EDGE_REST
        await tap(pilot, "up")
        assert table.has_focus, "the pane's first row: up to the table"
        await tap(pilot, "up")
        assert table.has_focus, "the repeat stops on the table's first row"
        clock[0] += layout.EDGE_REST
        await tap(pilot, "up")
        assert s.query_one(radar_screen.ScopeList).has_focus


@pytest.mark.parametrize("width", [120, 160])
async def test_wider_the_arrows_are_as_locked(width: int, clock: list[float]) -> None:
    """Medium and wide: `↑` never leaves a level, and the list wraps."""
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=(width, 30)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        table = s.query_one(radar_screen.ModelTable)
        scopes = s.query_one(radar_screen.ScopeList)
        assert table.has_focus and table.cursor_row == 0
        clock[0] += layout.EDGE_REST
        await tap(pilot, "up")
        assert table.has_focus, "the list is beside the table: ↑ stays"
        await tap(pilot, "left", "up")
        assert scopes.has_focus and scopes.s == len(scopes.scopes) - 1, "it wraps"
        await tap(pilot, "left")
        assert scopes.has_focus and pilot.app.screen is s


@pytest.mark.parametrize("width", [*SMALL, 120, 160])
async def test_left_on_a_workspace_card_goes_back_to_the_list(width: int) -> None:
    """The card is opened from the list, so `←` goes back there, as `esc`
    does, at every width."""
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=(width, 30)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        scopes = s.query_one(radar_screen.ScopeList)
        pane = s.query_one(radar_screen.FocusView)
        await tap(pilot, "left")
        while scopes.scope[1] is None:
            await tap(pilot, "down")
        await tap(pilot, "enter")
        assert pane.card is not None and pane.has_focus
        await tap(pilot, "left")
        assert scopes.has_focus and pane.card is None


async def test_an_empty_table_says_so_on_the_way_in() -> None:
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=PHONE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        scopes = s.query_one(radar_screen.ScopeList)
        await tap(pilot, "left")
        while s.estate.items_in(scopes.scope):
            await tap(pilot, "down")
        await tap(pilot, "right", "right")
        assert s.query_one(radar_screen.ModelTable).has_focus
        assert "nothing to open" in str(s.query_one("#r-hint").render())


async def test_right_and_left_from_the_start_menu_on_a_phone(monkeypatch) -> None:
    from fabricsensei.core import demo

    monkeypatch.setenv(demo.FICTIONAL_ENV, "1")
    app = start.StartApp(start.StartScreen(sweep=False))
    async with app.run_test(size=PHONE) as pilot:
        await settle(pilot)
        await tap(pilot, "right")  # Radar is the first entry
        radar = pilot.app.screen
        assert isinstance(radar, radar_screen.RadarScreen), "→ goes in"
        await tap(pilot, "left")
        assert radar.query_one(radar_screen.ScopeList).has_focus
        await tap(pilot, "left")
        assert isinstance(pilot.app.screen, start.StartScreen), "← goes back out"
        menu = pilot.app.screen.query_one(start.Menu)
        menu.show(start.MAIN, i=len(start.MAIN) - 1)  # Quit
        await tap(pilot, "right")
        assert isinstance(pilot.app.screen, start.StartScreen), "→ never quits"


# -- the frame (#303) -----------------------------------------------------------


@pytest.mark.parametrize("width", [40, 60, 80])
async def test_the_frame_names_client_then_workspace(width: int) -> None:
    """Plain letters, client then workspace, at every narrow width: two short
    lines under 60, one line wider. No row is wider than the screen."""
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=(width, 30)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        scopes = s.query_one(radar_screen.ScopeList)
        await tap(pilot, "left")
        while scopes.scope != s.estate.find("globex", "Analytics"):
            await tap(pilot, "down")
        rows = str(s.query_one("#r-headbox").render()).split("\n")
        assert all(cell_len(row) <= width for row in rows), rows
        assert not any("G L O B E X" in row for row in rows), "no spaced title"
        if width < layout.TINY:
            assert rows == ["fs · radar · fictional", "globex › Analytics"]
        else:
            assert rows[0].startswith("fs · radar  globex › Analytics · fictional")
            assert not rows[1].startswith(" " * 17), "a blank slot goes last"


def test_a_long_crumb_keeps_both_ends_and_the_note() -> None:
    from rich.text import Text

    from fabricsensei.cli.screens.brand import crumb_line
    from fabricsensei.cli.tokens import TEAL

    parts = [
        ("contoso-europe", f"bold {TEAL}"),
        ("Sales Analytics Production [PROD]", "bold"),
    ]
    for width in (24, 34, 40, 58):
        line = crumb_line(parts, width, Text(" · live", style="dim"))
        assert line.cell_len <= width, (width, line.plain)
        assert line.plain.endswith(" · live"), "the poll state is never cut"
        if width >= 34:
            assert line.plain.startswith("contoso-europe › ")
            assert "[PROD]" in line.plain, "the end that tells two apart stays"
        # The tokens of the screens only: no new colour.
        styles = {str(span.style) for span in line.spans}
        assert styles <= {f"bold {TEAL}", "bold", "dim"}, styles


@pytest.mark.parametrize("width", [40, 60, 80])
async def test_the_clients_bar_never_breaks_a_phrase(
    fleet, ran, width: int  # noqa: F811
) -> None:
    app = host.ScreenApp(host.SCREENS["clients"])
    async with app.run_test(size=(width, 30)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        rows = str(s.query_one("#k-bar").render()).split("\n")
        assert rows == ["Clients   every linked workspace", "● watched  ○ not watched"]
        frame = str(s.query_one("#k-headbox").render())
        assert "every client" in frame and "C L I E N T S" not in frame
