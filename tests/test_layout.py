"""The width rule (#274, ADR 0003 §2): every screen at 60, 80, 120 and 160.

Three shapes, one rule (`cli/screens/layout.py`): wide is the three columns
as locked, medium is the list and the table with the pane over the table,
narrow is one column with the list as a strip. Each screen is walked at the
four widths with the same keys: the table, a sort and its reverse, a header
click, the pane open and closed, the list and back. Then the shape follows a
resize, with the pane holding the keys, both ways.

The writes, the forms and the workspace card run at the four widths in their
own files (`test_radar_writes.py`, `test_radar_forms.py`,
`test_radar_space.py`): every typed confirm and every gate refusal there runs
narrow, medium and wide.
"""

from __future__ import annotations

from typing import Any

import pytest
from rich.cells import cell_len
from rich.text import Text

from conftest import settle, tap
from fabricsensei.cli import tokens
from fabricsensei.cli.screens import auth, clients, connect, host, layout, logs, start
from fabricsensei.cli.screens import radar as radar_screen
from test_clients_screen import fleet, ran  # noqa: F401 - fixtures
from test_logs import a_week, home, write  # noqa: F401 - fixtures
from test_logs import app as logs_app

#: One width for each shape: narrow under 100, medium under 140, wide. The
#: phone width (40, under `layout.TINY`) is walked in `test_small_terminals.py`.
WIDTHS = (80, 120, 160)
#: The screens and keys that have a rule of their own under `layout.TINY`.
TINY_TOO = (40, *WIDTHS)
HEIGHT = 40
CLASS = {
    60: layout.NARROW_CLASS,
    80: layout.NARROW_CLASS,
    120: layout.MEDIUM_CLASS,
    160: layout.WIDE_CLASS,
}


# -- the rule -----------------------------------------------------------------


def test_the_breakpoints_live_in_one_place() -> None:
    assert (layout.MEDIUM, layout.WIDE) == (100, 140)
    assert [layout.shape(w) for w in (60, 99, 100, 139, 140, 200)] == [
        layout.NARROW,
        layout.NARROW,
        layout.MEDIUM_SHAPE,
        layout.MEDIUM_SHAPE,
        layout.WIDE_SHAPE,
        layout.WIDE_SHAPE,
    ]
    for screen in (
        radar_screen.RadarScreen,
        logs.LogsScreen,
        clients.ClientsScreen,
        auth.AuthScreen,
        connect.ConnectScreen,
    ):
        assert screen.HORIZONTAL_BREAKPOINTS is layout.BREAKPOINTS, screen


TABLES = {
    "radar": ({k: w for k, (_, w) in radar_screen.COLUMNS.items()},
              radar_screen.DROP, radar_screen.SHRINK, "item", 16),
    "logs": ({k: w for k, (_, w) in logs.COLUMNS.items()},
             logs.DROP, logs.SHRINK, "model", 16),
    "clients": ({k: clients.KINDS[k][1] for k in clients.WORKSPACE_COLUMNS},
                clients.DROP, clients.SHRINK, "workspace", 12),
    "auth": ({k: clients.KINDS[k][1] for k in clients.CLIENT_COLUMNS},
             clients.DROP, clients.SHRINK, "name", 12),
}  # fmt: skip


@pytest.mark.parametrize("name", TABLES)
def test_a_narrow_table_gives_way_in_its_order_and_the_name_goes_never(
    name: str,
) -> None:
    widths, drop, shrink, flex, floor = TABLES[name]
    assert flex not in drop and widths[flex] is None
    wide = layout.fit(widths, 200, drop=drop, shrink=shrink, flex_min=floor)
    assert list(wide) == list(widths), "a wide table shows every column"
    seen = [list(wide)]
    for available in range(200, 5, -1):
        shown = layout.fit(widths, available, drop=drop, shrink=shrink, flex_min=floor)
        assert flex in shown and shown[flex] >= floor, (name, available)
        assert list(shown) == [k for k in widths if k in shown], "order kept"
        for kind, width in shown.items():
            if kind != flex:
                assert width >= shrink.get(kind, widths[kind] or 0), (kind, width)
        if list(shown) != seen[-1]:
            seen.append(list(shown))
    steps = zip(seen, seen[1:], strict=False)
    gone = [next(k for k in a if k not in b) for a, b in steps]
    assert gone == [k for k in drop if k in widths][: len(gone)], "the fixed order"
    # The mark and the name are all that is left at the end.
    assert set(seen[-1]) == set(widths) - set(drop)


@pytest.mark.parametrize("width", (40, 60, *WIDTHS))
def test_the_footer_keys_never_clip(width: int) -> None:
    for parts in (
        radar_screen.KEY_PARTS,
        logs.KEY_PARTS,
        clients.KEY_PARTS,
        connect.ConnectScreen.KEY_PARTS,
    ):
        text = layout.key_lines(parts, width - 2).plain
        assert all(cell_len(row) <= width - 2 for row in text.split("\n"))
        for part in parts:
            # Whole, on one row: in its long words or its short ones.
            assert part in text or layout.short(part) in text, (width, part)
        # A phone width takes a third row; 60 and up keep two.
        rows = 3 if width < layout.TINY else 2
        assert len(text.split("\n")) <= rows, (width, text)
    # Wide: the long words, on one row, as locked.
    assert layout.key_lines(radar_screen.KEY_PARTS, 158).plain == radar_screen.KEYS


# -- the colours --------------------------------------------------------------


def colours(app: Any) -> tuple[set[str], set[str]]:
    """Every foreground and background the screen sends, by Rich name."""
    import io

    from rich.console import Console

    console = Console(
        width=app.size.width, height=app.size.height, file=io.StringIO(),
        force_terminal=True, color_system="truecolor", record=True,
    )  # fmt: skip
    console.print(app.screen._compositor.render_update(full=True))
    fg, bg = set(), set()
    for segment in console._record_buffer:
        style = segment.style
        if style is None:
            continue
        for found, colour in ((fg, style.color), (bg, style.bgcolor)):
            if colour is not None:
                found.add(colour.name if not colour.triplet else colour.triplet.hex)
    return fg, bg


#: The only fixed colours a screen may send (#274): the brand teal and the
#: locked failed-row red, both mid shades that read on light and dark.
FIXED = {tokens.TEAL.lower(), tokens.KPI_BAD.lower()}


@pytest.mark.parametrize("width", [80, 160])
async def test_the_screens_send_the_terminals_own_colours(width: int) -> None:
    """`ansi_color=True`: no fixed ground, no fixed light ink. The one
    background besides the terminal's own is the teal pill."""
    apps = {
        "start": start.StartApp(start.StartScreen(sweep=False)),
        "radar": radar_screen.RadarApp([], fictional=True),
    }
    for name, app in apps.items():
        assert app.ansi_color is True and app.theme == "ansi-dark"
        async with app.run_test(size=(width, HEIGHT)) as pilot:
            await settle(pilot)
            looks = [colours(pilot.app)]
            if name == "radar":
                await tap(pilot, "right")  # the pane, over the table or beside
                looks.append(colours(pilot.app))
            for fg, bg in looks:
                assert bg <= {"default", tokens.TEAL.lower()}, (name, bg)
                hexes = {c for c in fg if c.startswith("#")}
                assert hexes <= FIXED, (name, hexes)


# -- the walk -----------------------------------------------------------------


def shown(widget: Any) -> bool:
    """On screen: displayed, with every container above it displayed too."""
    return all(node.display for node in (widget, *widget.ancestors_with_self))


async def walk_table_screen(
    pilot: Any, width: int, prefix: str, table_type: type, list_type: type
) -> None:
    """The keys of a three-column screen, at one width."""
    s = pilot.app.screen
    await settle(pilot)
    assert s.has_class(CLASS[width]), (width, s.classes)
    table, scopes = s.query_one(table_type), s.query_one(list_type)
    pane, mid = s.query_one(f"#{prefix}-pane"), s.query_one(f"#{prefix}-mid")
    foot = str(s.query_one(f"#{prefix}-foot").render())
    assert all(cell_len(row) <= width - 2 for row in foot.split("\n")), foot
    for part in s.KEY_PARTS:
        assert part in foot or layout.short(part) in foot, (width, part)
    assert table.row_count, "the walk needs rows"
    assert sum(c.width + 2 for c in table.columns.values()) <= table.size.width + 2
    assert shown(table) or shown(scopes)
    assert shown(pane) == (width >= layout.WIDE), "the pane waits for the keys"

    if not table.has_focus:
        await tap(pilot, "right")
    assert table.has_focus
    # Narrow: the table is the whole screen; the list waits a level up.
    assert shown(table)
    assert shown(scopes) == (width >= layout.MEDIUM), "one level at a time"
    kinds = getattr(table, "kinds", None) or tuple(
        radar_screen.KINDS if table_type is radar_screen.ModelTable else logs.KINDS
    )
    # `s` walks every column, the ones a narrow table left out too.
    first = table.sort_col
    for n in range(len(kinds)):
        await tap(pilot, "s")
        assert table.sort_col == (first + n + 1) % len(kinds)
    reverse = table.reverse
    await tap(pilot, "r")
    assert table.reverse is not reverse
    # A header click sorts by the column clicked, by its key.
    last = list(table.columns.values())[-1]
    x = sum(c.width + 2 for c in table.columns.values()) - last.width
    await pilot.click(table_type, offset=(x, 0))
    await settle(pilot)
    assert kinds[table.sort_col] == last.key.value

    await tap(pilot, "right")  # into the pane
    assert pane in s.focused.ancestors_with_self
    assert shown(pane) and shown(s.focused)
    assert s.has_class(layout.OPEN_CLASS)
    assert shown(mid) == (width >= layout.WIDE), "the pane opens over the table"
    if width < layout.MEDIUM:
        assert not shown(scopes), "narrow: the pane is the whole screen"
    await tap(pilot, "escape")
    assert table.has_focus and not s.has_class(layout.OPEN_CLASS)
    assert shown(table) and shown(pane) == (width >= layout.WIDE)

    await tap(pilot, "left")
    assert scopes.has_focus and shown(scopes)
    assert shown(table) == (width >= layout.MEDIUM), "narrow: the list alone"
    at = scopes.s
    await tap(pilot, "down")
    assert scopes.s != at, "the list moves"
    if width < layout.MEDIUM:
        drawn = str(scopes.render())
        assert "\n" in drawn.strip(), "narrow: the whole list, a row each"
    await tap(pilot, "up", "right")
    assert scopes.s == at and table.has_focus


async def resize_with_the_pane_open(pilot: Any, prefix: str) -> None:
    """Wide → narrow → medium → wide with the pane holding the keys: the
    pane stays on screen, keeps the keys, and `esc` still closes it."""
    s = pilot.app.screen
    await tap(pilot, "right")
    if not s.has_class(layout.OPEN_CLASS):
        await tap(pilot, "right")
    focused = s.focused
    pane = s.query_one(f"#{prefix}-pane")
    assert focused is not None and pane in focused.ancestors_with_self
    for width in (60, 120, 160, 80):
        await pilot.resize_terminal(width, HEIGHT)
        await settle(pilot)
        assert s.has_class(CLASS[width]), width
        assert s.focused is focused and shown(focused), width
    await tap(pilot, "escape")
    assert not s.has_class(layout.OPEN_CLASS)
    assert not shown(pane), "narrow again: the pane hides with the keys gone"
    await pilot.resize_terminal(160, HEIGHT)
    await settle(pilot)
    assert shown(pane) and s.has_class(layout.WIDE_CLASS)


@pytest.mark.parametrize("width", WIDTHS)
async def test_radar_at_every_width(width: int) -> None:
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=(width, HEIGHT)) as pilot:
        await walk_table_screen(
            pilot, width, "r", radar_screen.ModelTable, radar_screen.ScopeList
        )
        s = pilot.app.screen
        # `⏎` on a row is the pane too, and `⏎` on a workspace its card.
        await tap(pilot, "enter")
        assert s.has_class(layout.OPEN_CLASS)
        await tap(pilot, "escape", "left")
        scopes = s.query_one(radar_screen.ScopeList)
        while scopes.scope[1] is None:
            await tap(pilot, "down")
        await tap(pilot, "enter")
        pane = s.query_one(radar_screen.FocusView)
        assert pane.card is not None and pane.has_focus and shown(pane)
        await tap(pilot, "escape")
        assert scopes.has_focus and pane.card is None
        # The frame: the box when there is room, one line when narrow, and
        # the poll state on it either way.
        frame = str(s.query_one("#r-headbox").render())
        assert "fictional" in frame
        assert ("╭" in frame) is (width >= layout.MEDIUM)


@pytest.mark.parametrize("width", [60, 80, 99])
async def test_the_narrow_frame_uses_its_room_and_never_moves_the_strip(
    width: int,
) -> None:
    """The one-line frame cuts its words to the line, not to the box's 28
    columns, and keeps one height for every scope: the strip and the table
    sit on the same rows all session (ADR 0003 §2)."""
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        scopes = s.query_one(radar_screen.ScopeList)
        table = s.query_one(radar_screen.ModelTable)
        frame = str(s.query_one("#r-headbox").render())
        assert "every client · fictional" in frame, frame
        await tap(pilot, "left")
        places = set()
        for _ in s.estate.scopes():
            places.add((scopes.region.y, table.region.y))
            frame = str(s.query_one("#r-headbox").render())
            if scopes.scope[1] is not None:
                # A workspace scope: its line names the workspace whole.
                sub = s.estate.facts(scopes.scope).sub
                assert sub in frame, (sub, frame)
            await tap(pilot, "down")
        await tap(pilot, "R")
        places.add((scopes.region.y, table.region.y))
        assert len(places) == 1, places


@pytest.mark.parametrize("width", [60, 80, 99])
def test_an_empty_scope_line_never_pulls_a_slot_into_the_head_row(
    width: int,
) -> None:
    """A client never signed in has no account, so its scope line can be
    empty. The narrow frame picks the title and the scope line by their
    place, so the slots stay on their own rows, at the same columns, and
    the frame keeps its height. The floor is the line's width."""
    from fabricsensei.cli.screens.brand import box, screen_mark

    line = width - 2
    slots = [clients.slot(n, word) for n, word in enumerate(("a", "b", "c", "d"))]

    def frame(sub: str) -> list[str]:
        rows = [
            Text(), *screen_mark().split("\n"), Text(), Text("A C M E"), Text(sub),
            Text(), *slots, Text(),
        ]  # fmt: skip
        floor = clients.floor([], line)
        drawn = box("fs · clients", rows, bad_share=0.0, empty=True, floor=floor,
                    line=line)  # fmt: skip
        return drawn.plain.split("\n")

    full, empty = frame("ops@acme.example"), frame("")
    assert len(empty) == len(full), (empty, full)
    assert empty[1:] == full[1:], "the slots and the floor do not move"
    assert empty[0].startswith("fs · clients  A C M E")
    assert cell_len(full[-1]) == line, "the floor is the line's width"
    assert clients.floor([]).cell_len == clients.HEAD_W - 2, "the box's floor"


@pytest.mark.parametrize("width", [60, 80])
async def test_the_narrow_frames_of_clients_and_connect_never_move(
    fleet, ran, width: int  # noqa: F811
) -> None:
    for name, list_type in (
        ("clients", clients.ClientList),
        ("auth", clients.ClientList),
        ("connect", connect.StepList),
    ):
        app = host.ScreenApp(host.SCREENS[name])
        async with app.run_test(size=(width, HEIGHT)) as pilot:
            await settle(pilot)
            s = pilot.app.screen
            steps = s.query_one(list_type)
            if not steps.has_focus:
                await tap(pilot, "left")
            places = set()
            for _ in range(6):
                places.add(steps.region.y)
                await tap(pilot, "down")
            assert len(places) == 1, (name, places)


async def test_radar_follows_a_resize_with_the_pane_open() -> None:
    app = radar_screen.RadarApp([], fictional=True)
    async with app.run_test(size=(160, HEIGHT)) as pilot:
        await settle(pilot)
        await resize_with_the_pane_open(pilot, "r")


@pytest.mark.parametrize("width", WIDTHS)
async def test_logs_at_every_width(home, width: int) -> None:  # noqa: F811
    write(*a_week())
    async with logs_app().run_test(size=(width, HEIGHT)) as pilot:
        await walk_table_screen(pilot, width, "l", logs.EventTable, logs.LogScopes)
        # The filter of the pane: only this model, then `esc` clears it.
        s = pilot.app.screen
        await tap(pilot, "right", "m")
        assert s.only is not None and s.only[0] == "model"
        await tap(pilot, "escape")
        await tap(pilot, "escape")
        assert s.only is None


async def test_logs_follows_a_resize_with_the_pane_open(home) -> None:  # noqa: F811
    write(*a_week())
    async with logs_app().run_test(size=(160, HEIGHT)) as pilot:
        await settle(pilot)
        await resize_with_the_pane_open(pilot, "l")


@pytest.mark.parametrize("name", ["clients", "auth"])
@pytest.mark.parametrize("width", WIDTHS)
async def test_clients_and_auth_at_every_width(
    fleet, ran, name: str, width: int  # noqa: F811
) -> None:
    app = host.ScreenApp(host.SCREENS[name])
    async with app.run_test(size=(width, HEIGHT)) as pilot:
        await walk_table_screen(
            pilot, width, "k", clients.ClientTable, clients.ClientList
        )


async def test_clients_follows_a_resize_with_the_pane_open(fleet, ran) -> None:  # noqa: F811
    app = host.ScreenApp(host.SCREENS["clients"])
    async with app.run_test(size=(160, HEIGHT)) as pilot:
        await settle(pilot)
        await resize_with_the_pane_open(pilot, "k")


@pytest.mark.parametrize("width", WIDTHS)
async def test_connect_at_every_width(width: int, monkeypatch) -> None:
    from textual.app import App

    copied: list[str] = []
    monkeypatch.setattr(App, "copy_to_clipboard", lambda _, text: copied.append(text))
    app = host.ScreenApp(host.SCREENS["connect"])
    async with app.run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        assert s.has_class(CLASS[width])
        steps, pane = s.query_one(connect.StepList), s.query_one("#c-pane")
        foot = str(s.query_one("#c-foot").render())
        assert all(cell_len(row) <= width - 2 for row in foot.split("\n"))
        assert connect.RUN_NOTE in foot
        assert steps.has_focus and shown(steps)
        # Narrow: the steps are the whole screen until a step is opened.
        assert shown(s.query_one("#c-mid")) == (width >= layout.MEDIUM)
        for step in range(1, len(connect.STEPS)):
            await tap(pilot, "down")
            assert s.step == step
        await tap(pilot, "down")
        if width < layout.MEDIUM:
            # Narrow: the list is a stack level, and stops at its ends (#303).
            assert s.step == len(connect.STEPS) - 1, "the list stops"
            for _ in connect.STEPS:
                await tap(pilot, "up")
        assert s.step == 0, "the list wraps, or was walked back to the top"
        await tap(pilot, "right")
        assert s.query_one(connect.StepPane).has_focus and shown(pane)
        await tap(pilot, "c")
        assert copied and copied[-1].startswith("fs connect")
        await tap(pilot, "escape")
        assert steps.has_focus and shown(pane) == (width >= layout.WIDE)
        frame = str(s.query_one("#c-headbox").render())
        assert "fs · connect" in frame
        # The box spells the title out; the narrow line names the step (#303).
        title = "C O N N E C T" if width >= layout.MEDIUM else "new client › Name"
        assert title in frame, frame


@pytest.mark.parametrize("width", TINY_TOO)
async def test_the_start_screen_at_every_width(width: int) -> None:
    app = start.StartApp(start.StartScreen(sweep=False))
    async with app.run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        frame = s.query_one(".frame")
        if width < layout.TINY:
            # A phone: one line in place of the frame, and the menu.
            assert not shown(frame) and shown(s.query_one(".mini"))
            assert shown(s.query_one(start.Menu))
        else:
            assert frame.region.width >= start.FRAME_W, "the frame is whole"
        foot = str(s.query_one("#s-foot").render())
        assert start.KEYS in foot


async def test_start_to_radar_resized_and_back(monkeypatch) -> None:
    """Radar from the menu at 160, a resize to 60 there, `esc` back: the
    start screen under it follows the new width too."""
    from fabricsensei.core import demo

    monkeypatch.setenv(demo.FICTIONAL_ENV, "1")
    app = start.StartApp(start.StartScreen(sweep=False))
    async with app.run_test(size=(160, HEIGHT)) as pilot:
        await settle(pilot)
        await tap(pilot, "enter")  # Radar is the first entry
        radar = pilot.app.screen
        assert isinstance(radar, radar_screen.RadarScreen)
        assert radar.has_class(layout.WIDE_CLASS)
        await pilot.resize_terminal(60, HEIGHT)
        await settle(pilot)
        assert radar.has_class(layout.NARROW_CLASS)
        await tap(pilot, "escape", "escape")
        assert isinstance(pilot.app.screen, start.StartScreen)
        assert pilot.app.screen.size.width == 60
        await tap(pilot, "enter")
        again = pilot.app.screen
        assert isinstance(again, radar_screen.RadarScreen)
        await settle(pilot)
        assert again.has_class(layout.NARROW_CLASS)
