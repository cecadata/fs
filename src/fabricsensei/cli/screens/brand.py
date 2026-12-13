"""The drawing every fs screen shares: the mark, the frame, the pill (ADR 0003).

Rich only — no widget, no I/O — so what a screen draws is provable without a
terminal. The colours are `cli/tokens.py`'s screens palette and nothing else
(ADR 0003 §9).

- **The braille mark is never bold.** Bold braille reads thick (ADR 0003 §2).
- **Selection is a rounded teal pill** with Powerline caps; it needs a Nerd
  Font (ADR 0003 §12.4). `pill: square` in `profiles.yml`, or `NO_COLOR`,
  draws square ends instead. Every screen takes its pill from `pill()` or
  `caps()` here, so one setting moves them all.
- **The mini frame** is the start screen's frame, small: a tag on the lid, the
  mark, the spaced title, one scope line, four fixed number slots, and a meter
  as the floor. Every row is pinned, so it is the same height for every scope.
"""

from __future__ import annotations

from collections.abc import Sequence

from rich.cells import cell_len, set_cell_size
from rich.text import Text

from fabricsensei.cli.render import no_color
from fabricsensei.cli.tokens import (
    EDGE,
    KPI_BAD,
    MENU_FG,
    PILL_INK,
    SWEEP,
    TEAL,
    TEAL_DEEP,
    TEAL_LIGHT,
    truncate_middle,
)
from fabricsensei.core.profiles import PILL_ROUNDED, PILL_SQUARE


def _square(art: str) -> str:
    """Pad every line to one width so centring keeps the strokes aligned."""
    lines = art.splitlines()
    width = max(len(line) for line in lines)
    return "\n".join(line.ljust(width) for line in lines)


#: The site mark (fabricsensei.com/brand/fs-logo-742.png) as braille art.
LOGO = _square("""\
                  ⢀⣤⣶⣶⣿⣿⣷⣄
              ⢀⣠⣶⡾⠿⠛⠋⢉⣩⣭⠾⠟
           ⢀⣠⣾⣿⠟⠋⣀⡤⠖⠚⠉⠁
          ⣰⣿⣿⠟⠁⡰⠊⠁          ⢀⣠⣴⠾⠿⠿⠿⢶⣦⡀
        ⢀⣴⣿⠟⠁             ⣠⣶⠟⠉      ⠙⢿⣦
       ⣰⣿⣿⠃             ⢀⡴⠋          ⢸⣿⣧
 ⣀⣠⡤⠶⠶⢾⣿⣿⡿⠿⠶⠶⠷⣶⣶⡶       ⠋            ⢸⣿⣿
⢾⣍⣀⣀⣀⡀⢘⣿⣿             ⡠              ⣼⣿⣿
       ⣿⣿          ⢀⣤⠞              ⣸⣿⡿⠃
       ⠘⢿⣧⡀     ⢀⣠⣶⠟⠁             ⢀⣴⣿⠟⠁
         ⠙⠻⠶⣶⣶⣶⠾⠟⠉           ⣀⡴⠃⣀⣴⣿⡿⠃
                        ⢀⣀⡤⠖⠋⢁⣠⣴⣿⠿⠋
                    ⢠⣴⣖⣛⣉⣀⣤⣤⣶⡿⠟⠉
                    ⠈⠻⣿⣿⡿⠿⠟⠋⠁""")

#: The same mark, shrunk from its own braille dots, for the mini frame.
MARK_S = _square("""\
       ⣀⣤⡶⢿⣿⣷
     ⣴⣾⢿⠵⠚⠉⠁  ⣀⣤⣤⣤⣄
   ⢠⣾⠟⠁     ⣠⠞⠋   ⢹⣧
⣴⣒⣛⣿⡟⠛⠛⠛⠃  ⡀⠁     ⢸⣿
   ⠸⣧⡀  ⣀⣴⠞      ⣠⣿⠏
    ⠈⠛⠛⠛⠋   ⣀⣠⢴⣫⣾⠟⠁
          ⢾⣿⣷⡶⠟⠋""")

TITLE = "F A B R I C   S E N S E I"

#: The mini frame's outer width, and the left column it sits in.
HEAD_W = 28

#: Powerline half-circles: the pill's rounded ends (Nerd Font).
CAPS = ("", "")
#: The square pill's ends: one plain cell each, so no label moves when the
#: shape changes. A font with no Powerline glyphs draws the caps above as boxes.
SQUARE_CAPS = (" ", " ")

#: The shape `profiles.yml` asks for (`pill:`). The root command sets it once,
#: before any screen opens, so every screen draws the same pill.
_shape = PILL_ROUNDED


def use_pill(shape: str) -> None:
    """Draw the pill as `shape` from now on: `rounded` or `square`."""
    global _shape
    _shape = shape


def caps() -> tuple[str, str]:
    """The ends of the selection pill. `NO_COLOR` forces square, over the
    setting: a rounded cap is a coloured glyph, and means nothing uncoloured."""
    return SQUARE_CAPS if no_color() or _shape == PILL_SQUARE else CAPS


def _rgb(hex_: str) -> tuple[int, int, int]:
    h = hex_.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def blend(stops: Sequence[str], t: float) -> str:
    """A colour `t` (0–1) of the way along a list of hex stops."""
    t = min(max(t, 0.0), 1.0) * (len(stops) - 1)
    i = min(int(t), len(stops) - 2)
    a, b = _rgb(stops[i]), _rgb(stops[i + 1])
    f = t - i
    return "#{:02X}{:02X}{:02X}".format(
        *(round(x + (y - x) * f) for x, y in zip(a, b, strict=True))
    )


def paint_art(
    art: str, stops: Sequence[str], axis: str = "v", shimmer: int | None = None
) -> Text:
    """Colour art by position (v = top→bottom, h = left→right).

    `shimmer` is a column that gets a bright band, for the title's sweep.
    """
    lines = art.splitlines()
    h, w = len(lines), max(len(line) for line in lines)
    out = Text()
    for y, line in enumerate(lines):
        if y:
            out.append("\n")
        for x, ch in enumerate(line):
            if ch == " ":
                out.append(" ")
                continue
            t = y / max(h - 1, 1) if axis == "v" else x / max(w - 1, 1)
            colour = blend(stops, t)
            if shimmer is not None and abs(x - shimmer) <= 2:
                # The terminal's own text, bold: the strongest ink of a light
                # and of a dark theme (#274). Only the title sweeps; the
                # braille mark never does, so the mark is never bold.
                colour = SWEEP
            out.append(ch, style=colour)  # never bold: bold braille reads thick
    return out


def mark(art: str = MARK_S) -> Text:
    """The mark in the teal gradient, light at the top. For the print
    commands (Blip, Selftest); a screen draws `screen_mark`."""
    return paint_art(art, [TEAL_LIGHT, TEAL, TEAL_DEEP], "v")


def screen_mark(art: str = MARK_S) -> Text:
    """The mark on a screen: one solid teal, never bold (#274). The
    gradient's light end is pale on a light terminal and its deep end is dark
    on a dark one; a screen runs on the terminal's own ground, so it draws
    the one teal that reads on both."""
    return Text(art, style=TEAL)


def cut(label: str, width: int) -> str:
    """A label cut to `width` cells, with an ellipsis when it was cut.

    The width is counted in terminal cells, so a wide character counts 2 and a
    cut label is never wider than the place it was cut for. No width, no text.
    """
    if width <= 0:
        return ""
    if cell_len(label) <= width:
        return label
    return set_cell_size(label, max(width - 1, 0)) + "…"


def pill(label: str, on: bool, width: int = 0) -> Text:
    """One selectable word: the teal pill when on, plain menu ink when off."""
    body = f" {cut(label, max(40, width)):<{width}} "
    if on:
        left, right = caps()
        return Text.assemble(
            (left, TEAL), (body, f"bold {PILL_INK} on {TEAL}"), (right, TEAL)
        )
    return Text.assemble(" ", (body, MENU_FG), " ")


def meter(width: int, bad_share: float, *, empty: bool = False) -> Text:
    """A fixed-width floor: teal for the good share, red for the bad one.

    Any bad share shows at least one red cell, so one failure in a fleet of a
    thousand still shows. `empty` draws a plain edge: nothing to measure.
    """
    if empty:
        return Text("━" * width, style=EDGE)
    red = max(1, round(width * bad_share)) if bad_share > 0 else 0
    return Text.assemble(("━" * (width - red), TEAL), ("━" * red, KPI_BAD))


def mini_frame(
    tag: str,
    title: Text,
    sub: Text,
    kpis: Sequence[tuple[str, str]],
    slots: Sequence[Sequence[str]],
    *,
    bad_share: float,
    empty: bool,
    width: int = HEAD_W,
    line: int | None = None,
    crumb: Sequence[tuple[str, str]] | None = None,
    note: Text | None = None,
    tiny: bool = False,
) -> Text:
    """The start screen's frame in miniature (ADR 0003 §2). `line`: the
    frame as one line, for a narrow screen; `crumb`, `note` and `tiny` are
    the words of that line (`box`).

    `slots` pins the number rows: each slot names the labels that may fill it,
    and a slot with none of them in `kpis` stays blank rather than letting the
    numbers below climb. The frame is therefore one height for every scope.
    """
    found = {label: value for value, label in kpis}
    numbers = []
    for names in slots:
        label = next((n for n in names if n in found), None)
        numbers.append(
            Text.assemble(
                (f"{found[label]:>5}", f"bold {TEAL}"), (f"  {label:<10}", "dim")
            )
            if label
            else Text(" " * 17)
        )
    rows = [
        Text(), *screen_mark().split("\n"), Text(), title, sub, Text(), *numbers, Text()
    ]
    return box(
        tag,
        rows,
        width=width,
        bad_share=bad_share,
        empty=empty,
        line=line,
        crumb=crumb,
        note=note,
        tiny=tiny,
    )


#: The joint of a crumb: `client › workspace`.
CRUMB_JOINT = " › "
#: A crumb part keeps this many cells, its two ends, before the part above
#: it is cut.
CRUMB_FLOOR = 8


def crumb_line(
    parts: Sequence[tuple[str, str]],
    width: int,
    note: Text | None = None,
    joint: str = CRUMB_JOINT,
) -> Text:
    """Where a screen is, in `width` cells: `client › workspace`, then `note`.

    The hierarchy reads left to right: the client in bold teal, then the
    workspace in bold ink, joined by a dim `›`. The note (the poll state) is
    never cut. Another `joint` joins parts that are not levels (Clients:
    the client, then its account). A part that does not fit loses its
    middle, not its end: two workspaces of one tenant often share a start
    (`Sales [DEV]`, `Sales [PROD]`), so both ends stay, the end with two
    thirds of the room. The last part gives way first, down to
    `CRUMB_FLOOR` cells, then the part above it, then both further.
    """
    words = [word for word, _ in parts]
    tail = note.cell_len if note is not None else 0
    used = sum(cell_len(w) for w in words) + cell_len(joint) * (len(words) - 1)
    over = used + tail - width
    # Down to the floor first, last part first; then, on a very narrow line,
    # down to two cells each, so the note still fits.
    for floor in (CRUMB_FLOOR, 2):
        for n in reversed(range(len(words))):
            if over <= 0:
                break
            size = cell_len(words[n])
            give = min(over, max(size - floor, 0))
            if give:
                keep = size - give
                words[n] = truncate_middle(words[n], keep, head=max(1, (keep - 1) // 3))
                over -= size - cell_len(words[n])
    out = Text()
    for n, (word, (_, style)) in enumerate(zip(words, parts, strict=True)):
        if n:
            out.append(joint, style="dim")
        out.append(word, style=style)
    if note is not None:
        out.append_text(note)
    out.truncate(max(width, 1), overflow="ellipsis")
    return out


def box(
    tag: str,
    rows: Sequence[Text],
    *,
    width: int = HEAD_W,
    bad_share: float,
    empty: bool,
    floor: Text | None = None,
    line: int | None = None,
    crumb: Sequence[tuple[str, str]] | None = None,
    note: Text | None = None,
    tiny: bool = False,
    joint: str = CRUMB_JOINT,
) -> Text:
    """A frame's box: the tag on the lid, each row centred, the meter as floor.

    `floor` replaces the meter for a frame whose floor is not a failed share.
    `line` draws the frame as a narrow screen shows it (#274): the tag and
    every row with words on one line, which wraps, then the floor, `line`
    cells wide. The mark and the blank rows are left out; no word is.

    `crumb` (#303) puts where the screen is on that line in place of the
    spaced title and the scope line: `client › workspace` in plain letters,
    then `note` (`crumb_line`). `tiny`, under 60 columns: two lines only,
    the tag and the note, then the crumb; no slots and no floor.
    """
    if line is not None:
        return _box_line(
            tag,
            rows,
            line,
            bad_share=bad_share,
            empty=empty,
            floor=floor,
            crumb=crumb,
            note=note,
            tiny=tiny,
            joint=joint,
        )
    inner = width - 2
    lid = f" {tag} "
    out = Text.assemble(
        ("╭─", EDGE), (lid, f"bold {TEAL}"), ("─" * (inner - len(lid) - 1) + "╮", EDGE)
    )
    for row in rows:
        row.truncate(inner, overflow="ellipsis")
        pad = inner - row.cell_len
        out.append("\n│", style=EDGE)
        out.append(" " * (pad // 2))
        out.append_text(row)
        out.append(" " * (pad - pad // 2))
        out.append("│", style=EDGE)
    out.append("\n╰", style=EDGE)
    out.append_text(floor or meter(inner, bad_share, empty=empty))
    out.append("╯", style=EDGE)
    return out


def _braille(row: Text) -> bool:
    """Whether a row is a line of the mark: braille dots and spaces only."""
    plain = row.plain.strip()
    return bool(plain) and all(ch == " " or "⠀" <= ch <= "⣿" for ch in plain)


def _box_line(
    tag: str,
    rows: Sequence[Text],
    width: int,
    *,
    bad_share: float,
    empty: bool,
    floor: Text | None,
    crumb: Sequence[tuple[str, str]] | None = None,
    note: Text | None = None,
    tiny: bool = False,
    joint: str = CRUMB_JOINT,
) -> Text:
    """The frame of a narrow screen: `tag  title  sub` on one row, the number
    slots under it, then the floor. With a `crumb`: `tag  client › workspace`
    on that row, and under 60 columns (`tiny`) the tag on a row of its own
    over the crumb, and nothing more.

    Its height depends on the width alone, never on the words, so the strip
    and the table under it stay on their rows for every scope and every read
    (ADR 0003 §2): the first row is cut to the width, and the slots keep
    their fixed width, blank ones too. A blank slot goes after the ones with
    numbers, so no row starts with a gap. Each row keeps its own styles.
    """
    width = max(width, 1)
    tag_text = Text(tag, style=f"bold {TEAL}")
    if crumb is not None and tiny:
        top = tag_text.copy()
        if note is not None:
            top.append_text(note)
        top.truncate(width, overflow="ellipsis")
        return Text("\n").join([top, crumb_line(crumb, width, joint=joint)])
    # The rows by their place: the mark, a spacer, the title, the scope
    # line, then the slots. The title and the scope line are picked by place,
    # not by having words: an empty scope line (a client never signed in)
    # must not pull a slot up into the head row. A spacer is empty; a blank
    # slot is spaces, and holds its place.
    marks = [n for n, row in enumerate(rows) if _braille(row)]
    at = marks[-1] + 1 if marks else 0
    while at < len(rows) and not rows[at].plain:
        at += 1
    named = list(rows[at : at + 2])
    words = [*named, *(row for row in rows[at + 2 :] if row.plain)]
    head = tag_text
    if crumb is not None:
        room = width - head.cell_len - 2
        if room > 0:
            head.append("  ")
            head.append_text(crumb_line(crumb, room, note, joint))
    else:
        for row in words[:2]:
            lead = len(row.plain) - len(row.plain.lstrip())
            part = row[lead:]
            part.rstrip()
            if part.plain:
                head.append("  ")
                head.append_text(part)
    head.truncate(width, overflow="ellipsis")
    out = head
    used = width  # the slots start on a row of their own
    # The slots with numbers first: a blank slot holds its place at the end.
    slots = sorted(words[2:], key=lambda row: not row.plain.strip())
    for slot in slots:
        slot = slot.copy()
        slot.truncate(width)
        if used + 1 + slot.cell_len > width:
            out.append("\n")
            used = 0
        else:
            out.append(" ")
            used += 1
        out.append_text(slot)
        used += slot.cell_len
    out.append("\n")
    if floor is not None:
        out.append_text(floor)
    else:
        out.append_text(meter(max(width, 1), bad_share, empty=empty))
    return out
