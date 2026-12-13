"""Logs — what changed, and who changed it (ADR 0003 §6).

Radar's layout for history, variant A (Age), as locked. Left: the mini frame
(`fs · logs`; events · failed · people · newest) over Radar's scope list, with
event counts. Middle: the events, newest first (mark · when · action · model ·
who). Right: the event's six pinned rows, then its actions.

**It reads the local journal and nothing else.** Opening the screen and walking
it makes zero tenant calls: every row is a row of the activity journal
(ADR 0001 §6), read for the last `WINDOW_DAYS` days with no row cap. `R` is the
one read: it runs the `fs logs` sweep for the scope in view, in a worker,
and spends from the same call budget as Radar.

**Nothing moves** (ADR 0003 §2). The scope list comes from config, the frame is
one height for every scope, and the pane's rows are pinned.

A `views` row is a usage aggregate, not a change, so it never shows here and
never counts.
"""

from __future__ import annotations

import math
import sqlite3
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import cached_property
from typing import Any

from rich.cells import cell_len, set_cell_size
from rich.console import Console, ConsoleOptions, Group, RenderResult
from rich.measure import Measurement
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.dom import NoScreen
from textual.widgets import DataTable, Static
from textual.widgets.data_table import DuplicateKey, RowKey
from textual.widgets.data_table import Row as TableRow

from fabricsensei.cli.activity import workspace_names
from fabricsensei.cli.render import strip_control
from fabricsensei.cli.screens import blip, clipboard, layout
from fabricsensei.cli.screens.brand import HEAD_W, box, pill, screen_mark
from fabricsensei.cli.screens.radar import ScopeList, scope_crumb, skeleton
from fabricsensei.cli.tokens import (
    GLYPH_FAIL,
    GLYPH_PASS,
    GLYPH_WARN,
    KPI_BAD,
    MENU_FG,
    NONE_DASH,
    OK_GREEN,
    TEAL,
    WARN_AMBER,
    duration,
)
from fabricsensei.core import activity as journal
from fabricsensei.core import radar, why
from fabricsensei.core import sweep as sweep_port
from fabricsensei.core.board import TYPE_SEMANTIC_MODEL, fold, portal_url
from fabricsensei.core.profiles import Profile, same_tenant
from fabricsensei.core.runs import type_word
from fabricsensei.fabric import estate as fabric_estate

#: How far back the screen reads. No row cap inside the window.
WINDOW_DAYS = 30

#: How long the scope cursor must rest before the table is filled, in seconds.
#: Radar's `SCHEDULE_DELAY` pattern: a held key is one fill, not one per step.
FILL_DELAY = 0.15

#: The two source wordings, and no third (ADR 0003 §6).
SOURCE_EXACT = "fs · exact"
SOURCE_INFERRED = f"{GLYPH_WARN} inferred from the tenant"

FAIL_STYLE = f"bold {KPI_BAD}"

#: The footer's keys. A narrow footer wraps between two of them (#274).
KEY_PARTS = (
    "↑↓ move",
    "←→ scopes/table/actions",
    "click a header or s/r to sort",
    "⏎ actions",
    "R sweep now",
    "esc back",
    "q quit",
)
KEYS = layout.JOINT.join(KEY_PARTS)


# -- text ---------------------------------------------------------------


def clip(label: str, width: int) -> str:
    """A label cut to `width` cells, with an ellipsis when it was cut."""
    if cell_len(label) <= width:
        return label
    text = Text(label)
    text.truncate(width, overflow="ellipsis")
    return text.plain


# -- the rows -----------------------------------------------------------


@dataclass(frozen=True)
class Row:
    """One journal event, and the names the screen shows for it."""

    event: journal.Event
    #: The workspace's name in the profile's `workspace_map`. Blank when the
    #: map does not hold the row's id: the id itself is never shown.
    workspace: str = ""
    #: The workspace is the account's own "My workspace": its portal link is
    #: `groups/me`, as on the board (`board.portal_url`).
    personal: bool = False

    @property
    def client(self) -> str:
        return self.event.profile

    @property
    def action(self) -> str:
        return self.event.action

    # The names and the key are worked out once a row: a fill, a sort and a
    # filter read them for every row of a long journal (#184).
    @cached_property
    def model(self) -> str:
        return strip_control(self.event.model or "")

    @cached_property
    def who(self) -> str:
        return strip_control(self.event.who or "").strip()

    @property
    def is_refresh(self) -> bool:
        return self.event.action == journal.ACTION_REFRESH

    @property
    def failed(self) -> bool:
        return self.event.failed

    @cached_property
    def key(self) -> str:
        return "/".join(self.event.key())

    @cached_property
    def model_key(self) -> str:
        """One model, by id. A row with no item id falls back to its name."""
        e = self.event
        return f"{e.profile}/{e.workspace_id}/{e.item_id or fold(e.model or '')}"

    @property
    def where(self) -> str:
        return f"{strip_control(self.client)} › {self.workspace or NONE_DASH}"

    @property
    def url(self) -> str:
        """The portal page: the model's for a refresh, else the workspace's.

        A run of a run item (`detail.item_type`) opens the workspace page: no
        item path is proven for a run item yet, and a wrong deep link lands
        on an error page.
        """
        e = self.event
        model = self.is_refresh and not e.detail.get("item_type")
        return portal_url(
            e.workspace_id,
            TYPE_SEMANTIC_MODEL if model else None,
            e.item_id,
            personal=self.personal,
        )


def load(
    profiles: Sequence[Profile], now: datetime, skipped: list[Any] | None = None
) -> list[Row]:
    """Every journal row of these clients in the window. Zero tenant calls.

    No row cap: the window is the only limit. A `views` row is left out. A row
    of a client that is no longer in `profiles.yml` is left out too: no scope
    could show it.

    A stored row that can not be parsed is left out and appended to `skipped`:
    one bad row never costs the rest. Two rows with one natural key (stamps
    that differ only in precision) are one event: the first is kept.
    """
    names = {profile.name: workspace_names(profile) for profile in profiles}
    events = journal.query(
        since=now - timedelta(days=WINDOW_DAYS),
        limit=None,
        unreadable=skipped if skipped is not None else [],
    )
    by_name = {profile.name: profile for profile in profiles}
    personal: dict[tuple[str, str], bool] = {}
    rows: dict[str, Row] = {}
    for event in events:
        if event.action == journal.ACTION_VIEWS or event.profile not in names:
            continue
        # A client name reused for another tenant: the old tenant's rows are
        # not this client's.
        current = by_name[event.profile].tenant_id
        if same_tenant(event.tenant_id) != same_tenant(current):
            continue
        place = (event.profile, event.workspace_id)
        if place not in personal:
            personal[place] = is_personal(by_name[event.profile], event.workspace_id)
        row = Row(
            event,
            names[event.profile].get(event.workspace_id, ""),
            personal=personal[place],
        )
        rows.setdefault(row.key, row)
    return list(rows.values())


def _is_personal(profile: Profile, workspace_id: str) -> bool:
    """Whether a workspace is the account's "My workspace", from this
    machine's snapshot of the workspace list only: zero tenant calls."""
    with fabric_estate.open_client(profile, cached_only=True) as client:
        return client.is_personal(workspace_id)


#: Whether a workspace of a profile is "My workspace". Tests set a fake here.
is_personal: Callable[[Profile, str], bool] = _is_personal


def is_person(who: str) -> bool:
    """Whether a `who` names a person. `schedule` is not one, nor is a blank."""
    return bool(who) and fold(who) != fold(journal.WHO_SCHEDULE)


def count(n: int, word: str) -> str:
    """`1 workspace`, `2 workspaces`."""
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def rows_in(
    estate: radar.Estate, scope: radar.Scope, rows: Sequence[Row]
) -> list[Row]:
    ci, wi = scope
    if ci is None:
        return list(rows)
    client = estate.clients[ci]
    out = [row for row in rows if row.client == client.name]
    if wi is None:
        return out
    space = client.spaces[wi]
    return [row for row in out if row.event.workspace_id == space.id]


def mark_of(row: Row) -> Text:
    """`✓`/`✗` for a refresh, `•` for any other action (ADR 0003 §6).

    A refresh that ended with a status this version cannot map is `⚠`: it is
    neither a pass nor a failure.
    """
    if not row.is_refresh:
        return Text("•", style="dim")
    if row.failed:
        return Text(GLYPH_FAIL, style=FAIL_STYLE)
    if str(row.event.detail.get("result") or "").lower() == "ok":
        return Text(GLYPH_PASS, style=OK_GREEN)
    return Text(GLYPH_WARN, style=WARN_AMBER)


def age(moment: datetime, now: datetime) -> tuple[str, str]:
    """(word, style) for how long ago. Today reads bright, older than 7d dim."""
    secs = (now - moment).total_seconds()
    style = TEAL if secs < 86400 else ("" if secs < 86400 * 7 else "dim")
    return blip.age(moment, now).plain, style


#: The reason of a failure that has a payload no class of `fs why` matched,
#: and that names no error code.
UNKNOWN_REASON = "unknown error"


def _reason(profile: Profile, row: Row) -> str | None:
    """Why a failed refresh failed, from the run history this machine already
    holds. Zero tenant calls (#184).

    The journal row keeps no failure text (#72). The snapshot of the run
    history that wrote it does: the run is found by its request id, else by
    its end, and its payload goes through the matcher of `fs why`
    (`core.why`). The answer is the title of the class it matched, else the
    error code, redacted, else `unknown error`. `None` when the snapshot holds
    no such run, or no payload for it.
    """
    event = row.event
    if not (row.is_refresh and row.failed and event.item_id):
        return None
    item_type = str(event.detail.get("item_type") or "")
    runs = fabric_estate.cached_runs(
        profile, event.workspace_id, event.item_id, run_item=bool(item_type)
    )
    if runs is None:
        return None
    wanted = str(event.detail.get("request_id") or "")
    run = next((r for r in runs if wanted and r.id == wanted), None) or next(
        (r for r in runs if r.end_utc is not None and r.end_utc == event.when), None
    )
    if run is None or not run.error:
        return None
    kind = type_word(item_type) if item_type else "model"
    match = why.explain(run.error, kind=kind if kind in why.KINDS else None)
    if match.error_class is not None:
        return match.error_class.title
    return strip_control(match.code) if match.code else UNKNOWN_REASON


#: The reason of a failed refresh. Tests set a fake here.
reason_of: Callable[[Profile, Row], str | None] = _reason


def change(row: Row, reason: str | None = None) -> str:
    """What the event says happened, in one short line.

    A refresh says its state, the reason of a failure when the run history
    on this machine holds it (`reason_of`), and how long it took. Only words
    this tool wrote, or the title of an `fs why` class: no URL and no raw
    tenant text.
    """
    detail = row.event.detail
    parts: list[str] = []
    result = detail.get("result") or detail.get("verify")
    if result:
        parts.append(strip_control(result))
    if reason:
        parts.append(strip_control(reason))
    if row.is_refresh:
        seconds = detail.get("duration_s")
        # A hand-edited or damaged number draws nothing: `int(inf)` raises.
        if (
            isinstance(seconds, (int, float))
            and not isinstance(seconds, bool)
            and math.isfinite(seconds)
            and seconds >= 0
        ):
            parts.append(f"took {duration(seconds)}")
    elif detail.get("basis"):
        parts.append(f"read from {strip_control(detail['basis'])}")
    return " · ".join(parts) or NONE_DASH


# -- the head -----------------------------------------------------------


def head(
    estate: radar.Estate,
    scope: radar.Scope,
    rows: Sequence[Row],
    now: datetime,
    *,
    line: int | None = None,
    tiny: bool = False,
) -> Text:
    """The mini frame for one scope: `fs · logs`, four pinned number slots.

    An empty scope keeps the four rows: three blank, one that says so. The
    floor is the failed share of the scope's refreshes. `line`: the same frame
    as one line, for a narrow screen (#274), which names the scope as
    `client › workspace` (#303); `tiny`: two lines, under 60.
    """
    # The words get the room the frame has: the box, or the narrow line.
    inner = (HEAD_W if line is None else line) - 2
    ci, wi = scope
    if ci is None:
        title, sub = "L O G S", Text("every client", style="dim")
    else:
        client = estate.clients[ci]
        title = radar.spaced(strip_control(client.name))
        sub = (
            Text(clip(strip_control(client.spaces[wi].name), inner - 2), style=TEAL)
            if wi is not None
            else Text("every workspace", style="dim")
        )
    people = {fold(row.who) for row in rows if is_person(row.who)}
    newest = max((row.event.when for row in rows), default=None)
    slots = [
        (str(len(rows)), "events"),
        (str(sum(1 for row in rows if row.failed)), "failed"),
        (str(len(people)), "people"),
        (age(newest, now)[0] if newest else "", "newest"),
    ]
    if rows:
        numbers = [
            Text.assemble(
                (f"{value:>5}", f"bold {TEAL}"), (f"  {label:<10}", "dim")
            )
            for value, label in slots
        ]
    else:
        numbers = [Text(" " * 17) for _ in slots]
        numbers[1] = Text("no activity".center(17), style="dim")
    refreshes = [row for row in rows if row.is_refresh]
    bad = sum(1 for row in refreshes if row.failed)
    return box(
        "fs · logs",
        [
            Text(),
            *screen_mark().split("\n"),
            Text(),
            Text(clip(title, inner - 2), style=f"bold {TEAL}"),
            sub,
            Text(),
            *numbers,
            Text(),
        ],
        bad_share=bad / len(refreshes) if refreshes else 0.0,
        empty=not refreshes,
        line=line,
        crumb=[
            (strip_control(word), style)
            for word, style in scope_crumb(estate, scope)
        ],
        tiny=tiny,
    )


class LogScopes(ScopeList):
    """Radar's scope list. The number is events, not failures."""

    def action_move(self, step: int) -> None:
        at = self.next_row(step)
        if at == self.s:
            return  # narrow: the first or the last row, nothing changes
        self.s = at
        self.paint()
        self.call_after_refresh(self.keep_in_view)
        screen = self.screen
        if isinstance(screen, LogsScreen):
            screen.scope_changed()

    def paint(self) -> None:
        try:
            screen = self.screen
        except NoScreen:
            return  # the last `esc` popped the screen before this repaint ran
        if not isinstance(screen, LogsScreen):
            return
        estate = screen.estate
        out = Text()
        width = self.room()
        for n, (ci, wi) in enumerate(self.scopes):
            if n:
                out.append("\n")
            if ci is None:
                label = "All clients"
            elif wi is None:
                label = strip_control(estate.clients[ci].name)
            else:
                label = f"  {strip_control(estate.clients[ci].spaces[wi].name)}"
            if layout.stacked(self):
                label = self.fit_label(label, width)
            else:
                label = clip(label, width)
            on = n == self.s
            if on and self.has_focus:
                out.append_text(pill(set_cell_size(label, width), True, width))
            else:
                plain = MENU_FG if wi is None else "dim"
                style = f"bold {TEAL}" if on else plain
                out.append(f"  {set_cell_size(label, width)}  ", style)
            count = screen.counts.get((ci, wi), 0)
            out.append(f" {count}" if count else "", style="dim")
        self.update(out)


# -- the table ----------------------------------------------------------

#: kind → (header, fixed width or None for the flexible one)
COLUMNS: dict[str, tuple[str, int | None]] = {
    "mark": ("", 1),
    "age": ("when", 5),
    "action": ("action", 10),
    "model": ("model", None),
    "who": ("who", 14),
}
KINDS = tuple(COLUMNS)
#: A narrow table gives way in this order (#274): `who` shrinks to its floor,
#: then `who`, `action` and `when` go, first one first. The mark and the
#: model always stay.
DROP = ("who", "action", "age")
SHRINK = {"who": 8}

SORT_KEYS: dict[str, Callable[[Row], Any]] = {
    "mark": lambda row: (not row.is_refresh, not row.failed),
    "age": lambda row: row.event.when,
    "action": lambda row: row.action,
    "model": lambda row: fold(row.model),
    "who": lambda row: fold(row.who),
}


def cell_text(kind: str, row: Row, width: int, now: datetime) -> Text:
    """The words and the style of one cell."""
    if kind == "mark":
        return mark_of(row)
    if kind == "age":
        label, style = age(row.event.when, now)
        return Text(label.rjust(width), style=style)
    if kind == "action":
        return Text(row.action, style=FAIL_STYLE if row.failed else "")
    if kind == "model":
        return Text(clip(row.model or NONE_DASH, width), style="bold")
    return Text(clip(row.who.split("@")[0], width), style="dim")


class Cell:
    """One cell, drawn only when it is on screen (#184).

    A fill of a long journal puts every row in the table, and the table
    measures every cell it is given. Every column has a fixed width, so the
    measure is that width, and the words are made when the cell is first
    drawn or read. 20,000 rows then cost what the rows on screen cost.
    """

    __slots__ = ("_kind", "_now", "_row", "_text", "_width")

    def __init__(self, kind: str, row: Row, width: int, now: datetime) -> None:
        self._kind, self._row, self._width, self._now = kind, row, width, now
        self._text: Text | None = None

    @property
    def text(self) -> Text:
        if self._text is None:
            self._text = cell_text(self._kind, self._row, self._width, self._now)
        return self._text

    @property
    def plain(self) -> str:
        return self.text.plain

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        yield self.text

    def __rich_measure__(
        self, console: Console, options: ConsoleOptions
    ) -> Measurement:
        return Measurement(self._width, self._width)


class RowCells(dict):
    """The cells of one table row, each made when the table first reads it.

    The table reads the cells of the rows it draws, so a fill of 20,000 rows
    makes one of these a row and the cells of one screen (#184).
    """

    __slots__ = ("_now", "_row", "_widths")

    def __init__(self, row: Row, widths: Sequence[int], now: datetime) -> None:
        super().__init__()
        self._row, self._widths, self._now = row, widths, now

    def __missing__(self, column: Any) -> Cell:
        kind = str(getattr(column, "value", column))
        if kind not in COLUMNS:
            raise KeyError(column)
        made = Cell(kind, self._row, self._widths[KINDS.index(kind)], self._now)
        self[column] = made
        return made


class EventTable(layout.ClickTable, DataTable):
    """The events in scope, newest first. Click a header to sort."""

    BINDINGS = [
        Binding("left,h", "screen.to_scope", show=False),
        Binding("right,l", "screen.to_pane", show=False),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
    ]
    DEFAULT_CSS = layout.table_css("EventTable")

    def __init__(self) -> None:
        super().__init__(cursor_type="row", zebra_stripes=False)
        self.sort_col, self.reverse = 1, True  # newest first
        self.rows_by_key: dict[str, Row] = {}

    def shown(self) -> dict[str, int]:
        """The columns that fit the table's width, and their widths."""
        return layout.fit(
            {k: COLUMNS[k][1] for k in KINDS},
            self.size.width or 90,
            drop=DROP,
            shrink=SHRINK,
        )

    def widths(self) -> list[int]:
        return list(self.shown().values())

    def cells(self, row: Row, widths: tuple[int, ...], now: datetime) -> RowCells:
        """The cells of one row. A sort or a filter fills the table again with
        the same widths and the same clock: the cells of the last fill are
        kept on the row and used again, words and all."""
        kept = row.__dict__.get("_cells")
        if kept is not None and kept._widths == widths and kept._now == now:
            return kept
        made = RowCells(row, widths, now)
        object.__setattr__(row, "_cells", made)  # a frozen row
        return made

    def _update_dimensions(self, new_rows: Any) -> None:
        """Measure new rows only when a width can follow the content.

        DataTable measures every cell of every new row, to size a column that
        has no width and a row that has no height. Every column here has a
        fixed width and every row one line, so a measure changes nothing, and
        at 20,000 rows it was most of the cost of a fill (#184).
        """
        if any(column.auto_width for column in self.columns.values()):
            super()._update_dimensions(new_rows)

    def fill(self, rows: Sequence[Row], now: datetime, keep: str | None = None) -> None:
        ordered = sorted(rows, key=lambda row: row.event.when, reverse=True)
        ordered.sort(key=SORT_KEYS[KINDS[self.sort_col]], reverse=self.reverse)
        self.clear(columns=True)
        shown = self.shown()
        # One width per kind, in `KINDS` order; a column a narrow table left
        # out is 0 and never drawn (#274).
        widths = tuple(shown.get(kind, 0) for kind in KINDS)
        for kind, width in shown.items():
            on = KINDS.index(kind) == self.sort_col
            arrow = (" ▼" if self.reverse else " ▲") if on else ""
            header = Text.assemble(
                (COLUMNS[kind][0], f"bold {TEAL}" if arrow else ""), (arrow, TEAL)
            )
            self.add_column(header, width=width, key=kind)
        self.rows_by_key = {}
        for row in ordered:
            # One key, one table row: a second would raise.
            self.rows_by_key.setdefault(row.key, row)
        cells = self.cells
        self.put_rows(
            [(key, cells(row, widths, now)) for key, row in self.rows_by_key.items()]
        )
        if keep and keep in self.rows_by_key:
            self.move_cursor(row=self.get_row_index(keep))

    def put_rows(self, rows: Sequence[tuple[str, RowCells]]) -> None:
        """`add_row` for each row, in one pass (#184).

        `add_row` sets the cursor and asks for an idle pass for every row it
        adds, and wants every cell made first. This does what `add_row` does,
        once for the whole batch, and keeps each row's cells lazy. A Textual
        that no longer has these parts gets the plain `add_row` loop.
        """
        columns = [column.key for column in self.ordered_columns]
        try:
            locations, data, new = self._row_locations, self._data, self._new_rows
        except AttributeError:
            for key, cells in rows:
                self.add_row(*(cells[column] for column in columns), key=key)
            return
        start = self.row_count
        for index, (key, cells) in enumerate(rows, start):
            row_key = RowKey(key)
            if row_key in locations:
                raise DuplicateKey(f"The row key {row_key!r} already exists.")
            locations[row_key] = index
            data[row_key] = cells
            self.rows[row_key] = TableRow(row_key, 1, None, False)
            new.add(row_key)
        if not rows:
            return
        self._require_update_dimensions = True
        self.cursor_coordinate = self.cursor_coordinate
        if start == 0 and columns and self.show_cursor and self.cursor_type != "none":
            self._highlight_cursor()
        self._update_count += 1
        self.check_idle()

    def on_resize(self) -> None:
        if self.rows_by_key and self.columns and self.size.width:
            if [c.width for c in self.columns.values()] != self.widths():
                screen = self.screen
                if isinstance(screen, LogsScreen):
                    screen.refill()

    def current_key(self) -> str | None:
        if not self.row_count:
            return None
        return self.coordinate_to_cell_key(self.cursor_coordinate).row_key.value


# -- the pane -----------------------------------------------------------


def actions_for(row: Row) -> list[tuple[str, str, str]]:
    """(label, key, kind): what the pane can do for this one event."""
    out = [
        ("Open in portal", "o", "open"),
        ("Copy link", "c", "copy"),
        ("Only this model", "m", "model"),
    ]
    if is_person(row.who):
        out.append((f"Only {clip(row.who.split('@')[0], 10)}", "p", "person"))
    return [*out, ("Back", "esc", "back")]


class EventView(Static, can_focus=True):
    """One event: its six rows, then its actions."""

    BINDINGS = [
        Binding("up,k", "move(-1)", show=False),
        Binding("down,j", "move(1)", show=False),
        Binding("enter", "run", show=False),
        Binding("o", "do('open')", show=False),
        Binding("c", "do('copy')", show=False),
        Binding("m", "do('model')", show=False),
        Binding("p", "do('person')", show=False),
        Binding("left,h", "screen.to_table", show=False),
    ]
    DEFAULT_CSS = "EventView { height: auto; padding: 0 1; }"

    def __init__(self) -> None:
        super().__init__("")
        self.row: Row | None = None
        self.now = datetime.now(UTC)
        self.k = 0

    def show(self, row: Row | None, now: datetime | None = None) -> None:
        if row is None or self.row is None or row.key != self.row.key:
            self.k = 0
        self.row = row
        self.now = now or self.now
        self.paint()

    def on_focus(self) -> None:
        self.call_after_refresh(self.paint)

    def on_blur(self) -> None:
        self.call_after_refresh(self.paint)

    def action_move(self, step: int) -> None:
        if self.row:
            if layout.goes_up(self, step, self.k == 0):
                self.screen.action_to_table()  # type: ignore[attr-defined]
                return
            self.k = layout.step(self, self.k, step, len(actions_for(self.row)))
            layout.arrived(self, self.k == 0)
            self.paint()

    def action_run(self) -> None:
        if self.row:
            self.action_do(actions_for(self.row)[self.k][2])

    def action_do(self, kind: str) -> None:
        screen = self.screen
        if self.row is None or not isinstance(screen, LogsScreen):
            return
        screen.act(self.row, kind)

    def paint(self) -> None:
        row = self.row
        if row is None:
            self.update(Text("no activity in this scope", style="dim"))
            return
        local = row.event.when.astimezone()
        # The label column is pinned and the value column takes what is left,
        # so a long value is cut with `…` and never squeezes a label.
        facts = Table.grid(padding=(0, 2), expand=True)
        facts.add_column(style="dim", min_width=7, max_width=7, no_wrap=True)
        facts.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        facts.add_row(
            Text("when"),
            Text.assemble(
                (f"{local:%d %b %Y %H:%M}", "bold"),
                (f"  {age(row.event.when, self.now)[0]} ago", "dim"),
            ),
        )
        facts.add_row(
            Text("who"), Text(row.who) if row.who else Text(NONE_DASH, style="dim")
        )
        facts.add_row(
            Text("source"),
            Text(SOURCE_INFERRED, style=WARN_AMBER)
            if row.event.inferred
            else Text(SOURCE_EXACT),
        )
        facts.add_row(Text("model"), Text(row.model or NONE_DASH))
        facts.add_row(Text("where"), Text(row.where, style="dim"))
        screen = self.screen
        reason = screen.reason(row) if isinstance(screen, LogsScreen) else None
        facts.add_row(
            Text("change"),
            Text(change(row, reason), style=KPI_BAD if row.failed else ""),
        )
        acts = Table.grid(padding=(0, 2))
        acts.add_column(no_wrap=True, min_width=19)
        acts.add_column(no_wrap=True)
        rows = actions_for(row)
        for n in range(5):  # five fixed rows: the pane never reflows
            if n < len(rows):
                label, key, _ = rows[n]
                on = n == self.k and self.has_focus
                acts.add_row(
                    pill(label, on, 15), Text(key, style=TEAL if on else "dim")
                )
            else:
                acts.add_row(Text(), Text())
        self.update(
            Group(
                Text.assemble(
                    mark_of(row),
                    " ",
                    (row.action, f"bold {TEAL}"),
                    no_wrap=True,
                    overflow="ellipsis",
                ),
                Text(
                    row.model or NONE_DASH,
                    style="dim",
                    no_wrap=True,
                    overflow="ellipsis",
                ),
                Text(),
                facts,
                Text(),
                Text("actions", style="dim"),
                acts,
            )
        )


# -- the sweep ----------------------------------------------------------

#: Where the app keeps "a sweep is running". On the app, so every Logs screen
#: of one run reads the same flag.
SWEEPING = "fs_logs_sweeping"


def sweep(profile: Profile, workspace_ids: Sequence[str]) -> sweep_port.SweepResult:
    """Run the `fs logs` sweep for these workspaces and write its rows.

    The same read and the same per-row guard as `fs logs --sweep`, for a
    part of the profile. It returns what it read and never raises: a backend
    that fails in a new way is a note, like every other failed read.
    """
    try:
        sweeper = sweep_port.resolve_sweeper()
        if sweeper is None:
            return sweep_port.SweepResult(
                notes=("no sweep backend in this version",),
                failed_workspaces=tuple(workspace_ids),
            )
        # The whole client resumes where its last sweep stopped, as
        # `fs logs --sweep` does (#184). A part of it reads every workspace.
        whole = {w.casefold() for w in sweep_port.linked_ids(profile)}
        resumes = {w.casefold() for w in workspace_ids} == whole
        order = (
            sweep_port.resume_order(profile.name, workspace_ids)
            if resumes
            else list(workspace_ids)
        )
        result = sweep_port.sweep_profile(
            profile=profile.name,
            tenant_id=profile.tenant_id,
            workspace_ids=order,
            sweeper=sweeper,
            include_usage=False,
            account=profile,
        )
        if resumes:
            # No note: the status line says how many workspaces it swept, and
            # the words of the screen stay as locked (ADR 0003).
            sweep_port.keep_resume(profile.name, workspace_ids, order, result)
        wrote = journal.ingest_guarded(result.events)
    except Exception as exc:  # noqa: BLE001 - a worker must never raise
        return sweep_port.SweepResult(
            notes=(f"sweep failed ({sweep_port.describe_failure(exc)})",),
            failed_workspaces=tuple(workspace_ids),
        )
    return replace(result, written=len(wrote.added), refused=len(wrote.refused))


def sweep_notes(profile: Profile, result: sweep_port.SweepResult) -> list[str]:
    """The sweep's notes for one client, with names in place of ids."""
    names = {**{v: k for k, v in profile.watch.items()}, **workspace_names(profile)}
    out: list[str] = []
    for note in result.notes:
        if "AuthRequiredError" in note:
            note = "sign-in needed"
        for workspace_id, name in names.items():
            note = note.replace(workspace_id, name)
        line = f"{strip_control(profile.name)}: {strip_control(note)}"
        if line not in out:
            out.append(line)
    if result.refused:
        out.append(
            f"{strip_control(profile.name)}: {result.refused} row(s) not stored"
        )
    return out


def sweep_line(
    results: Sequence[tuple[Profile, sweep_port.SweepResult]], asked: int
) -> Text:
    """The one status line of a finished sweep: what it read, then its note."""
    swept = sum(len(result.workspaces) for _, result in results)
    new = sum(result.written for _, result in results)
    notes = [
        note
        for profile, result in results
        for note in sweep_notes(profile, result)
    ]
    if not notes:
        return Text.assemble(
            ("› swept ", TEAL),
            (count(swept, "workspace"), f"bold {TEAL}"),
            (f" · {new} new", "dim"),
        )
    more = f" · +{len(notes) - 1} more" if len(notes) > 1 else ""
    out = Text(
        f"› {GLYPH_WARN} swept {swept} of {count(asked, 'workspace')} · {new} new"
        f" · {notes[0]}{more}",
        style=WARN_AMBER,
    )
    out.truncate(150, overflow="ellipsis")
    return out


# -- the screen ---------------------------------------------------------


class LogsScreen(layout.Reflow):
    """Left: frame + scopes. Middle: the events. Right: the event. A narrower
    terminal folds them by the width rule (`layout`)."""

    DEFAULT_CSS = layout.screen_css("LogsScreen", "l") + """
    LogsScreen #l-bar { height: 2; }
    """
    PREFIX = "l"
    KEY_PARTS = KEY_PARTS
    BINDINGS = [
        Binding("escape", "back", show=False),
        Binding("s", "next_sort", show=False),
        Binding("r", "reverse", show=False),
        Binding("R", "sweep", show=False),
    ]

    def __init__(
        self,
        profiles: Sequence[Profile],
        *,
        clock: Callable[[], datetime] | None = None,
        start: str | None = None,
    ) -> None:
        super().__init__()
        self.profiles = list(profiles)
        self.clock = clock or (lambda: datetime.now(UTC))
        #: The scopes, from local config alone. Never a read.
        self.estate = skeleton(self.profiles)
        #: The scope the screen opens on: the client named, else all.
        names = [p.name for p in self.profiles]
        first = (names.index(start), None) if start in names else radar.ALL
        scopes = self.estate.scopes()
        self._start = scopes.index(first) if first in scopes else 0
        self.all_rows: list[Row] = []
        self.counts: Mapping[radar.Scope, int] = {}
        #: When the journal was last read: every age on screen counts from it.
        self.at = self.clock()
        self.only: tuple[str, str, str] | None = None  # (kind, value, label)
        #: The row whose own status line is held back (`say`).
        self._held: str | None = None
        #: Whether the last journal read failed.
        self.unread = False
        #: Stored rows the last read could not parse, and left out.
        self.skipped = 0
        #: The pending table fill of a scope move (`_want_fill`).
        self._fill_timer: Any = None
        #: The reason of each failed row looked up so far (`reason`), by key.
        self._reasons: dict[str, str | None] = {}

    @property
    def busy(self) -> bool:
        """Whether a sweep runs. One at a time for the whole app, not for one
        screen: a thread worker cannot be stopped mid-read, so a sweep outlives
        an `esc`, and Logs opened again must not start a second one on the
        same tenants and the same call budget."""
        return bool(getattr(self.app, SWEEPING, False))

    @busy.setter
    def busy(self, value: bool) -> None:
        setattr(self.app, SWEEPING, value)

    def compose(self) -> ComposeResult:
        with Horizontal(id="l-body"):
            with Vertical(id="l-left"):
                yield Static("", id="l-headbox")
                yield LogScopes(self.estate.scopes(), self._start)
            with Vertical(id="l-mid"):
                yield Static("", id="l-bar")
                yield EventTable()
            with Vertical(id="l-pane"):
                yield EventView()
        yield Static("", id="l-hint")
        yield Static(Text(KEYS, style="dim"), id="l-foot")

    def reflowed(self) -> None:
        self._paint_head()
        self.query_one(LogScopes).paint()

    def on_mount(self) -> None:
        self._read_journal()
        # Pad the frame to its tallest scope once: the list under it then sits
        # on one row all session, whatever the scope (ADR 0003 §2).
        self._head_h = max(
            len(self._head(scope).split("\n")) for scope in self.estate.scopes()
        )
        self.refill()
        self._paint_head()
        self.query_one(LogScopes).paint()
        self.query_one(EventTable).focus()
        if self.skipped and self.query_one(EventTable).row_count:
            self.say(self._skipped_note(), hold=True)

    # -- state ----------------------------------------------------------

    @property
    def scope(self) -> radar.Scope:
        return self.query_one(LogScopes).scope

    def _read_journal(self) -> None:
        """Read the window from the local journal. Zero tenant calls."""
        self.at = self.clock()
        self.unread = False
        self._reasons = {}  # a sweep may have read a newer run history
        skipped: list[Any] = []
        try:
            self.all_rows = load(self.profiles, self.at, skipped)
        except (journal.ActivityError, OSError, sqlite3.Error):
            # A journal that will not read is an empty screen that says so,
            # never a traceback.
            self.all_rows = []
            self.unread = True
        self.skipped = len(skipped)
        self.counts = {
            scope: len(rows_in(self.estate, scope, self.all_rows))
            for scope in self.estate.scopes()
        }

    def rows(self) -> list[Row]:
        out = rows_in(self.estate, self.scope, self.all_rows)
        if self.only:
            kind, value, _ = self.only
            out = [
                row
                for row in out
                if (row.model_key if kind == "model" else fold(row.who)) == value
            ]
        return out

    def reason(self, row: Row) -> str | None:
        """The reason of a failed refresh (`reason_of`), looked up once a row.
        Only a failed refresh is looked up, and only from the snapshot."""
        if not (row.is_refresh and row.failed):
            return None
        if row.key not in self._reasons:
            profile = next((p for p in self.profiles if p.name == row.client), None)
            self._reasons[row.key] = (
                reason_of(profile, row) if profile is not None else None
            )
        return self._reasons[row.key]

    def _skipped_note(self) -> Text:
        return Text(
            f"› {GLYPH_WARN} {count(self.skipped, 'journal row')} could not be "
            "read · not shown",
            style=WARN_AMBER,
        )

    def _want_fill(self) -> None:
        """Fill the table once the scope cursor rests.

        A fill draws every row in scope, and that is the slow part of a long
        journal. Holding `↓` on the scope list is then one fill, not one for
        each scope on the way.
        """
        if self._fill_timer is not None:
            self._fill_timer.stop()
        self._fill_timer = self.set_timer(FILL_DELAY, self.refill)

    def refill(self) -> None:
        if self._fill_timer is not None:
            self._fill_timer.stop()
            self._fill_timer = None
        table = self.query_one(EventTable)
        table.fill(self.rows(), self.at, table.current_key())
        self._paint_bar()
        if not table.row_count:  # nothing here: clear the pane, say why
            self.query_one(EventView).show(None)
            if self.unread:
                self.say(
                    Text(
                        f"› {GLYPH_WARN} the activity journal could not be read",
                        style=WARN_AMBER,
                    )
                )
            elif self.skipped:
                self.say(self._skipped_note())
            else:
                self.say(
                    Text("› no activity in this scope · R sweeps it", style="dim")
                )

    def _head(self, scope: radar.Scope) -> Text:
        return head(
            self.estate, scope, rows_in(self.estate, scope, self.all_rows), self.at
        )

    def _paint_head(self) -> None:
        if self.narrow:
            # One line and the meter: the frame's words, no mark (#274).
            # Its height is the width's alone: nothing under it moves.
            scope = self.scope
            rows = rows_in(self.estate, scope, self.all_rows)
            text = head(
                self.estate, scope, rows, self.at, line=self.line, tiny=self.tiny
            )
        else:
            text = self._head(self.scope)
            text.append("\n" * (self._head_h - len(text.split("\n"))))
        self.query_one("#l-headbox", Static).update(text)

    def _paint_bar(self) -> None:
        """Two fixed rows over the table. The second names the filter."""
        only = Text()
        if self.only:
            only = Text.assemble(
                ("only ", "dim"),
                (self.only[2], f"bold {TEAL}"),
                ("   esc clears", "dim"),
            )
        self.query_one("#l-bar", Static).update(Text.assemble("\n", only))

    def say(self, text: Text, *, hold: bool = False) -> None:
        """Write the status line.

        A re-filled table highlights its cursor row again, a moment later, and
        that would write the row's own line over this one. `hold` keeps this
        line until the cursor is on another row.
        """
        self._held = self.query_one(EventTable).current_key() if hold else None
        self.query_one("#l-hint", Static).update(text)

    def set_filter(self, kind: str, value: str, label: str) -> None:
        self.only = (kind, value, label)
        self.refill()
        self.query_one(EventTable).focus()
        self.say(
            Text.assemble(
                ("› only ", TEAL),
                (label, f"bold {TEAL}"),
                ("  · esc clears", "dim"),
            ),
            hold=True,
        )

    # -- the sweep ------------------------------------------------------

    def targets(self) -> list[tuple[Profile, list[str]]]:
        """The scope in view as (profile, workspace ids) for the sweep."""
        ci, wi = self.scope
        by_name = {profile.name: profile for profile in self.profiles}
        out: list[tuple[Profile, list[str]]] = []
        for c, client in enumerate(self.estate.clients):
            if ci is not None and c != ci:
                continue
            ids = [
                space.id
                for w, space in enumerate(client.spaces)
                if wi is None or w == wi
            ]
            if ids and client.name in by_name:
                once = {workspace.casefold(): workspace for workspace in ids}
                out.append((by_name[client.name], list(once.values())))
        return out

    def action_sweep(self) -> None:
        if self._fill_timer is not None:
            self.refill()  # or the waiting fill writes over the sweep's line
        if self.busy:
            self.say(Text("› already sweeping · one read at a time", style="dim"))
            return
        targets = self.targets()
        asked = sum(len(ids) for _, ids in targets)
        if not asked:
            self.say(Text("› no workspace to sweep in this scope", style="dim"))
            return
        self.busy = True
        self.say(Text(f"› sweeping {count(asked, 'workspace')} …", style=TEAL))
        app = self.app
        self.run_worker(
            lambda: self._sweep(app, targets, asked), thread=True, group="logs-sweep"
        )

    def _sweep(
        self, app: App[Any], targets: list[tuple[Profile, list[str]]], asked: int
    ) -> None:
        """One tenant at a time. A stop ends that tenant's sweep, never the
        others'. When the screen is gone (`esc`), no further tenant is asked:
        the read in flight ends, and its rows stay in the journal."""
        results: list[tuple[Profile, sweep_port.SweepResult]] = []
        try:
            for profile, ids in targets:
                if not self.is_attached:
                    break
                results.append((profile, sweep(profile, ids)))
        finally:
            app.call_from_thread(self._swept, app, results, asked)

    def _swept(
        self,
        app: App[Any],
        results: Sequence[tuple[Profile, sweep_port.SweepResult]],
        asked: int,
    ) -> None:
        # The flag is the app's, so it is cleared through the app: this screen
        # may be gone, and then nothing of it is drawn.
        setattr(app, SWEEPING, False)
        if not self.is_attached:
            return
        self._read_journal()
        self.refill()
        self._paint_head()
        self.query_one(LogScopes).paint()
        self.say(sweep_line(results, asked), hold=True)

    # -- events ---------------------------------------------------------

    def scope_changed(self) -> None:
        # The frame follows the cursor at once. The table waits for it to rest.
        self._paint_head()
        self._want_fill()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        table = self.query_one(EventTable)
        row = table.rows_by_key.get(event.row_key.value) if event.row_key else None
        if row is None or row.key != table.current_key():
            return  # a fill passes over other rows on its way to the cursor
        self.query_one(EventView).show(row, self.at)
        if row.key == self._held:
            return
        out = Text.assemble(
            ("› ", TEAL),
            (
                f"{strip_control(row.client)}/{row.workspace or NONE_DASH}"
                f"/{row.model or NONE_DASH}",
                f"bold {TEAL}",
            ),
            (f"   {row.action} · {change(row, self.reason(row))}", "dim"),
        )
        out.truncate(150, overflow="ellipsis")
        self.say(out)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.action_to_pane()

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        # By key: a narrow table shows fewer columns than it sorts by (#274).
        self._sort(KINDS.index(str(event.column_key.value)))

    # -- actions --------------------------------------------------------

    def act(self, row: Row, kind: str) -> None:
        """Run one pane action. None of them reads a tenant."""
        name = row.model or NONE_DASH
        if kind == "open":
            webbrowser.open(row.url)
            # The words, not the link: the link holds the workspace id.
            self.say(
                Text.assemble(("› opened ", TEAL), (f"{name} in the portal", "dim"))
            )
        elif kind == "copy":
            outcome = clipboard.copy(self.app, row.url)
            self.say(clipboard.line(outcome, f"the link to {name}"))
        elif kind == "model":
            self.set_filter("model", row.model_key, name)
        elif kind == "person" and is_person(row.who):
            self.set_filter("who", fold(row.who), row.who.split("@")[0])
        elif kind == "back":
            self.action_back()

    def _sort(self, col: int) -> None:
        table = self.query_one(EventTable)
        if col == table.sort_col:
            table.reverse = not table.reverse
        else:
            table.sort_col, table.reverse = col, KINDS[col] == "age"
        table.fill(self.rows(), self.at, table.current_key())
        label = COLUMNS[KINDS[col]][0] or "state"
        self.say(
            Text.assemble(
                ("› sorted by ", TEAL),
                (label, f"bold {TEAL}"),
                (" ▼ descending" if table.reverse else " ▲ ascending", "dim"),
            ),
            hold=True,
        )

    def action_next_sort(self) -> None:
        self._sort((self.query_one(EventTable).sort_col + 1) % len(KINDS))

    def action_reverse(self) -> None:
        self._sort(self.query_one(EventTable).sort_col)

    def action_to_table(self) -> None:
        if self._fill_timer is not None:
            self.refill()  # the table must show the scope it is entered from
        self.query_one(EventTable).focus()

    def action_to_scope(self) -> None:
        self.query_one(LogScopes).focus()

    def action_to_pane(self) -> None:
        if self.query_one(EventView).row and self.query_one(EventTable).row_count:
            self.query_one(EventView).focus()
            self.say(
                Text(
                    "› ↑↓ pick · ⏎ run · o portal · c copy · m only this model · "
                    "p only this person · esc back",
                    style="dim",
                )
            )
        elif self.query_one(EventTable).has_focus:
            # An empty scope: say so, so `→` is never a key that does nothing.
            self.say(Text("› nothing to open in this scope · ← back", style="dim"))

    def action_back(self) -> None:
        if self.query_one(EventView).has_focus:
            self.action_to_table()
        elif self.only:
            self.only = None
            self.refill()
            self.say(Text("› filter cleared", style="dim"), hold=True)
        elif self.query_one(EventTable).has_focus:
            self.action_to_scope()
        else:
            self.app.pop_screen()
