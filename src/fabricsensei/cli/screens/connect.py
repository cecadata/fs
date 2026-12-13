"""Connect — the add-a-client wizard, explained and run (ADR 0003 §7.3).

Left: the mini frame over the steps of ADR 0004 §8: Name · Email · Sign in ·
Workspaces, then Done. Middle: the step in five pinned rows (asks · default ·
flags · writes · note), then the lines the wizard prints for it. Right: the
whole command in flag form with the current step's flags lit, then the
actions: Copy command `c` · Run `⏎` · Back.

**The screen explains, the wizard asks.** Run leaves the screen and starts
`fs connect --no-screen` in the shell, because the sign-in prompt belongs
there. It goes through `clients.run_in_shell`, the one way a screen hands the
terminal to a command.

**The lines cannot drift.** `STEPS` holds what the wizard prints as templates.
`tests/test_connect_screen.py` runs the real wizard of `cli/init.py` and holds
every line it prints to these templates, and every flag here to the options of
the command.

**No secret appears on this screen, ever.** It reads nothing: no profile, no
keychain entry, no token, no line a command printed. Every word on it is in
this file.

**Nothing moves** (ADR 0003 §2). Every step has five fact rows and
`LINE_ROWS` lines, blank when empty.
"""

from __future__ import annotations

from dataclasses import dataclass

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from fabricsensei.cli import init as wizard
from fabricsensei.cli.screens import clients, clipboard, layout
from fabricsensei.cli.screens.brand import HEAD_W, box, pill, screen_mark
from fabricsensei.cli.tokens import (
    EDGE,
    GLYPH_PASS,
    MENU_FG,
    NONE_DASH,
    TEAL,
    WARN_AMBER,
)

NAME = "Connect"

# -- the steps ----------------------------------------------------------

#: What a template field shows on the screen. The wizard fills each one with
#: the answer it got.
SHOWN = {
    "name": "<name>",
    "domain": "<client.example>",
    "tenant": "<tenant id>",
    "account": "<account>",
    "workspace": "<workspace>",
    "id": "<id>",
    "linked": "<n>",
    "watched": "<n>",
}


@dataclass(frozen=True)
class Line:
    """One line of "what you see".

    `wizard` lines are the wizard's own, word for word, with `{fields}` where
    it prints an answer. The others describe output that is not one fixed
    line: the sign-in prompt of the flow, and Blip.
    """

    text: str
    wizard: bool = True

    def shown(self) -> str:
        return self.text.format(**SHOWN) if self.wizard else self.text


@dataclass(frozen=True)
class Step:
    word: str
    title: str
    asks: str
    default: str
    flags: tuple[str, ...]
    writes: str
    note: str
    lines: tuple[Line, ...]
    #: The step that stores the credential: its `writes` row is yellow.
    keychain: bool = False

    @property
    def facts(self) -> tuple[tuple[str, str], ...]:
        """The five pinned rows."""
        return (
            ("asks", self.asks),
            ("default", self.default),
            ("flags", "  ".join(self.flags)),
            ("writes", self.writes),
            ("note", self.note),
        )


def _head(index: int, title: str) -> Line:
    """A step's header line, as the wizard counts its steps."""
    return Line(f"[{index}/{wizard.STEPS}] {title}")


STEPS: tuple[Step, ...] = (
    Step(
        "Name",
        "Name this client",
        asks="a short name for the client",
        default="",
        flags=("--name",),
        writes="profiles.yml",
        note="the name is how every fs command finds this client",
        lines=(_head(1, "Name this client"), Line("  client name: ")),
    ),
    Step(
        "Email",
        "Work email",
        asks="your work email, then the client's domain",
        default="the domain of the email",
        flags=("--email", "--domain", "--tenant-id"),
        writes="profiles.yml · tenant_id",
        note="the tenant id is looked up from the domain, with no sign-in",
        lines=(
            _head(2, "Work email"),
            Line("  work email: "),
            Line("  a guest account answers the client's domain. ⏎ accepts."),
            Line("  client domain [{domain}]: "),
            Line(f"  {GLYPH_PASS} tenant {{tenant}} for {{domain}}"),
        ),
    ),
    Step(
        "Sign in",
        "Sign in",
        asks="nothing · follow the sign-in line",
        default=wizard.DEFAULT_AUTH_FLOW,
        flags=("--auth-flow",),
        writes="the token → OS keychain, never shown",
        note="every new client starts read-only",
        lines=(
            _head(3, "Sign in"),
            Line("  <the sign-in line of the flow>", wizard=False),
            Line(f"  {GLYPH_PASS} signed in as {{account}}"),
            Line("  credential stored in the OS keychain, not in this config."),
        ),
        keychain=True,
    ),
    Step(
        "Workspaces",
        "Workspaces",
        asks="which workspaces this client links",
        default="all of them, all watched",
        flags=("--watch-all", "--workspace"),
        writes="profiles.yml · workspace_map · watch",
        note="the list comes live from the tenant, just signed in",
        lines=(
            _head(4, "Workspaces"),
            Line("   1. {workspace}  ({id})"),
            Line("  workspaces (numbers, comma-separated; ⏎ for all): "),
            Line(f"  {GLYPH_PASS} {{linked}} linked · {{watched}} watched"),
        ),
    ),
    Step(
        "Done",
        "Blip",
        asks="nothing",
        default="",
        flags=(),
        writes="makes it the active client",
        note="prints blip for the new client, then exit 0",
        lines=(
            Line(f"{GLYPH_PASS} client {{name}} saved"),
            Line("{name} is now the active client"),
            Line("<blip for the new client>", wizard=False),
        ),
    ),
)

#: The steps that ask or sign in. The last entry of `STEPS` is Done.
ASKING = len(STEPS) - 1
#: The pinned height of "what you see": the longest step.
LINE_ROWS = max(len(step.lines) for step in STEPS)

#: The wizard in flag form: flag, then the placeholder of its value.
COMMAND: tuple[tuple[str, str], ...] = (
    ("--name", "<name>"),
    ("--email", "<you@client.example>"),
    ("--domain", "<client.example>"),
    ("--tenant-id", "<tenant id>"),
    ("--watch-all", ""),
)

#: The style of a lit flag, and of every other one.
LIT, UNLIT = f"bold {TEAL}", "dim"

#: The footer's keys. A narrow footer wraps between two of them (#274).
KEY_PARTS = ("↑↓ steps", "→ the command", "c copy", "esc back", "q quit")
KEYS = layout.JOINT.join(KEY_PARTS)
#: The footer's last part: what `⏎ run` does.
RUN_NOTE = "⏎ run starts the wizard in the shell"


# -- drawing ------------------------------------------------------------


def command_text(step: int) -> Text:
    """The wizard in flag form. The current step's flags are lit."""
    lit = set(STEPS[step].flags)
    out = Text("fs connect \\", style="bold")
    for n, (flag, value) in enumerate(COMMAND):
        on = flag in lit
        out.append("\n  ")
        out.append(flag, style=LIT if on else UNLIT)
        if value:
            out.append(f" {value}", style="" if on else UNLIT)
        if n < len(COMMAND) - 1:
            out.append(" \\", style=UNLIT)
    return out


def head(step: int, *, line: int | None = None, tiny: bool = False) -> Text:
    """The mini frame. Its floor is how far down the steps the cursor is.
    `line`: the same frame as one line, for a narrow screen (#274), which
    names the step as `new client › step` (#303); `tiny`: two lines."""
    inner = HEAD_W - 2 if line is None else max(line, 1)
    done = round(inner * (step + 1) / len(STEPS))
    rows = [
        Text(),
        *screen_mark().split("\n"),
        Text(),
        Text("C O N N E C T", style=f"bold {TEAL}"),
        Text("a new client", style="dim"),
        Text(),
        clients.slot(ASKING, "steps"),
        clients.slot(step + 1 if step < ASKING else GLYPH_PASS, "current"),
        clients.slot(1, "sign-in"),
        Text(clients.BLANK_SLOT),
        Text(),
    ]
    floor = Text.assemble(("━" * done, TEAL), ("━" * (inner - done), EDGE))
    return box(
        "fs · connect",
        rows,
        bad_share=0.0,
        empty=False,
        floor=floor,
        line=line,
        crumb=[("new client", f"bold {TEAL}"), (STEPS[step].word, "bold")],
        tiny=tiny,
    )


def sheet(step: int) -> list[tuple[str, Text]]:
    """The five fact rows of one step: label, styled value."""
    current = STEPS[step]
    rows = []
    for label, value in current.facts:
        if not value:
            rows.append((label, Text(NONE_DASH, style="dim")))
        elif label == "writes" and current.keychain:
            rows.append((label, Text(value, style=WARN_AMBER)))
        else:
            rows.append((label, Text(value, style="bold" if label == "asks" else "")))
    return rows


def seen(step: int) -> Text:
    """"what you see": the step's lines, on `LINE_ROWS` pinned rows."""
    lines = STEPS[step].lines
    out = Text()
    for n in range(LINE_ROWS):
        if n:
            out.append("\n")
        if n < len(lines):
            out.append(f"  {lines[n].shown()}", style=MENU_FG if n == 0 else "dim")
    return out


def step_view(step: int) -> Group:
    """The middle: the title, the five rows, then what the wizard prints."""
    current = STEPS[step]
    where = f"step {step + 1} of {ASKING}" if step < ASKING else f"after step {ASKING}"
    facts = Table.grid(padding=(0, 2))
    facts.add_column(style="dim", width=8, no_wrap=True)
    facts.add_column()
    for label, value in sheet(step):
        facts.add_row(Text(label), value)
    return Group(
        Text.assemble((current.title, f"bold {TEAL}"), (f"   {where}", "dim")),
        Text(),
        facts,
        Text(),
        Text("what you see", style="dim"),
        seen(step),
    )


def step_hint(step: int) -> Text:
    current = STEPS[step]
    return Text.assemble(
        ("› ", TEAL), (current.word, LIT), (f"   {current.asks}", "dim")
    )


# -- the widgets --------------------------------------------------------


class StepList(layout.ClickList, Static, can_focus=True):
    """The pinned list on the left: the steps, then Done."""

    BINDINGS = [
        Binding("up,k", "move(-1)", show=False),
        Binding("down,j", "move(1)", show=False),
        Binding("right,l,enter", "screen.to_pane", show=False),
        Binding("left,h", "screen.leave_list", show=False),
    ]
    DEFAULT_CSS = "StepList { width: 30; height: auto; padding: 0 1 0 0; }"

    def __init__(self) -> None:
        super().__init__("", classes="-list")
        self.s = 0

    def on_mount(self) -> None:
        self.paint()

    def on_focus(self) -> None:
        self.call_after_refresh(self.paint)  # has_focus settles after the event

    def on_blur(self) -> None:
        self.call_after_refresh(self.paint)

    def rows(self) -> int:
        return len(STEPS)

    def drill(self) -> None:
        self.screen.action_to_pane()  # type: ignore[attr-defined]

    def action_move(self, step: int) -> None:
        at = self.next_row(step)
        if at == self.s:
            return  # narrow: the first or the last row, nothing changes
        self.s = at
        self.paint()
        self.call_after_refresh(self.keep_in_view)
        screen = self.screen
        if isinstance(screen, ConnectScreen):
            screen.step_changed()

    def paint(self) -> None:
        if not self.is_attached:
            return  # a paint queued by the blur that closed the screen
        out = Text()
        width = 20
        for n, step in enumerate(STEPS):
            if n:
                out.append("\n")
            label = f"{n + 1}  {step.word}" if n < ASKING else f"   {step.word}"
            on = n == self.s
            if on and self.has_focus:
                out.append_text(pill(label, True, width))
            else:
                out.append(" ")
                out.append(f" {label:<{width}} ", style=LIT if on else MENU_FG)
                out.append(" ")
        self.update(out)


#: The pane's actions: label, key, kind.
ACTIONS = (
    ("Copy command", "c", "copy"),
    ("Run", "⏎", "run"),
    ("Back", "esc", "back"),
)


class StepPane(Static, can_focus=True):
    """The right pane: the command, then its actions. ↑↓ pick, ⏎ run."""

    BINDINGS = [
        Binding("up,k", "move(-1)", show=False),
        Binding("down,j", "move(1)", show=False),
        Binding("enter", "run", show=False),
        Binding("left,h", "screen.to_steps", show=False),
    ]
    DEFAULT_CSS = "StepPane { height: auto; padding: 0 1; }"

    def __init__(self) -> None:
        super().__init__("")
        self.step, self.k = 0, 0

    def on_focus(self) -> None:
        self.call_after_refresh(self.paint)

    def on_blur(self) -> None:
        self.call_after_refresh(self.paint)

    def action_move(self, step: int) -> None:
        if layout.goes_up(self, step, self.k == 0):
            self.screen.action_to_steps()  # type: ignore[attr-defined]
            return
        self.k = layout.step(self, self.k, step, len(ACTIONS))
        layout.arrived(self, self.k == 0)
        self.paint()

    def action_run(self) -> None:
        screen = self.screen
        if isinstance(screen, ConnectScreen):
            screen.act(ACTIONS[self.k][2])

    def paint(self) -> None:
        if not self.is_attached:
            return
        acts = Table.grid(padding=(0, 2))
        acts.add_column(no_wrap=True, min_width=19)
        acts.add_column(no_wrap=True)
        for n, (label, key, _) in enumerate(ACTIONS):
            on = n == self.k and self.has_focus
            acts.add_row(
                pill(label, on, 15), Text(key, style=TEAL if on else "dim")
            )
        self.update(
            Group(
                Text("the command", style=f"bold {TEAL}"),
                # Two lines: one line of both is wider than the pane.
                Text("every step as a flag", style="dim"),
                Text("no flags = it asks", style="dim"),
                Text(),
                command_text(self.step),
                Text(),
                Text("actions", style="dim"),
                acts,
            )
        )


# -- the screen ---------------------------------------------------------


class ConnectScreen(layout.Reflow):
    """Left: frame + the steps. Middle: the step. Right: the command. A
    narrower terminal folds them by the width rule (`layout`)."""

    DEFAULT_CSS = layout.screen_css("ConnectScreen", "c", mid_pad="0 2 0 0")
    PREFIX = "c"
    KEY_PARTS = (*KEY_PARTS, RUN_NOTE)
    BINDINGS = [
        Binding("escape", "back", show=False),
        Binding("c", "copy", show=False),
    ]

    def compose(self) -> ComposeResult:
        with Horizontal(id="c-body"):
            with Vertical(id="c-left"):
                yield Static("", id="c-headbox")
                yield StepList()
            yield Static("", id="c-mid")
            with Vertical(id="c-pane"):
                yield StepPane()
        yield Static("", id="c-hint")
        yield Static(self.keys_text(), id="c-foot")

    def keys_text(self) -> Text:
        """The keys, then what `⏎ run` does, on one row while they fit."""
        one = Text.assemble((KEYS, "dim"), ("   │   ", "dim"), (RUN_NOTE, "dim"))
        if one.cell_len <= (self.size.width or layout.WIDE) - 2:
            return one
        return super().keys_text()

    def reflowed(self) -> None:
        self._paint_head()
        self.query_one(StepList).paint()

    def _paint_head(self) -> None:
        line = self.line if self.narrow else None
        self.query_one("#c-headbox", Static).update(
            head(self.step, line=line, tiny=self.tiny)
        )

    def on_mount(self) -> None:
        self.query_one(StepList).focus()
        self.step_changed()

    @property
    def step(self) -> int:
        return self.query_one(StepList).s

    def step_changed(self) -> None:
        step = self.step
        self._paint_head()
        self.query_one("#c-mid", Static).update(step_view(step))
        pane = self.query_one(StepPane)
        pane.step = step
        pane.paint()
        self.say(step_hint(step))

    def say(self, text: Text) -> None:
        text.truncate(150, overflow="ellipsis")
        self.query_one("#c-hint", Static).update(text)

    # -- the actions ----------------------------------------------------

    def act(self, kind: str) -> None:
        if kind == "copy":
            self.action_copy()
        elif kind == "run":
            # Run leaves the screen: the sign-in prompt belongs in the shell.
            # The hidden flag is the way in, because a bare `fs connect` on a
            # terminal is this screen.
            line, _ = clients.run_in_shell(
                self.app, clients.command("connect"), back=NAME
            )
            self.say(line)
        elif kind == "back":
            self.action_back()

    def action_copy(self) -> None:
        """Copy the command as the pane shows it, placeholders and all."""
        outcome = clipboard.copy(self.app, command_text(self.step).plain)
        self.say(
            clipboard.line(
                outcome, "fs connect with placeholders · fill them before you run it"
            )
        )

    # -- navigation -----------------------------------------------------

    def action_to_pane(self) -> None:
        self.query_one(StepPane).focus()
        self.say(
            Text("› ↑↓ pick · ⏎ run · c copy · ← or esc back to the steps", style="dim")
        )

    def action_to_steps(self) -> None:
        self.query_one(StepList).focus()
        self.say(step_hint(self.step))

    def action_back(self) -> None:
        if self.query_one(StepPane).has_focus:
            self.action_to_steps()
        else:
            self.app.pop_screen()
