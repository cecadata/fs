"""The start screen — `fs` on a terminal (ADR 0003 §3).

One rounded frame holds the spaced title, the brush mark and the KPI row
`clients │ workspaces │ % healthy`. The frame's floor is the health meter, and
a light sweeps the title every few seconds. Under it: one centred menu, and
one command line that names the command and what it does. Settings opens its
submenu in place.

**The numbers are the newest snapshot, never a check** (ADR 0004 §6). They are
read from the snapshot cache on a worker thread: zero tenant calls, no keychain
value. They are read again each time the operator comes back to the menu, so a
check that Radar or Blip just made shows here. A config, a state file or a
snapshot that will not read draws a dash, never an error: the menu must open
on a broken machine too, because Selftest is on it.

**Each entry is the real thing.** Radar, Logs, Clients, Connect and Auth open
their screens on this app's own stack, so `esc` comes back to the menu. Blip,
Selftest and Help print: the screen steps aside, the command runs in the
shell, and `⏎` comes back.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import cache
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.screen import Screen
from textual.widgets import Static
from textual.worker import get_current_worker

from fabricsensei import __version__
from fabricsensei.cli.render import config_failure, no_color
from fabricsensei.cli.screens import host, layout
from fabricsensei.cli.screens.app import NativeApp
from fabricsensei.cli.screens.brand import (
    LOGO,
    TITLE,
    box,
    caps,
    paint_art,
    screen_mark,
)
from fabricsensei.cli.screens.clients import run_in_shell
from fabricsensei.cli.screens.radar import RadarScreen, load_space, skeleton
from fabricsensei.cli.tokens import (
    CSS_GROUND,
    EDGE,
    GLYPH_WARN,
    KPI_LABEL,
    MENU_FG,
    NONE_DASH,
    PILL_INK,
    TEAL,
    WARN_AMBER,
    command_tag,
)
from fabricsensei.core import demo, radar
from fabricsensei.core.profiles import ProfileStore

#: The frame's outer width.
FRAME_W = 58

#: The title sweep: one step per tick, then a pause before the next sweep.
TICK = 0.05
SWEEP_LEAD = 7
SWEEP_PAUSE = 60
SWEEP_PERIOD = SWEEP_LEAD + len(TITLE) + SWEEP_PAUSE + 1

KEYS = "↑↓ move · ⏎ pick · esc back · q quit"

#: The name `run_in_shell` gives this screen in the line that waits for `⏎`.
NAME = "the menu"

#: What the screen says while its numbers are the fictional fleet.
FICTIONAL = "fictional fleet · not your data"


# -- the numbers --------------------------------------------------------


@dataclass(frozen=True)
class Numbers:
    """The KPI row and the meter. A dash is a number nobody could read."""

    clients: str = NONE_DASH
    workspaces: str = NONE_DASH
    healthy: str = NONE_DASH
    #: The failed share of the models, 0–1, for the floor.
    bad_share: float = 0.0
    #: No model to measure: the floor is a plain edge.
    empty: bool = True
    #: Items with no known outcome: the KPI row adds `· M unknown`.
    unknown: int = 0


BLANK = Numbers()


def fleet_numbers() -> Numbers:
    """The fictional fleet's numbers (`core/demo.py`). No file is read."""
    items, failed, known = len(demo.items()), demo.failed(), demo.known()
    return Numbers(
        clients=str(len(demo.FLEET)),
        workspaces=str(demo.workspaces()),
        healthy=radar.healthy_percent(known, failed),
        bad_share=min(failed / known, 1.0) if known else 0.0,
        empty=False,
        unknown=items - known,
    )


def read_numbers() -> Numbers:
    """The numbers as this machine last saw them. Zero tenant calls.

    The clients and the watched workspaces come from `profiles.yml`. The
    healthy share comes from the snapshot cache, the same read Radar opens on,
    so the two screens agree: one number over models and run items. Each part
    that will not read stays a dash: a broken workspace snapshot counts no
    items, and a broken config counts nothing.
    """
    if demo.wanted():
        return fleet_numbers()
    try:
        store = ProfileStore.load()
        profiles = [store.profiles[name] for name in sorted(store.profiles)]
        estate = skeleton(profiles)
    except Exception:  # noqa: BLE001 - a corrupt file fails in many ways
        return BLANK
    counts = Numbers(
        clients=str(len(estate.clients)), workspaces=str(estate.workspaces)
    )
    for ci, profile in enumerate(profiles):
        for wi, space in enumerate(estate.clients[ci].spaces):
            try:
                loaded, _ = load_space(profile, space, cached_only=True)
            except Exception:  # noqa: BLE001 - a snapshot that will not read
                continue
            estate = estate.with_space(ci, wi, loaded)
    items = estate.items
    return replace(
        counts,
        healthy=radar.healthy(items),
        bad_share=radar.failed_share(items),
        empty=not items,
        unknown=radar.unknown(items),
    )


# -- menu entries -------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    word: str
    blurb: str
    cmd: str = ""  # default: fs <word>
    action: str = ""  # quit · settings · back

    @property
    def command(self) -> str:
        return self.cmd or f"fs {self.word.lower()}"


MAIN = [
    Entry("Radar", "live view of every client, workspace and item"),
    Entry("Blip", "one look at the fleet, then back to the shell"),
    Entry("Logs", "what changed, and who changed it"),
    Entry("Settings", "clients, sign-in, new client, self-test", action="settings"),
    # Until the docs are live, Help prints the command help (ADR 0004 §7).
    Entry("Help", "how fs works: commands, keys, setup", cmd="fs --help"),
    Entry("Quit", "", cmd="q", action="quit"),
]
SUB = [
    Entry("Clients", "profiles, sign-ins, which workspaces you follow"),
    Entry("Connect", "set up a new client"),
    Entry("Auth", "sign in to a tenant, or out"),
    Entry("Selftest", "check this machine: config, keychain, tooling"),
    Entry("Back", "", cmd="esc", action="back"),
]

#: The entries that print: the words after `fs` each one runs in the shell.
PRINTS: dict[str, tuple[str, ...]] = {
    "Blip": ("blip",),
    "Selftest": ("selftest",),
    "Help": ("--help",),
}


# -- drawing ------------------------------------------------------------


def pick(word: str, on: bool) -> Text:
    """One menu word. A terminal cannot set a font size per line, so the menu
    gets its size from weight and room: bold, bright, a wide pill."""
    if on:
        left, right = caps()
        return Text.assemble(
            (left, TEAL), (f"  {word}  ", f"bold {PILL_INK} on {TEAL}"), (right, TEAL)
        )
    return Text(f"   {word}   ", style=f"bold {MENU_FG}")


def hint(entry: Entry) -> Text:
    """The command line: the command, and what it does."""
    out = Text.assemble(("› ", TEAL), (entry.command, f"bold {TEAL}"))
    if entry.blurb:
        out.append("   ")
        out.append(entry.blurb, style="dim italic")
    return out


def sweep_at(tick: int) -> int | None:
    """The title column the light is on at `tick`, or `None` between sweeps."""
    column = tick % SWEEP_PERIOD - SWEEP_LEAD
    # The band is five cells wide, so it shows from two before the title to
    # two after it. Outside that, the title is at rest.
    return column if -2 <= column <= len(TITLE) + 1 else None


@cache
def _mark_rows() -> tuple[Text, ...]:
    """The brush mark, painted once: it never changes."""
    return tuple(screen_mark(LOGO).split("\n"))


def kpi_row(numbers: Numbers) -> Text:
    """`clients │ workspaces │ healthy`, and `· M unknown` when M > 0. The
    separators close up by two cells then, so the row fits inside the frame."""
    row = Text()
    gap = "  │  " if numbers.unknown > 0 else "   │   "
    for n, (value, label) in enumerate(
        (
            (numbers.clients, "clients"),
            (numbers.workspaces, "workspaces"),
            (numbers.healthy, "healthy"),
        )
    ):
        if n:
            row.append(gap, style=EDGE)
        row.append(value, style=f"bold {TEAL}")
        row.append(f" {label}", style=KPI_LABEL)
    if numbers.unknown > 0:
        row.append(" · ", style=KPI_LABEL)
        row.append(str(numbers.unknown), style=f"bold {TEAL}")
        row.append(" unknown", style=KPI_LABEL)
    return row


def frame(numbers: Numbers, shimmer: int | None = None) -> Text:
    """The frame: title, mark, KPI row, and the health meter as the floor."""
    title = paint_art(TITLE, [TEAL, TEAL], "h", shimmer=shimmer)
    rows = [
        Text(),
        title,
        Text(),
        *(row.copy() for row in _mark_rows()),
        Text(),
        kpi_row(numbers),
        Text(),
    ]
    return box(
        command_tag(f"v{__version__}"),
        rows,
        width=FRAME_W,
        bad_share=numbers.bad_share,
        empty=numbers.empty,
    )


def mini_head() -> Text:
    """The head of a start screen under `layout.TINY` columns."""
    return Text.assemble(("fs", f"bold {TEAL}"), (f"  v{__version__}", "dim"))


# -- widgets ------------------------------------------------------------


class Menu(Static, can_focus=True):
    """A vertical list. ↑↓ jk move, ⏎ picks."""

    class Moved(Message):
        def __init__(self, entry: Entry) -> None:
            super().__init__()
            self.entry = entry

    class Picked(Message):
        def __init__(self, entry: Entry) -> None:
            super().__init__()
            self.entry = entry

    BINDINGS = [
        Binding("up,k", "move(-1)", show=False),
        Binding("down,j", "move(1)", show=False),
        Binding("enter", "pick", show=False),
        # `→` goes in, as on every screen of the width rule (#303).
        Binding("right,l", "go_in", show=False),
    ]
    DEFAULT_CSS = "Menu { height: auto; width: 100%; text-align: center; }"

    def __init__(self) -> None:
        super().__init__("")
        self.items, self.i = MAIN, 0

    @property
    def entry(self) -> Entry:
        return self.items[self.i]

    @property
    def in_settings(self) -> bool:
        return self.items is SUB

    def show(self, items: list[Entry], i: int = 0) -> None:
        self.items, self.i = items, i
        self._changed()

    def on_mount(self) -> None:
        self._changed()

    def paint(self) -> Text:
        out = Text()
        if self.in_settings:
            out.append("Settings\n\n", style=f"bold {TEAL}")
        for n, entry in enumerate(self.items):
            if n:
                out.append("\n\n")  # a blank line between items: room reads as size
            out.append_text(pick(entry.word, n == self.i))
        return out

    def _changed(self) -> None:
        self.update(self.paint())
        self.post_message(self.Moved(self.entry))

    def action_move(self, step: int) -> None:
        self.i = (self.i + step) % len(self.items)
        self._changed()

    def action_pick(self) -> None:
        self.post_message(self.Picked(self.entry))

    def action_go_in(self) -> None:
        """`→`: the entry, as `⏎` picks it. `→` goes in, never out, so on
        `Quit` and `Back` it does nothing."""
        if self.entry.action not in ("quit", "back"):
            self.action_pick()

    def on_click(self, event: Any) -> None:
        """A click on an entry picks it, as `⏎` does (#303). Entries sit on
        every second row, under the `Settings` title when it is there."""
        row = int(event.y) - (2 if self.in_settings else 0)
        if row < 0 or row % 2:
            return
        n = row // 2
        if n >= len(self.items):
            return
        self.i = n
        self._changed()
        self.action_pick()


class StartScreen(Screen[None]):
    """The locked start screen: frame, menu, command line."""

    DEFAULT_CSS = f"""
    StartScreen {{ align: center middle; background: {CSS_GROUND}; }}
    StartScreen > .stack {{ width: 100%; height: auto; }}
    StartScreen .stack > Static {{
        width: 100%; text-align: center; margin: 0 0 1 0;
    }}
    StartScreen .stack > .hint {{ margin: 0; height: 1; }}
    StartScreen .stack > .note {{ margin: 0; height: 1; }}
    StartScreen .stack > .mini {{ display: none; }}
    StartScreen.-tiny .stack > .frame {{ display: none; }}
    StartScreen.-tiny .stack > .mini {{ display: block; }}
    StartScreen #s-foot {{
        dock: bottom; height: auto; background: {CSS_GROUND}; padding: 0 1;
    }}
    """
    BINDINGS = [Binding("escape", "back", show=False)]

    def __init__(
        self,
        numbers: Numbers | None = None,
        *,
        warning: str = "",
        sweep: bool = True,
    ) -> None:
        """`numbers` pins the KPI row, so nothing is read. `warning` is one
        line about the config, kept under the command line. `sweep` off stops
        the title's clock: a test moves it with `tick()`."""
        super().__init__()
        self.numbers = numbers or BLANK
        self._fixed = numbers is not None
        self._warning = warning
        #: Whether the numbers are the fictional fleet's. The screen says so.
        self._fictional = demo.wanted()
        #: The line under the command line, as it is drawn now.
        self.note = Text()
        self._sweep = sweep
        #: The timer of the title sweep, when one runs.
        self.sweep_timer: Any = None
        self._ticks = 0
        self._lit: int | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="stack"):
            yield Static(frame(self.numbers), classes="frame")
            # Under 60 columns the frame does not fit: one line instead.
            yield Static(mini_head(), classes="mini")
            yield Menu()
            yield Static("", classes="hint")
            yield Static("", classes="note")
        yield Static(Text(KEYS, style="dim"), id="s-foot")

    def on_mount(self) -> None:
        self.say(None)
        # No clock under `NO_COLOR`: the sweep is a colour, so a tick would
        # rebuild the frame twenty times a second to change nothing.
        if self._sweep and not no_color():
            self.sweep_timer = self.set_interval(TICK, self.tick)

    def on_resize(self, event: Any) -> None:
        self.set_class(event.size.width < layout.TINY, layout.TINY_CLASS)

    def on_screen_resume(self) -> None:
        # The first time the screen is shown, and each time a screen above it
        # closes: the keys go to the menu, and the numbers are read again.
        self.query_one(Menu).focus()
        self.read()

    # -- the frame ------------------------------------------------------

    def tick(self) -> None:
        """One step of the title sweep. The frame is drawn only on a change."""
        self._ticks += 1
        lit = sweep_at(self._ticks)
        if lit != self._lit and self.app.screen is self:
            self._lit = lit
            self._draw_frame()

    def _draw_frame(self) -> None:
        self.query_one(".frame", Static).update(frame(self.numbers, self._lit))

    def read(self) -> None:
        """Read the numbers again from the snapshot, off the screen's thread."""
        if not self._fixed:
            self.run_worker(
                self._read_numbers, thread=True, group="start-numbers", exclusive=True
            )

    def _read_numbers(self) -> None:
        worker = get_current_worker()
        numbers = read_numbers()
        # A newer read, or `q`, cancels this one: it has nothing to draw on.
        if not worker.is_cancelled:
            self.app.call_from_thread(self._numbers_done, numbers)

    def _numbers_done(self, numbers: Numbers) -> None:
        if numbers != self.numbers:
            self.numbers = numbers
            self._draw_frame()

    # -- the lines under the menu ---------------------------------------

    def say(self, line: Text | None) -> None:
        """The line under the command line. With nothing to say it holds the
        fictional-fleet notice and the config warning, when there is one."""
        if line is None:
            line = Text()
            if self._fictional:
                # Said in words, never by colour alone: these numbers belong
                # to nobody, and the screens of the menu show the real clients.
                line.append(f"› {FICTIONAL}", style=f"bold {MENU_FG}")
            if self._warning:
                line.append("   " if line else "")
                line.append(f"› {GLYPH_WARN} {self._warning}", style=WARN_AMBER)
        self.note = line
        self.query_one(".note", Static).update(self.note)

    def on_menu_moved(self, event: Menu.Moved) -> None:
        self.query_one(".hint", Static).update(hint(event.entry))
        self.say(None)

    # -- picking --------------------------------------------------------

    def on_menu_picked(self, event: Menu.Picked) -> None:
        entry = event.entry
        if entry.action == "quit":
            self.app.exit()
        elif entry.action == "settings":
            self.query_one(Menu).show(SUB)
        elif entry.action == "back":
            self.action_back()
        elif entry.word in PRINTS:
            # Printed once, in the shell, as a shell gets it. A fresh Blip
            # moves the snapshot, so the numbers are read again after it.
            # Exit 1 is an answer for these (a failed refresh, a thing to
            # fix), so the line says findings and keeps the warning for 2.
            line, _ = run_in_shell(
                self.app, PRINTS[entry.word], back=NAME, findings=True
            )
            self.say(line)
            self.read()
        else:
            self.open_entry(entry.word)

    def open_entry(self, word: str) -> None:
        """Push the real screen of one entry. A config that will not load
        leaves the menu up and says why, without the config's own words."""
        try:
            screen = _radar() if word == "Radar" else host.SCREENS[word.lower()]()
        except Exception as exc:  # noqa: BLE001 - a corrupt file fails in many ways
            self.say(Text(f"› {GLYPH_WARN} {config_failure(exc)}", style=WARN_AMBER))
            return
        self.app.push_screen(screen)

    def action_back(self) -> None:
        menu = self.query_one(Menu)
        if menu.in_settings:
            settings = next(n for n, e in enumerate(MAIN) if e.action == "settings")
            menu.show(MAIN, i=settings)


def _radar() -> Screen[None]:
    """Radar on every client, at the speed `profiles.yml` sets. With the
    fictional fleet on, Radar on that fleet: no config is read."""
    if demo.wanted():
        return RadarScreen([], fictional=True)
    store = ProfileStore.load()
    return RadarScreen(
        [store.profiles[name] for name in sorted(store.profiles)],
        interval=store.radar_interval,
        repos=store.repo_map,
    )


class StartApp(NativeApp):
    """`fs` on a terminal: the start screen, and the screens of its menu."""

    def __init__(self, screen: StartScreen | None = None, *, warning: str = "") -> None:
        super().__init__()
        self._first = screen or StartScreen(warning=warning)

    def on_mount(self) -> None:
        self.push_screen(self._first)


def run(warning: str = "") -> None:
    """Open the start screen until the operator leaves it."""
    StartApp(warning=warning).run()
