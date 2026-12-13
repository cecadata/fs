"""Design tokens — the whole visual vocabulary, in one module (ADR §5).

Every colour, glyph, sparkline character, table shape and column width `fs`
renders is defined here and nowhere else. `cli/render.py` is the *renderer*; this
module is the *palette* it and every command draw from, so a token can be
changed in one place and the change is visible in every table at once.

Three rules the tokens encode, rather than leave to each call site:

**Colour is style; glyphs are content.** `NO_COLOR` strips ANSI and nothing
else, so an unstyled row still carries `✓` `✗` `⚠` `○` and still says what it
means. Nothing here may express a status through colour alone.

**A column has a floor.** Rich shrinks columns to fit a terminal, and a tenant
id or an account UPN crushed to `WORKSPA…` identifies nothing. Identity columns
carry a `min_width` and truncate in the *middle*, keeping both ends — the halves
that actually distinguish two similar values.

**Nothing here performs I/O or imports a command.** Tokens are leaves in the
import graph: `render` imports `tokens`, never the other way round.
"""

from __future__ import annotations

from collections.abc import Sequence

from rich.box import SIMPLE_HEAD
from rich.cells import cell_len
from rich.table import Table

# -- palette ------------------------------------------------------------

#: The three state colours, as ANSI names: the user's own theme picks the
#: shade, on light and dark terminals (ADR 0003 §2). A pass, a success line and
#: a healthy row are `OK_GREEN`. Named so no call site invents a fourth colour,
#: and never a hex value: hex is for the brand, and brand never signals status.
OK_GREEN = "green"
WARN_AMBER = "yellow"
FAIL_RED = "red"
#: Secondary prose — footers, provenance, counts.
DIM = "dim"

# -- screens palette (#112, ADR 0003) -----------------------------------
# The locked `fs` screens (start, Radar, Blip, Logs, Settings) draw in the
# site's teal, taken from the brush "FS" logo. The print commands draw in the
# same `TEAL`: the banner tag, table headers, hints and sign-in lines. Teal
# never signals status: state stays with the glyphs and the ANSI names above.

#: Brand teal: frame tags, the mark, selection pills, the healthy meter share.
#: Also the one brand colour of a print command's text. `TEAL_LIGHT` is pale on
#: a light terminal, so printed output uses it in one place only: the gradient
#: of the brush mark on the Blip receipt.
TEAL = "#249D87"
#: Teal-light: the light end of the print mark's gradient. Pale on a light
#: terminal, so the screens draw titles, numbers and a lit header in `TEAL`
#: (#274).
TEAL_LIGHT = "#7FCFBF"
#: The dark end of the mark's gradient.
TEAL_DEEP = "#0B5D4E"
#: The pale end of the print mark's gradient (#112). Pale on a light terminal,
#: so no screen draws it (#274).
TEAL_PALE = "#A9E3D7"

# -- native screens (#274, ADR 0003 §9 amended 2026-11-28) ---------------
# The screens run with `ansi_color=True`: the ground, the text and the edges
# are the terminal's own, so a light theme and a dark theme each read. No
# screen paints a fixed background or a fixed light foreground. Teal is the one
# fixed colour left: the brand accent on the pill, the mark, titles and numbers.

#: Rich styles (the drawn text). `default` is the terminal's own text colour.
#: Frame edges and the unlit meter are `dim` text, not an ANSI grey: some
#: themes (Solarized Dark) paint bright black in the background colour itself.
EDGE = "dim"
MENU_FG = "default"
#: The text on the teal pill: ANSI black, dark in every common theme, on a
#: fixed teal ground, so the pair reads the same on a light and a dark terminal.
PILL_INK = "black"
#: The light band of the start screen's title sweep: the terminal's own text,
#: bold, so the band is the strongest ink the theme has, light or dark.
SWEEP = "bold default"

#: Textual CSS colours (the widgets). Textual names the ANSI colours `ansi_*`.
#: `ansi_default` is the terminal's own ground: every screen and table.
CSS_GROUND = "ansi_default"
#: The pane's left border, and nothing else: the ANSI grey. A border is one
#: thin line, so a theme whose bright black is the background (Solarized
#: Dark) loses no word with it. A table header is dim text in the
#: terminal's own colour instead (`layout.table_css`).
CSS_EDGE = "ansi_bright_black"
#: A table header's text: the terminal's own colour, dimmed.
CSS_HEADER = "ansi_default"
#: The text on the teal cursor of a focused table.
CSS_PILL_INK = "ansi_black"

#: The words of the start screen's KPI row (`clients`, `workspaces`,
#: `healthy`): dimmed, as locked. They sit back on purpose, so the numbers
#: beside them carry the row.
KPI_LABEL = "dim"
#: kpi-bad: the failed share of a meter, a failure line.
KPI_BAD = "#C0392B"
#: A failed row's dark red wash, dark enough to read text on.
FAIL_WASH = "#3A1616"

#: The print-command mark: the tag `fs · <command>` at the start of the banner,
#: the same tag a screen carries on the lid of its frame. Text only, no glyph.
TAG_PREFIX = "fs"
TAG_SEP = " · "


def command_tag(command: str | None = None) -> str:
    """The tag for a command: `fs · blip`. Bare `fs` has no command to name."""
    return f"{TAG_PREFIX}{TAG_SEP}{command}" if command else TAG_PREFIX


# The whole status vocabulary. Four glyphs, no fifth: `✓ ✗ ⚠ ○`
# (grill 2026-09-07, roadmap #2).
GLYPH_PASS = "✓"
GLYPH_FAIL = "✗"
GLYPH_WARN = "⚠"
#: Off, not scheduled. A deliberate setting, never a warning: `⚠` is reserved
#: for something an operator should look at, and a schedule somebody turned off
#: is not that. Nothing may render `○` for a degraded read.
GLYPH_OFF = "○"

#: Still going. **Not a status glyph** — the vocabulary above is four and stays
#: four (ADR §5). A refresh that is still running has no outcome to report yet,
#: and `⚠` would render the wait as a problem. It lives here so the two places
#: that draw a running refresh draw the same character.
GLYPH_RUNNING = "…"

#: The watch header's poll clock. **Not status glyphs** — they say what the
#: *screen* is doing, never what an item is, so they can never be misread as a
#: fifth and sixth member of the four-glyph status vocabulary above. They are
#: named here rather than shared with `GLYPH_OFF`, which happens to draw a
#: similar shape for an entirely different question, so that restyling the
#: header can never silently restyle a state.
HEADER_LIVE = "●"
HEADER_PAUSED = "⏸"

#: Trend column characters, lowest to highest. The Radar pane's `runs` row draws
#: the same series (ADR 0003 §4).
SPARK = "▁▂▅█"

#: The cells of the 24-hour slot strip of `fs schedule` (#78), one hour each.
#: **Not status glyphs**: they say who starts in an hour. One cell each, so
#: the columns of the strip line up under the hour ruler.
SLOT_FREE = "·"
SLOT_THIS = "■"
SLOT_OTHER = "□"
SLOT_CLASH = "×"

# -- item types ---------------------------------------------------------

#: What a row *is*, one cell each. A second alphabet on purpose: a type mark
#: never says whether something is healthy, so it can never be misread as a
#: fifth status glyph, and the two columns can sit side by side.
#:
#: One cell each is a hard requirement, not a preference. The tree draws these
#: in a fixed column before the name, and a two-cell glyph would shift every
#: name on the screen by one and un-align the whole list.
TYPE_GLYPH = {
    "SemanticModel": "◆",
    "Report": "▤",
    "PaginatedReport": "▥",
    "Dashboard": "▦",
    "Dataflow": "⇶",
}

#: Every other type a workspace holds. A lakehouse, a notebook, a pipeline: real
#: items with no mark of their own in this version. They are listed with a
#: neutral dot rather than hidden — a tree that silently drops what it has no
#: icon for teaches an operator that the workspace is smaller than it is.
TYPE_GLYPH_OTHER = "·"

#: What an absent value renders as. Never an empty cell, never a zero: a value
#: nobody could read is not a value of zero (ADR §6).
UNKNOWN = f"{GLYPH_WARN} unknown"

#: What an empty-but-known value renders as.
NONE_DASH = "—"

# -- health states ------------------------------------------------------

#: The four states any row of any table can be in. `unknown` is deliberately
#: distinct from `warn`: a degraded read is not a finding (ADR §6).
HEALTH_OK = "ok"
HEALTH_WARN = "warn"
HEALTH_FAIL = "fail"
HEALTH_UNKNOWN = "unknown"

HEALTH_GLYPH = {
    HEALTH_OK: GLYPH_PASS,
    HEALTH_WARN: GLYPH_WARN,
    HEALTH_FAIL: GLYPH_FAIL,
    HEALTH_UNKNOWN: GLYPH_WARN,
}

HEALTH_STYLE = {
    HEALTH_OK: OK_GREEN,
    HEALTH_WARN: WARN_AMBER,
    HEALTH_FAIL: FAIL_RED,
    HEALTH_UNKNOWN: DIM,
}


def health_glyph(health: str) -> str:
    """The glyph for a health state. Content — it survives `NO_COLOR`."""
    return HEALTH_GLYPH.get(health, GLYPH_WARN)


def health_style(health: str) -> str:
    """The style for a health state. Stripped by `NO_COLOR` and `--json`."""
    return HEALTH_STYLE.get(health, DIM)


# -- column widths ------------------------------------------------------

#: Floors for the columns whose value *is* an identity. Below these a cell stops
#: telling two rows apart, which is worse than a table that scrolls.
COLUMN_MIN_WIDTH: dict[str, int] = {
    "CLIENT": 6,
    "PROFILE": 8,
    "TENANT": 13,
    "ACCOUNT": 22,
    "WORKSPACE": 10,
    "MODEL": 10,
    "ITEM": 10,
    "OWNER": 12,
    "LAST ACTIVITY": 16,
    "LAST PUBLISH": 12,
    "LAST RUN": 12,
}

#: Where a value is truncated by this module's own helpers, before rich ever
#: sees it. Rich's ellipsis cuts the tail; these keep both ends.
ACCOUNT_MAX = 28
TENANT_MAX = 13
#: A tenant id is recognised by its first block, so the head keeps eight.
TENANT_HEAD = 8
#: Workspace and model names are long in real estates. They lose their middle
#: here, before rich sees them, so a squeeze cuts the least useful part first.
WORKSPACE_MAX = 22
MODEL_MAX = 28

#: The detail pane's label column, in cells (ADR 0002 §7). Fixed so the six
#: lines of a model read as one column of values rather than as six sentences
#: of different lengths, and so a line a later version appends below line 6
#: lines up with the ones already above it.
DETAIL_LABEL_WIDTH = 10


def _take(text: str, cells: int, *, from_end: bool = False) -> str:
    """As much of `text` as fits in `cells` terminal columns.

    Measured in **cells, not characters**. A CJK model name is two columns per
    character and an emoji in a workspace name can be more, so a slice by index
    overflows the column it was cut to fit — which is the bug that pushes a
    table wider than the terminal and makes rich re-wrap every row.
    """
    if cells <= 0:
        return ""
    taken: list[str] = []
    used = 0
    for char in reversed(text) if from_end else text:
        width = cell_len(char)
        if used + width > cells:
            break
        taken.append(char)
        used += width
    return "".join(reversed(taken)) if from_end else "".join(taken)


def truncate_middle(value: str, limit: int, *, head: int | None = None) -> str:
    """Shorten from the middle, keeping both ends.

    A tail-truncated identifier loses exactly the half that distinguishes it:
    two workspaces in one tenant commonly share a prefix, and two accounts in
    one estate commonly share a domain. The ellipsis goes in the middle so the
    ends survive.

    `head` biases the split when one end carries more identity than the other —
    a tenant id is recognised by its first block, an account by its domain.

    `limit` is a **cell** width, so the result never overflows the column it
    was sized for, whatever script the value is written in.
    """
    text = str(value)
    if limit <= 1 or cell_len(text) <= limit:
        return text
    keep = limit - 1  # one cell for the ellipsis
    front = (keep + 1) // 2 if head is None else min(head, keep)
    tail = keep - front
    return f"{_take(text, front)}…{_take(text, tail, from_end=True)}"


def short_account(upn: str | None) -> str:
    """An account UPN for a column, with the domain kept.

    The local part and the domain are both identity here — an operator signs
    into several tenants with several accounts — so a long UPN loses its middle,
    never its end.
    """
    if not upn:
        return UNKNOWN
    return truncate_middle(str(upn), ACCOUNT_MAX)


def duration(seconds: float | None) -> str:
    """A run length, at the precision a person compares two of them at.

    A palette function rather than a command's helper because two surfaces
    render it: the board's DURATION column (`cli/status.py`) and the first line
    of the watch pane (`core/board.py`). A second copy of this arithmetic is a
    second place for `3m48s` to drift into `3m 48s`, and the whole point of the
    fixed pane is that the eye stops reading and starts recognising.
    """
    if seconds is None:
        return UNKNOWN
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def sparkline(values: Sequence[float]) -> str:
    """A trend as `▁▂▅█`, oldest to newest.

    An empty series renders empty rather than as a flat line: no data and a
    steady line are different statements. A series with no spread renders at the
    lowest step, because "every value is the same" has no shape to show.
    """
    numbers = [float(value) for value in values if value is not None]
    if not numbers:
        return ""
    low, high = min(numbers), max(numbers)
    if high <= low:
        return SPARK[0] * len(numbers)
    span = high - low
    steps = len(SPARK) - 1
    return "".join(SPARK[int(round((value - low) / span * steps))] for value in numbers)


# -- table shape --------------------------------------------------------


def styled_table(
    *,
    title: str | None = None,
    accent: str | None = None,
    show_header: bool = True,
    box: object = SIMPLE_HEAD,
) -> Table:
    """The one table shape every command renders.

    `accent` is the per-profile colour (ADR §8 `accent_color`); the header stays
    teal so a fleet table with several accents still reads as one table.
    """
    return Table(
        title=title,
        title_style=f"bold {accent or TEAL}",
        header_style=f"bold {TEAL}",
        box=box,  # type: ignore[arg-type]
        show_header=show_header,
        pad_edge=False,
        expand=False,
    )


def add_column(table: Table, header: str, **kwargs: object) -> None:
    """Add a column, applying this module's width floor for that header.

    Callers name the column; the floor comes from the token table, so no command
    carries its own idea of how narrow an account may get.
    """
    minimum = COLUMN_MIN_WIDTH.get(header)
    if minimum is not None:
        kwargs.setdefault("min_width", minimum)
        # An identity column reads across, not down. Wrapping one splits a
        # single account or workspace over two lines and doubles the height of
        # every row on the board, so these columns truncate instead.
        kwargs.setdefault("overflow", "ellipsis")
        kwargs.setdefault("no_wrap", True)
    table.add_column(header, **kwargs)  # type: ignore[arg-type]
