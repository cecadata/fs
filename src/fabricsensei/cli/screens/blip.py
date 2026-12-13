"""Blip — the one-glance check, printed once (ADR 0003 §5).

Variant A (Receipt), made smaller, as locked. Top to bottom: the mini frame
(`fs · blip`, clients · items, % healthy, meter floor) · **failed**: the 5
newest failures · **ok**: the 5 newest good runs · one summary line
· `more in radar › fs radar`. The locked reference is the Blip round on the
branch `spike/121-fs-screen-variants`; this module draws the same thing from
board rows.

**Models and run items are one list** (the lock of #140). A row is a model or
a run item (`core.runs`), and the `type` column says which, in one plain word.
The glyphs are the ones a model has. "Healthy" is one number over both. A run
item with no run is never `✓`: one line under the summary counts them as
`○ never run`, and no slot of the summary counts them a second time.

**Printed output is for light terminals too** (ADR 0003 §2). State is the
glyphs `✓ ✗ ⚠ ○` and the ANSI names, so the user's theme picks the shade.
Numbers are plain bold. Brand teal is on the mark, the tag and the meter only.

Rich only — no I/O, no tenant — so what Blip prints is provable without a
terminal. The command that reads the estate is `cli/status.py`.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from fabricsensei.cli.render import strip_control
from fabricsensei.cli.screens.brand import box, mark
from fabricsensei.cli.tokens import (
    DIM,
    FAIL_RED,
    GLYPH_FAIL,
    GLYPH_OFF,
    GLYPH_PASS,
    GLYPH_WARN,
    NONE_DASH,
    OK_GREEN,
    WARN_AMBER,
    duration,
    truncate_middle,
)
from fabricsensei.core import fleet
from fabricsensei.core.radar import healthy_percent
from fabricsensei.core.refresh import STATE_DISABLED, STATE_OK, describe_error
from fabricsensei.core.runs import TYPE_WORDS, describe_failure, type_word
from fabricsensei.fabric.client import short_failure

#: How many rows each table shows before `+ N more`.
TOP = 5
#: The frame's outer width, as locked.
FRAME_W = 30
#: The widest the receipt draws, however wide the terminal is.
MAX_W = 120
#: Column caps. Both tables share one width per column, so they read as one.
MODEL_MAX = 32
WHERE_MAX = 28
AGE_W = 4
#: The heading of the name column: a row is a model or a run item.
ITEM_HEAD = "item"
#: The `type` column: the widest type word. Fixed, so nothing moves.
TYPE_W = max(cell_len(word) for word in TYPE_WORDS.values())
#: The last column (reason, took) never shrinks below this.
LAST_MIN = 8
#: The narrowest a model or where column is cut to on a small terminal.
NAME_MIN = 6
#: The space between two columns.
GAP = 3

#: A model's bucket on the receipt, worst first. `unknown` is every way the
#: answer is missing, a refresh still going included: it has no outcome yet.
FAILED, UNKNOWN, OFF, OK = "failed", "unknown", "off", "ok"
#: A run item whose job history holds no run. It has no slot in the summary:
#: the line `○ never run` counts it, once.
NEVER = "never run"
GLYPH = {FAILED: GLYPH_FAIL, UNKNOWN: GLYPH_WARN, OFF: GLYPH_OFF, OK: GLYPH_PASS}
#: ANSI names, so the user's own theme picks the shade on light and dark.
STATE = {FAILED: FAIL_RED, UNKNOWN: WARN_AMBER, OFF: DIM, OK: OK_GREEN}


def bucket(row: fleet.BoardRow) -> str:
    """One row's bucket, from its latest run: the board, `--failed` and Radar
    judge a model the same way ("healthy" = the last run did not fail).

    An undated failed run in the history is not the latest run. It stays a
    finding (exit `1`) and the stderr note names it, as on the board.
    """
    if row.refresh_failed:
        return FAILED
    if row.never_ran:
        # Counted once, on its own line, and in no slot of the summary.
        return NEVER
    if row.refresh_known and row.refresh.state == STATE_OK:
        return OK
    if row.refresh_known and row.refresh.state == STATE_DISABLED:
        return OFF
    return UNKNOWN


def newest(rows: Sequence[fleet.BoardRow], state: str) -> list[fleet.BoardRow]:
    """The rows in one bucket, newest first. An undated row sorts last."""
    hits = [row for row in rows if bucket(row) == state]
    return sorted(
        hits,
        key=lambda row: (
            row.last_refresh_utc is not None,
            row.last_refresh_utc or datetime.min.replace(tzinfo=UTC),
        ),
        reverse=True,
    )


def age(moment: datetime | None, now: datetime) -> Text:
    """How long ago, in one short word. Today reads bold, older than 7d dim."""
    if moment is None:
        return Text(NONE_DASH, style=DIM)
    secs = max((now - moment.astimezone(UTC)).total_seconds(), 0)
    for limit, unit, size in (
        (3600, "m", 60),
        (86400, "h", 3600),
        (86400 * 30, "d", 86400),
        (86400 * 365, "mo", 86400 * 30),
    ):
        if secs < limit:
            label = f"{max(int(secs // size), 1)}{unit}"
            break
    else:
        label = f"{int(secs // (86400 * 365))}y"
    style = "bold" if secs < 86400 else ("" if secs < 86400 * 7 else DIM)
    return Text(label, style=style)


def where(row: fleet.BoardRow) -> str:
    return f"{strip_control(row.profile)} › {strip_control(row.workspace)}"


def reason(row: fleet.BoardRow) -> str:
    """Why it failed, in the tenant's own words, collapsed to one line.

    The failure of a run item can be an object: its message is the line. That
    message can name a call, so it goes through `short_failure`: no host, no
    URL path and no full id is printed. `--json` keeps the raw text.
    """
    error = row.refresh.latest.error
    if row.is_run_item:
        return strip_control(short_failure(describe_failure(error))) or NONE_DASH
    return strip_control(describe_error(error)) or NONE_DASH


def took(row: fleet.BoardRow) -> str:
    return duration(row.refresh.duration_seconds)


def failed_count(rows: Sequence[fleet.BoardRow]) -> int:
    return sum(1 for row in rows if bucket(row) == FAILED)


def healthy(rows: Sequence[fleet.BoardRow]) -> str:
    """The healthy share: every model and run item that did not fail (ADR
    0003 §12.2, the lock of #140). Never `100%` with a failure present.

    The share is over the rows with a known outcome: an unknown row, or one
    that never ran, is no evidence of health, so such a board reads `—`."""
    return healthy_percent(known_count(rows), failed_count(rows))


def known_count(rows: Sequence[fleet.BoardRow]) -> int:
    """The rows with a known outcome: not unknown and not never run."""
    return sum(1 for row in rows if bucket(row) not in (UNKNOWN, NEVER))


def never_ran(rows: Sequence[fleet.BoardRow]) -> int:
    """Run items whose job history was read and holds no run."""
    return sum(1 for row in rows if bucket(row) == NEVER)


def _plural(count: int, word: str) -> str:
    return word if count == 1 else f"{word}s"


# -- drawing ------------------------------------------------------------


def frame(rows: Sequence[fleet.BoardRow], clients: int) -> Text:
    """Radar's head, printed once, with the meter as its floor."""
    numbers = Text.assemble(
        (str(clients), "bold"),
        (f" {_plural(clients, 'client')}   ", DIM),
        (str(len(rows)), "bold"),
        (f" {_plural(len(rows), 'item')}", DIM),
    )
    unseen = len(rows) - known_count(rows)
    unknown_tail = [(" · ", DIM), (str(unseen), "bold"), (" unknown", DIM)]
    if not unseen:
        unknown_tail = []
    body = [
        Text(),
        *mark().split("\n"),
        Text(),
        Text("B L I P", style="bold"),
        Text(),
        numbers,
        Text.assemble((healthy(rows), "bold"), (" healthy", DIM), *unknown_tail),
        Text(),
    ]
    known = known_count(rows)
    share = min(failed_count(rows) / known, 1.0) if known else 0.0
    return box("fs · blip", body, width=FRAME_W, bad_share=share, empty=not rows)


def widths(rows: Sequence[fleet.BoardRow], width: int) -> tuple[int, int, int]:
    """The model, where and last column widths, shared by both tables.

    They come from every row either table shows, so the two read as one. The
    sum always fits `width`: a table wider than the terminal makes rich shrink
    columns on its own, and the one it shrinks first is the glyph.
    """
    shown = [row for s in (FAILED, OK) for row in newest(rows, s)[:TOP]]
    # In cells, as `truncate_middle` and the table measure: a CJK name is two
    # cells a character, and counted in characters it is cut with room spare.
    model_w = min(max(cell_len(strip_control(row.model)) for row in shown), MODEL_MAX)
    # Never narrower than its own heading, or a short name cuts the heading.
    model_w = max(model_w, cell_len(ITEM_HEAD))
    where_w = min(max(cell_len(where(row)) for row in shown), WHERE_MAX)
    fixed = 1 + TYPE_W + AGE_W + 5 * GAP
    room = max(width - fixed - LAST_MIN, 2 * NAME_MIN)
    over = model_w + where_w - room
    if over > 0:
        cut_model = over * model_w // (model_w + where_w)
        model_w = max(model_w - cut_model, NAME_MIN)
        where_w = max(room - model_w, NAME_MIN)
    return model_w, where_w, max(width - fixed - model_w - where_w, LAST_MIN)


def table(
    rows: Sequence[fleet.BoardRow], state: str, *, width: int, now: datetime
) -> RenderableType:
    """One small table: the 5 newest items in one bucket, newest first.

    The good table is `ok`, the word of the summary line: it is true for a
    model that refreshed and for a run item that ran.
    """
    title, last = ("failed", "reason") if state == FAILED else ("ok", "took")
    hits = newest(rows, state)
    glyph = GLYPH[state]
    head = Text.assemble(
        (f"{glyph} {title}", f"bold {STATE[state]}"), (f"   {len(hits)}", DIM)
    )
    if not hits:
        return Group(head, Text("  none", style=DIM))
    model_w, where_w, last_w = widths(rows, width)
    out = Table(
        box=None,
        padding=(0, GAP, 0, 0),
        show_edge=False,
        header_style=DIM,
        pad_edge=False,
    )
    out.add_column(" ", no_wrap=True, width=1)
    out.add_column(ITEM_HEAD, no_wrap=True, width=model_w)
    out.add_column("type", no_wrap=True, style=DIM, width=TYPE_W)
    out.add_column("where", no_wrap=True, style=DIM, width=where_w)
    out.add_column("age", no_wrap=True, justify="right", width=AGE_W)
    out.add_column(last, no_wrap=True, style=DIM, max_width=last_w)
    # Every cell is a `Text`: a plain string cell is parsed as markup, and a
    # model named `[red]x[/]` must print as its name.
    for row in hits[:TOP]:
        out.add_row(
            Text(glyph, style=STATE[state]),
            Text(truncate_middle(strip_control(row.model), model_w)),
            Text(type_word(row.item_type)),
            Text(truncate_middle(where(row), where_w)),
            age(row.last_refresh_utc, now),
            Text(reason(row) if state == FAILED else took(row)),
        )
    parts: list[RenderableType] = [head, out]
    more = len(hits) - TOP
    if more > 0:
        parts.append(Text(f"  + {more} more", style=DIM))
    return Group(*parts)


def summary(rows: Sequence[fleet.BoardRow]) -> Text:
    """`✗ failed · ⚠ unknown · ○ off · ✓ ok`, every slot always present."""
    out = Text()
    for n, state in enumerate((FAILED, UNKNOWN, OFF, OK)):
        if n:
            out.append(" · ", style=DIM)
        count = sum(1 for row in rows if bucket(row) == state)
        style = STATE[state] if count else DIM
        out.append(f"{GLYPH[state]} {count} {state}", style=style)
    return out


def never_run_line(rows: Sequence[fleet.BoardRow], *, scope: str = "") -> list[Text]:
    """`○ never run`: the run items with no run, counted on one line.

    They are in neither table and in no slot of the summary: this line is the
    one place that counts them. The line names the command whose rows hold
    them. No line when there is none.
    """
    count = never_ran(rows)
    if not count:
        return []
    where = f" {strip_control(scope)}" if scope else ""
    return [
        Text(
            f"{GLYPH_OFF} never run · {count} {_plural(count, 'item')}"
            f" › fs --json blip{where}",
            style=DIM,
        )
    ]


#: The filters the first hint line names. Its count is the rows they select.
HINT_FILTERS = fleet.Filters(drift=True, anomaly=True)


def hints(rows: Sequence[fleet.BoardRow], *, scope: str = "") -> list[Text]:
    """Where the findings are, when the failed table lists none of them.

    A row with a finding makes the command exit `1`, and the receipt has no
    column for drift, owner drift, an anomaly or an undated failed run. Each
    line counts rows, one per model, and names a command that shows the rows
    it counts: the filters for drift and anomaly, `--json` for the rows no
    filter selects. `scope` is this run's scope as one shell argument.

    No line when the failed table shows a failure or no row has a finding.
    """
    if failed_count(rows):
        return []
    found = [row for row in rows if row.findings]
    filtered = sum(1 for row in found if HINT_FILTERS.matches(row))
    where = f" {strip_control(scope)}" if scope else ""
    lines = (
        (filtered, f"fs blip{where} --drift --anomaly"),
        (len(found) - filtered, f"fs --json blip{where}"),
    )
    return [
        Text(
            f"{GLYPH_WARN} {count} {_plural(count, 'finding')} not on this receipt"
            f" › {command}",
            style=DIM,
        )
        for count, command in lines
        if count
    ]


def blip(
    rows: Sequence[fleet.BoardRow],
    *,
    clients: int,
    width: int,
    now: datetime | None = None,
    scope: str = "",
) -> Group:
    """The whole receipt, ready to print."""
    width = min(width, MAX_W)
    now = now or datetime.now(UTC)
    return Group(
        frame(rows, clients),
        Text(),
        table(rows, FAILED, width=width, now=now),
        Text(),
        table(rows, OK, width=width, now=now),
        Text(),
        summary(rows),
        *never_run_line(rows, scope=scope),
        *hints(rows, scope=scope),
        Text.assemble(("more in radar  › ", DIM), ("fs radar", "bold")),
    )
