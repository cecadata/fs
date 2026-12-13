"""One width rule for every screen with columns (#274, ADR 0003 §2).

Radar, Logs, Clients, Auth and Connect share one layout: a left column (the
mini frame over a pinned list), a middle (the table) and a pane. The terminal
width picks one of three shapes, and the shape follows a resize at once:

- **Wide**, `WIDE` columns or more: the three columns, as locked.
- **Medium**, from `MEDIUM`: the list and the table. The pane opens over the
  table when it takes the keys (`⏎`, `→`), and `esc` or `←` closes it.
- **Narrow**, under `MEDIUM`: one level at a time (#303). The level that
  holds the keys is the whole screen: the list, then the table under a
  one-line frame, then the pane. `⏎` or a click goes in, `esc` or `←`
  goes back. Under `TINY` the frame is two short lines: the tag, then
  `client › workspace`.

The arrow keys, in every shape (#303):

- `→` (and `⏎`) goes one level in: list, table, pane. `←` (and `esc`) goes
  one level out, to the level the keys came from: the pane of a workspace
  card goes back to the list, as `esc` does.
- `↑` and `↓` move the cursor. Wide and medium, the list and the pane wrap
  round at their ends, as locked.
- Narrow only, the levels are a stack read from the top: the frame over the
  level names the level above it. So nothing wraps there. `↓` stops on the
  last row, and `↑` on the first row goes up one level, as `←` does. The
  list is the top level: `↑` stops on its first row, and `←` there goes back
  to the screen under this one (the start menu), as `esc` does, but never
  closes `fs`. A held `↑` stops on the first row: it goes up only after the
  cursor rested there for `EDGE_REST` seconds, and the rest starts again on
  each level that takes the keys, so a key repeat never runs through two
  levels. Wide and medium, the list sits beside the table, so
  `↑` never leaves a level there.

Nothing is mounted, moved or removed for a shape. The screen carries one class
for the shape and one while its pane holds the keys, and CSS hides what that
shape does not show. Every widget, worker, form and confirm stays where it is,
so a resize in the middle of a typed confirm loses nothing.

The breakpoints live here and nowhere else. So do the two rules that keep a
narrow screen usable: which table column gives way first (`fit`), and how the
footer's keys wrap instead of clipping (`key_lines`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from time import monotonic
from typing import Any

from rich.cells import cell_len
from rich.text import Text
from textual.screen import Screen
from textual.widget import Widget

from fabricsensei.cli.screens.brand import cut
from fabricsensei.cli.tokens import (
    CSS_EDGE,
    CSS_GROUND,
    CSS_HEADER,
    CSS_PILL_INK,
    TEAL,
    truncate_middle,
)

#: The breakpoints, in terminal columns. At `WIDE` and up the three columns
#: fit as locked (ADR 0003 §12.3 named about 140). From `MEDIUM` the list and
#: the table still fit side by side.
WIDE = 140
MEDIUM = 100

#: The class a screen carries for each shape.
NARROW_CLASS, MEDIUM_CLASS, WIDE_CLASS = "-narrow", "-medium", "-wide"
#: The class a screen carries while its pane holds the keys.
OPEN_CLASS = "-open"
#: The class a screen carries while its list holds the keys (#303): under
#: `MEDIUM` the list is then the whole screen.
LIST_CLASS = "-at-list"
#: The class a screen carries while its middle (the table) holds the keys:
#: under `MEDIUM` the list then waits a level up. With neither class (a
#: screen that has not placed its keys yet) both are drawn: a widget that
#: holds the keys is never hidden.
MID_CLASS = "-at-mid"
#: Under `TINY` columns the frame is two short lines (#303): the tag, then
#: `client › workspace`. A phone keeps its rows for the list and the table.
TINY = 60
#: How long, in seconds, the cursor rests on a first row before a narrow `↑`
#: goes up a level: a held key stops on the row (#303).
EDGE_REST = 0.25
TINY_CLASS = "-tiny"

#: Textual sets the shape class on the screen at every resize.
BREAKPOINTS: list[tuple[int, str]] = [
    (0, NARROW_CLASS),
    (MEDIUM, MEDIUM_CLASS),
    (WIDE, WIDE_CLASS),
]

NARROW, MEDIUM_SHAPE, WIDE_SHAPE = "narrow", "medium", "wide"


def shape(width: int) -> str:
    """The shape of a screen `width` columns wide."""
    if width >= WIDE:
        return WIDE_SHAPE
    if width >= MEDIUM:
        return MEDIUM_SHAPE
    return NARROW


# -- css ----------------------------------------------------------------


def table_css(name: str) -> str:
    """The table of a screen, on the terminal's own colours.

    The focused cursor is the teal pill; the cursor of a table without the
    keys is underlined, not shaded, so no theme can paint it out.
    """
    return f"""
    {name} {{ background: {CSS_GROUND}; height: 1fr; scrollbar-size-vertical: 1; }}
    {name} > .datatable--header, {name}:ansi > .datatable--header {{
        background: {CSS_GROUND}; color: {CSS_HEADER}; text-style: dim;
    }}
    {name} > .datatable--header-hover {{
        background: {CSS_GROUND}; text-style: underline;
    }}
    {name} > .datatable--cursor {{
        background: {CSS_GROUND}; text-style: bold underline;
    }}
    {name}:focus > .datatable--cursor {{
        background: {TEAL}; color: {CSS_PILL_INK}; text-style: bold;
    }}
    {name} > .datatable--hover {{ background: {CSS_GROUND}; }}
    """


def screen_css(name: str, p: str, *, mid_pad: str = "0") -> str:
    """The body of a three-column screen whose ids start `p-`, and its three
    shapes. `mid_pad` is the middle's padding (Connect's middle is text)."""
    s = name
    return f"""
    {s} {{ background: {CSS_GROUND}; }}
    {s} #{p}-body {{ height: 1fr; padding: 1 2 0 2; }}
    {s} #{p}-left {{ width: 32; height: 1fr; padding: 0 2 0 0; }}
    {s} #{p}-headbox {{ height: auto; margin: 0 0 1 0; }}
    {s} #{p}-mid {{ width: 1fr; height: 1fr; padding: {mid_pad}; }}
    {s} #{p}-pane {{
        width: 44; height: 1fr; border-left: solid {CSS_EDGE}; padding: 0 1 0 2;
    }}
    {s} #{p}-hint {{ height: 1; width: 100%; padding: 0 2; margin: 1 0 0 0; }}
    {s} #{p}-foot {{
        dock: bottom; height: auto; background: {CSS_GROUND}; padding: 0 1;
    }}

    {s}.{MEDIUM_CLASS} #{p}-pane {{ display: none; }}
    {s}.{MEDIUM_CLASS}.{OPEN_CLASS} #{p}-mid {{ display: none; }}
    {s}.{MEDIUM_CLASS}.{OPEN_CLASS} #{p}-pane {{ display: block; width: 1fr; }}

    {s}.{NARROW_CLASS} #{p}-body {{ layout: vertical; padding: 0 1; }}
    {s}.{NARROW_CLASS} #{p}-left {{ width: 100%; height: auto; padding: 0; }}
    {s}.{NARROW_CLASS} #{p}-headbox {{ margin: 0; }}
    {s}.{NARROW_CLASS} #{p}-left > .-list {{ width: 100%; padding: 0; }}
    {s}.{NARROW_CLASS}.{MID_CLASS} #{p}-left > .-list {{ display: none; }}
    {s}.{NARROW_CLASS} #{p}-mid {{ width: 100%; padding: 0; }}
    {s}.{NARROW_CLASS} #{p}-pane {{ display: none; }}
    {s}.{NARROW_CLASS}.{LIST_CLASS} #{p}-left {{ height: 1fr; overflow-y: auto; }}
    {s}.{NARROW_CLASS}.{LIST_CLASS} #{p}-left > .-list {{ height: auto; }}
    {s}.{NARROW_CLASS}.{LIST_CLASS} #{p}-mid {{ display: none; }}
    {s}.{NARROW_CLASS}.{OPEN_CLASS} #{p}-left {{ display: none; }}
    {s}.{NARROW_CLASS}.{OPEN_CLASS} #{p}-mid {{ display: none; }}
    {s}.{NARROW_CLASS}.{OPEN_CLASS} #{p}-pane {{
        display: block; width: 100%; border-left: none; padding: 0 1;
    }}
    {s}.{NARROW_CLASS} #{p}-hint {{
        padding: 0 1; margin: 0; height: auto; max-height: 2;
    }}
    {s}.{TINY_CLASS} #{p}-body {{ padding: 0; }}
    {s}.{TINY_CLASS}.{OPEN_CLASS} #{p}-pane {{ padding: 0; }}
    {s}.{TINY_CLASS} #{p}-hint {{ padding: 0; }}
    """


# -- the screen ---------------------------------------------------------


class Reflow(Screen[None]):
    """A screen that follows the width rule. Set `PREFIX` (the id prefix of
    its body, list, table and pane) and `KEY_PARTS` (the footer's keys, in
    reading order). `reflowed` repaints what draws differently per shape."""

    HORIZONTAL_BREAKPOINTS = BREAKPOINTS
    PREFIX = ""
    KEY_PARTS: Sequence[str] = ()

    def on_mount(self) -> None:
        self.watch(self, "focused", self._focus_moved, init=False)
        # The level of the keys the screen placed while it mounted.
        self.call_after_refresh(lambda: self._focus_moved(self.focused))

    @property
    def shape(self) -> str:
        return shape(self.size.width or WIDE)

    @property
    def narrow(self) -> bool:
        return self.shape == NARROW

    @property
    def tiny(self) -> bool:
        return (self.size.width or WIDE) < TINY

    @property
    def line(self) -> int:
        """The width of the narrow frame: the row less the body's padding,
        which a tiny screen drops."""
        return self.size.width - (0 if self.tiny else 2)

    def action_leave_list(self) -> None:
        """`←` on the list (#303). Narrow, the list is the top level, so `←`
        goes back to the screen under this one, as `esc` does. It never
        closes `fs`: with no screen under this one it does nothing, and
        neither does it wider, where the list is the left column."""
        if self.narrow and len(self.app.screen_stack) > 2:
            self.app.pop_screen()

    def _pane(self) -> Widget | None:
        try:
            return self.query_one(f"#{self.PREFIX}-pane")
        except Exception:  # noqa: BLE001 - not composed yet, or gone
            return None

    def _focus_moved(self, focused: Widget | None) -> None:
        if focused is None:
            # Nothing holds the keys: the terminal lost focus (another tmux
            # pane, another window), and Textual gives the keys back to the
            # same widget when it returns. The shape stays as it was.
            return
        # A level that just took the keys starts its rest now: a held `↑`
        # that came up into it stops on its first row (#303).
        focused._edge_at = monotonic()  # type: ignore[attr-defined]
        pane = self._pane()
        inside = pane is not None and (focused is pane or pane in focused.ancestors)
        self.set_class(inside, OPEN_CLASS)
        self.set_class(self._holds("left", focused), LIST_CLASS)
        self.set_class(self._holds("mid", focused), MID_CLASS)

    def _holds(self, part: str, focused: Widget) -> bool:
        """Whether `focused` is in the screen's `part` (`left`, `mid`)."""
        try:
            box = self.query_one(f"#{self.PREFIX}-{part}")
        except Exception:  # noqa: BLE001 - not composed yet, or gone
            return False
        return focused is box or box in focused.ancestors

    def on_resize(self, event: Any) -> None:
        self.set_class(event.size.width < TINY, TINY_CLASS)
        self.call_after_refresh(self._reflow)

    def _reflow(self) -> None:
        if not self.is_attached:
            return
        self.paint_keys()
        self.reflowed()

    def reflowed(self) -> None:
        """Repaint what the shape changes: the frame and the list."""

    def keys_text(self) -> Text:
        return key_lines(self.KEY_PARTS, max(self.size.width - 2, 20))

    def paint_keys(self) -> None:
        if not self.KEY_PARTS:
            return
        try:
            foot = self.query_one(f"#{self.PREFIX}-foot")
        except Exception:  # noqa: BLE001 - not composed yet
            return
        foot.update(self.keys_text())  # type: ignore[attr-defined]


def stacked(widget: Any) -> bool:
    """Whether `widget`'s screen shows one level at a time: narrow."""
    return getattr(widget.screen, "shape", WIDE_SHAPE) == NARROW


def step(widget: Any, at: int, by: int, count: int) -> int:
    """The row a `↑` or `↓` moves to from row `at` of `count`. Wide and
    medium it wraps round, as locked; narrow it stops at the ends (#303)."""
    if count <= 0:
        return 0
    if stacked(widget):
        return max(0, min(count - 1, at + by))
    return (at + by) % count


def goes_up(widget: Any, by: int, first: bool) -> bool:
    """Whether this move is a narrow `↑` on the first row that goes up a
    level (#303). Only after the cursor rested on the row for `EDGE_REST`
    seconds: each `↑` that stops there starts the rest again, so a held key
    stops on the first row and never runs through the levels."""
    if by >= 0 or not first or not stacked(widget):
        return False
    now = monotonic()
    rested = now - getattr(widget, "_edge_at", 0.0) >= EDGE_REST
    widget._edge_at = now
    return rested


def arrived(widget: Any, first: bool) -> None:
    """The cursor moved: on the first row, its rest starts now."""
    widget._edge_at = monotonic() if first else 0.0


class ClickList:
    """A list whose rows a click picks (#303). Under `MEDIUM` a click goes in
    too, as `⏎` does: the list is a level of its own there. A list sets `s`
    and has `action_move`; it says how many rows it has (`rows`) and what
    going in is (`drill`). `next_row` is where a `↑` or `↓` goes; `room` is
    the width of a row's words."""

    s: int

    def next_row(self, by: int) -> int:
        return step(self, self.s, by, self.rows())

    def room(self, wide: int = 20) -> int:
        """The cells a label gets: `wide` beside the table, the screen's
        width less the marks when the list is the whole screen."""
        if not stacked(self):
            return wide
        width = self.screen.size.width  # type: ignore[attr-defined]
        return max(wide, width - 12)

    def fit_label(self, label: str, width: int) -> str:
        """A label in `width` cells. Narrow, a long name loses its middle,
        so the end that tells two names apart stays (#303); beside the
        table it is cut at its end, as locked."""
        if stacked(self):
            return truncate_middle(label, width)
        return cut(label, width)

    def rows(self) -> int:
        raise NotImplementedError

    def drill(self) -> None:
        raise NotImplementedError

    def on_click(self, event: Any) -> None:
        row = int(event.y)
        if not 0 <= row < self.rows():
            return
        if row != self.s:
            self.action_move(row - self.s)  # type: ignore[attr-defined]
        screen = self.screen  # type: ignore[attr-defined]
        if getattr(screen, "shape", WIDE_SHAPE) == NARROW:
            self.drill()


    def keep_in_view(self) -> None:
        """Scroll the list's column so the current row is on screen: a phone
        list can be longer than the screen is tall."""
        parent = self.parent  # type: ignore[attr-defined]
        if parent is None or not hasattr(parent, "scroll_to_region"):
            return
        from textual.geometry import Region

        top = self.virtual_region.y  # type: ignore[attr-defined]
        parent.scroll_to_region(Region(0, top + self.s, 1, 1), animate=False)


class ClickTable:
    """A table whose row a click opens under `MEDIUM` (#303), as `⏎` does: on
    a phone one click goes in. Wider, a click on another row moves the cursor
    and a click on the cursor row opens it, as Textual does.

    Narrow, `↑` on the first row goes up to the list (`goes_up`): the screen
    has `action_to_scope`."""

    def action_cursor_up(self) -> None:
        first = self.cursor_row <= 0  # type: ignore[attr-defined]
        if goes_up(self, -1, first):
            self.screen.action_to_scope()  # type: ignore[attr-defined]
            return
        super().action_cursor_up()  # type: ignore[misc]
        if not first:
            arrived(self, self.cursor_row <= 0)  # type: ignore[attr-defined]

    def _on_click(self, event: Any) -> None:
        # Textual runs this handler, then the table's own, for one click:
        # the cursor move is read after both ran.
        before = self.cursor_coordinate  # type: ignore[attr-defined]
        row = (event.style.meta or {}).get("row", -1)
        if row < 0 or getattr(self.screen, "shape", WIDE_SHAPE) != NARROW:  # type: ignore[attr-defined]
            return

        def go_in() -> None:
            if self.cursor_coordinate != before:  # type: ignore[attr-defined]
                self.action_select_cursor()  # type: ignore[attr-defined]

        self.call_after_refresh(go_in)  # type: ignore[attr-defined]


# -- the table ----------------------------------------------------------


def fit(
    widths: Mapping[str, int | None],
    available: int,
    *,
    drop: Sequence[str] = (),
    shrink: Mapping[str, int] | None = None,
    flex_min: int = 16,
    pad: int = 2,
) -> dict[str, int]:
    """The columns that fit `available` cells, and their widths, in order.

    `widths` is each column's width, `None` for the one flexible column: the
    name. When the name would get under `flex_min`, the columns in `shrink`
    go down to their floor first, in `drop` order; then the columns in `drop`
    go, first one first. The name column is never in `drop`, so it is always
    the last one standing. At a width where nothing gives way, the result is
    the widths as given and the name gets the rest, as before #274.
    """
    shown: dict[str, int | None] = dict(widths)
    floors = dict(shrink or {})

    def room() -> int:
        fixed = sum((w or 0) + pad for w in shown.values()) + pad
        return available - fixed - 2

    for kind in drop:
        if room() >= flex_min:
            break
        if kind in floors and kind in shown:
            width = shown[kind] or 0
            shown[kind] = max(floors[kind], width - (flex_min - room()))
    for kind in drop:
        if room() >= flex_min:
            break
        shown.pop(kind, None)
    flex = max(flex_min, room())
    return {kind: width if width is not None else flex for kind, width in shown.items()}


# -- the footer ---------------------------------------------------------

#: The joint between two keys of the footer.
JOINT = " · "


#: The long words of a footer key, and the short ones a narrow footer uses
#: when the long ones take more than two rows. The key itself never changes.
SHORTER = {
    "click a header or s/r to sort": "s/r sort",
    "←→ scopes/table/actions": "←→ panes",
    "←→ list/table/actions": "←→ panes",
}


def short(part: str) -> str:
    """The short words of a footer key, or the key as it is."""
    return SHORTER.get(part, part)


def key_lines(parts: Sequence[str], width: int) -> Text:
    """The footer's keys, wrapped between two keys, never inside one.

    A key line that does not fit one row takes a second one. When the long
    words take more than two rows, the keys of `SHORTER` use their short
    words, so a narrow screen keeps its rows for the pane. No key is ever
    clipped off its end; a key wider than the whole row is cut, as the one
    case no wrap can help.
    """
    rows = _wrap(parts, width)
    if len(rows) > 2:
        rows = _wrap([short(part) for part in parts], width)
    return Text("\n".join(rows), style="dim")


def _wrap(parts: Sequence[str], width: int) -> list[str]:
    rows: list[str] = []
    row = ""
    for part in parts:
        part = cut(part, width)
        joined = f"{row}{JOINT}{part}" if row else part
        if row and cell_len(joined) > width:
            rows.append(row)
            row = part
        else:
            row = joined
    if row:
        rows.append(row)
    return rows
