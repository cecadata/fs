"""Clients — the Settings hub (ADR 0003 §7.1), and the base of Auth (§7.2).

Radar's layout. Left: the mini frame over the client list. Middle: every linked
workspace in scope (`●` watched, `○` not). Right: the client's profile in eight
pinned rows, then its actions.

**The first paint is local config.** The clients, the workspaces and seven of
the eight rows come from `profiles.yml`. The session row is blank until a
worker has asked each profile, with the code of `fs auth status`. The model
counts come from the snapshot cache in the same worker, with no tenant call.

**Every action runs its command.** The screen starts `fs` again with the words
in `COMMANDS`, so an action and its command cannot drift apart. A sign-in, the
self-test and the wizard leave the screen, because they print or ask in the
shell. Sign out, Watch and Use run behind the screen, and their output is
dropped: the hint line says only which command ran and how it ended.

**One thing at a time.** A session read can renew a credential and write it to
the keychain, so a command never runs beside one: the read pass is ended, the
command waits for the one read that is in flight, and only the profile the
command touched is read again. Sign out asks first, on the hint line. Any key
but `⏎`, and any other line, ends the question.

**No secret appears on this screen, ever.** It holds a session state per
profile and nothing else: never a token, a cache entry, a keychain value, the
detail of a failed renewal, or a line a command printed.

**Nothing moves** (ADR 0003 §2). Every row is pinned and blank when empty, the
frame is padded to its tallest scope, and the pane keeps six action rows.
"""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.events import Key
from textual.widgets import DataTable, Static
from textual.worker import get_current_worker

from fabricsensei.cli.render import short_tenant, strip_control
from fabricsensei.cli.screens import layout
from fabricsensei.cli.screens.brand import HEAD_W, box, pill, screen_mark
from fabricsensei.cli.tokens import (
    EDGE,
    GLYPH_OFF,
    GLYPH_PASS,
    GLYPH_WARN,
    MENU_FG,
    NONE_DASH,
    OK_GREEN,
    TEAL,
    WARN_AMBER,
    truncate_middle,
)
from fabricsensei.core import auth as auth_port
from fabricsensei.core import board
from fabricsensei.core.profiles import Profile, ProfileStore

# -- sign-in state ------------------------------------------------------

#: `LOADING` is the first paint: the session has not been read yet.
LOADING, IN, OUT, EXPIRED, UNKNOWN, NONE = (
    "loading",
    "in",
    "out",
    "expired",
    "unknown",
    "none",
)
S_GLYPH = {
    LOADING: " ",
    IN: GLYPH_PASS,
    OUT: GLYPH_WARN,
    EXPIRED: GLYPH_WARN,
    UNKNOWN: GLYPH_WARN,
    NONE: GLYPH_OFF,
}
S_STYLE = {
    LOADING: "dim",
    IN: OK_GREEN,
    OUT: WARN_AMBER,
    EXPIRED: WARN_AMBER,
    UNKNOWN: WARN_AMBER,
    NONE: "dim",
}
S_WORD = {
    LOADING: "",
    IN: "signed in",
    OUT: "signed out",
    EXPIRED: "expired",
    UNKNOWN: "unknown",
    NONE: "no profile",
}
#: Attention order: what needs a sign-in first, what is fine last.
S_RANK = {EXPIRED: 0, OUT: 1, UNKNOWN: 2, NONE: 3, LOADING: 4, IN: 5}
#: The states that need a person.
NEEDS = (OUT, EXPIRED, UNKNOWN)

_STATE = {
    auth_port.STATE_SIGNED_IN: IN,
    auth_port.STATE_EXPIRED: EXPIRED,
    auth_port.STATE_SIGNED_OUT: OUT,
}

#: The one row of a config with no profile in it.
NO_CLIENT = "no client yet"

#: The footer's keys. A narrow footer wraps between two of them (#274).
KEY_PARTS = (
    "↑↓ move",
    "←→ list/table/actions",
    "click a header or s/r to sort",
    "⏎ actions",
    "esc back",
    "q quit",
)
KEYS = layout.JOINT.join(KEY_PARTS)


def read_session(profile: Profile) -> str:
    """One profile's sign-in state, with the code of `fs auth status`.

    Only the state comes back. The status object also holds the reason of a
    failed renewal, which is the identity backend's own text, so it stays here.
    """
    try:
        status = auth_port.status(profile)
    except Exception:  # noqa: BLE001 - a backend that will not load is unknown
        return UNKNOWN
    return _STATE.get(status.state, UNKNOWN)


def read_models(profile: Profile, name: str, workspace_id: str) -> int | None:
    """How many models this machine last saw in a workspace. No tenant call.

    `None` is a workspace with no snapshot: the count is blank, never zero.
    """
    from fabricsensei.cli.screens.radar import load_space
    from fabricsensei.core import radar

    try:
        space, _ = load_space(
            profile, radar.Space(name=name, id=workspace_id), cached_only=True
        )
    except Exception:  # noqa: BLE001 - a snapshot that will not read is blank
        return None
    return len(space.models) if space.status == radar.LOADED else None


# -- the commands -------------------------------------------------------

#: Action kind → the words after `fs`. `{client}` and `{workspace}` are filled
#: from the row under the cursor. The wizard goes through the hidden flag: bare
#: `fs connect` on a terminal is the Connect screen.
COMMANDS: dict[str, tuple[str, ...]] = {
    "login": ("auth", "login", "{client}"),
    "logout": ("auth", "logout", "{client}"),
    "watch": ("clients", "edit", "{client}", "--watch", "{workspace}"),
    "unwatch": ("clients", "edit", "{client}", "--unwatch", "{workspace}"),
    "use": ("clients", "use", "{client}"),
    "selftest": ("selftest",),
    "connect": ("connect", "--no-screen"),
}
#: The commands that print or ask, so they leave the screen for the shell.
SHELL = frozenset({"login", "selftest", "connect"})


def command(kind: str, client: str = "", workspace: str = "") -> list[str]:
    """The words after `fs` for one action."""
    fill = {"{client}": client, "{workspace}": workspace}
    return [fill.get(word, word) for word in COMMANDS[kind]]


def spoken(args: Sequence[str]) -> str:
    """A command as the hint line names it. The hidden flag is not named."""
    return " ".join(["fs", *(word for word in args if word != "--no-screen")])


def run_fs(args: Sequence[str], *, quiet: bool) -> int:
    """Start `fs` with `args` and return its exit code.

    `quiet` drops everything the command prints, so no line of it can reach
    the screen.
    """
    from fabricsensei.cli.screens.radar import fs_command

    argv = [*fs_command(), *args]
    if not quiet:
        return subprocess.run(argv, check=False).returncode
    return subprocess.run(
        argv,
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode


def ended(
    args: Sequence[str], code: int | None, *, quiet: bool, findings: bool = False
) -> Text:
    """The hint line for a command that is over. `None` = it never started.

    `findings` is for a command whose exit 1 is an answer, not an error
    (ADR 0001 §4): Blip with a failed refresh, Selftest with something to fix.
    It ran, so the line says so, with no warning.
    """
    words = spoken(args)
    if code == 0:
        return Text.assemble(("› ran ", TEAL), (words, f"bold {TEAL}"))
    if code == 1 and findings:
        return Text.assemble(
            ("› ran ", TEAL), (words, f"bold {TEAL}"), (" · findings", "dim")
        )
    how = "could not start" if code is None else f"ended with exit code {code}"
    tail = " · run it in the shell to see why" if quiet else ""
    return Text(f"› {GLYPH_WARN} {words} {how}{tail}", style=WARN_AMBER)


def run_in_shell(
    app: App[Any], args: Sequence[str], *, back: str, findings: bool = False
) -> tuple[Text, bool]:
    """Leave the screen, run `fs` with `args` in the shell, come back.

    The one way a screen hands the terminal to a command that prints or asks:
    Clients, Auth, Connect and the start screen all go through here. Returns
    the hint line that says how it ended, and whether the command started at
    all. `back` names the screen in the line that waits for `⏎`. `findings`
    reads exit 1 as an answer (`ended`).
    """
    code: int | None = None
    stopped = False
    try:
        with app.suspend():
            try:
                code = run_fs(args, quiet=False)
            except KeyboardInterrupt:
                stopped = True  # ctrl-c stops the command, not the screen
            else:
                # The command is over, so ctrl-c here is the same as `⏎`: it
                # says "back", not "the command was stopped".
                try:
                    input(f"\n  ⏎ back to {back} ")
                except (KeyboardInterrupt, EOFError):
                    pass
    except SuspendNotSupported:
        line = Text(
            f"› {GLYPH_WARN} this terminal cannot leave the screen · "
            f"run {spoken(args)} in the shell",
            style=WARN_AMBER,
        )
        return line, False
    except OSError:
        return ended(args, None, quiet=False), False
    if stopped:
        line = Text(f"› {GLYPH_WARN} {spoken(args)} was stopped", style=WARN_AMBER)
        return line, True
    return ended(args, code, quiet=False, findings=findings), True


# -- the data -----------------------------------------------------------


def fit(value: object, width: int) -> str:
    """Text for a cell: no control characters, cut to `width` cells."""
    text = Text(strip_control(value))
    text.truncate(width, overflow="ellipsis")
    return text.plain


@dataclass(frozen=True)
class Space:
    """One linked workspace of a client."""

    name: str
    id: str
    watched: bool


@dataclass
class Setup:
    """One client as Settings sees it. Config and a state: never a token."""

    i: int
    name: str
    profile: Profile | None = None
    repo: str = ""
    session: str = LOADING
    #: Workspace id → the model count of its snapshot.
    models: dict[str, int] = field(default_factory=dict)
    #: The snapshot has been asked for the counts, whatever it answered.
    counted: bool = False

    @property
    def has_profile(self) -> bool:
        return self.profile is not None

    @property
    def title(self) -> str:
        return self.name or NO_CLIENT

    @property
    def account(self) -> str:
        return self.profile.microsoft_account if self.profile else ""

    @property
    def read_only(self) -> bool:
        return self.profile.read_only if self.profile else True

    @property
    def spaces(self) -> list[Space]:
        """The linked workspaces, by name, each with its watch mark."""
        if self.profile is None:
            return []
        linked = self.profile.workspace_map
        watched = set(board.watch_map(self.profile.watch, linked).values())
        return [
            Space(name, linked[name], linked[name] in watched)
            for name in sorted(linked, key=board.fold)
        ]

    @property
    def watched(self) -> int:
        return sum(1 for space in self.spaces if space.watched)


def _home(path: str) -> str:
    home = str(Path.home())
    return "~" + path[len(home) :] if path.startswith(home) else path


def setups_of(store: ProfileStore, known: Sequence[Setup] = ()) -> list[Setup]:
    """Every profile of the config, by name. An empty config is one row with
    no profile, so the first client can be set up from here.

    `known` carries the session and the model counts of the last read over a
    reload, so a row is not blanked while it is read again.
    """
    before = {setup.name: setup for setup in known}
    out = []
    for i, name in enumerate(sorted(store.profiles)):
        repos = sorted(path for path, n in store.repo_map.items() if n == name)
        old = before.get(name)
        out.append(
            Setup(
                i,
                name,
                store.profiles[name],
                _home(repos[0]) if repos else "",
                old.session if old else LOADING,
                dict(old.models) if old else {},
                old.counted if old else False,
            )
        )
    return out or [Setup(0, "", session=NONE)]


# -- drawing ------------------------------------------------------------


def s_glyph(setup: Setup) -> Text:
    return Text(S_GLYPH[setup.session], style=S_STYLE[setup.session])


def slot(value: object, label: str) -> Text:
    """One number row of the frame."""
    return Text.assemble(
        (f"{value:>5}", f"bold {TEAL}"), (f"  {label:<10}", "dim")
    )


BLANK_SLOT = " " * 17


def floor(setups: Sequence[Setup], width: int | None = None) -> Text:
    """The signed-in share: teal signed in, yellow sign-in needed, grey the
    rest (no profile, or not read yet). `width`: a narrow screen's line; the
    box's floor otherwise."""
    inner = HEAD_W - 2 if width is None else max(width, 1)
    if not setups:
        return Text("━" * inner, style=EDGE)
    need = sum(1 for s in setups if s.session in NEEDS)
    signed = sum(1 for s in setups if s.session == IN)
    yellow = max(1, round(inner * need / len(setups))) if need else 0
    teal = min(inner - yellow, round(inner * signed / len(setups)))
    if signed and need and teal == 0:
        teal, yellow = 1, yellow - 1
    return Text.assemble(
        ("━" * teal, TEAL),
        ("━" * yellow, WARN_AMBER),
        ("━" * (inner - teal - yellow), EDGE),
    )


class ClientList(layout.ClickList, Static, can_focus=True):
    """The pinned list on the left: clients, or sign-in groups."""

    BINDINGS = [
        Binding("up,k", "move(-1)", show=False),
        Binding("down,j", "move(1)", show=False),
        Binding("right,l,enter", "screen.to_table", show=False),
        Binding("left,h", "screen.leave_list", show=False),
    ]
    DEFAULT_CSS = "ClientList { width: 30; height: auto; padding: 0 1 0 0; }"

    def __init__(self) -> None:
        super().__init__("", classes="-list")
        self.s = 0

    def on_focus(self) -> None:
        self.call_after_refresh(self.paint)  # has_focus settles after the event

    def on_blur(self) -> None:
        self.call_after_refresh(self.paint)

    def rows(self) -> int:
        screen = self.screen
        return len(screen.scopes()) if isinstance(screen, ClientsScreen) else 0

    def drill(self) -> None:
        self.screen.action_to_table()  # type: ignore[attr-defined]

    def action_move(self, step: int) -> None:
        screen = self.screen
        if isinstance(screen, ClientsScreen):
            at = self.next_row(step)
            if at == self.s:
                return  # narrow: the first or the last row, nothing changes
            self.s = at
            self.paint()
            self.call_after_refresh(self.keep_in_view)
            screen.scope_changed()

    def paint(self) -> None:
        if not self.is_attached:
            return  # a paint queued by the blur that closed the screen
        screen = self.screen
        if not isinstance(screen, ClientsScreen):
            return
        out = Text()
        width = self.room()
        for n, (label, child) in enumerate(screen.scopes()):
            if n:
                out.append("\n")
            label = f"  {label}" if child else label
            label = self.fit_label(label, width) if layout.stacked(self) else fit(
                label, width
            )
            on = n == self.s
            if on and self.has_focus:
                out.append_text(pill(label, True, width))
            else:
                plain = "dim" if child else MENU_FG
                out.append(" ")
                out.append(f" {label} ", style=f"bold {TEAL}" if on else plain)
                out.append(" " * (width - Text(label).cell_len + 1))
            out.append(" ")
            out.append_text(screen.mark(n))
        self.update(out)


# -- the table ----------------------------------------------------------


@dataclass(frozen=True)
class Row:
    """One table row: a client, and in Clients one of its workspaces."""

    s: Setup
    space: Space | None = None

    @property
    def key(self) -> str:
        # By linked name, which is unique in a profile. An id is not: one
        # workspace can be linked under two names.
        return f"{self.s.name}/{self.space.name if self.space else ''}"

    @property
    def models(self) -> int | None:
        return self.s.models.get(self.space.id) if self.space else None


#: kind → (header, width or None for the flexible one, sort key)
KINDS: dict[str, tuple[str, int | None, Callable[[Row], Any]]] = {
    "watch": ("", 1, lambda r: not (r.space and r.space.watched)),
    "workspace": ("workspace", None, lambda r: board.fold(r.space.name)),
    "client": ("client", 14, lambda r: r.s.i),
    "models": ("models", 6, lambda r: -1 if r.models is None else r.models),
    "session": ("", 1, lambda r: S_RANK[r.s.session]),
    "name": ("client", None, lambda r: r.s.i),
    "account": ("account", 22, lambda r: r.s.account.lower()),
    "state": ("session", 10, lambda r: S_RANK[r.s.session]),
    "mode": ("mode", 9, lambda r: not r.s.read_only),
    "ws": ("ws", 2, lambda r: len(r.s.spaces)),
}
WORKSPACE_COLUMNS = ("watch", "workspace", "client", "models")
CLIENT_COLUMNS = ("session", "name", "account", "state", "mode", "ws")
#: A narrow table gives way in this order (#274): `client` and `account`
#: shrink to their floor, then the columns go, first one first. The mark
#: (`watch`, `session`) and the name (`workspace`, `name`) always stay.
DROP = ("models", "client", "ws", "mode", "account", "state")
SHRINK = {"client": 8, "account": 12}


class ClientTable(layout.ClickTable, DataTable):
    """The middle table. Click a header to sort, again to reverse; s / r by key."""

    BINDINGS = [
        Binding("left,h", "screen.to_scope", show=False),
        Binding("right,l", "screen.to_pane", show=False),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
    ]
    DEFAULT_CSS = layout.table_css("ClientTable")

    def __init__(self, kinds: Sequence[str]) -> None:
        super().__init__(cursor_type="row", zebra_stripes=False)
        self.kinds = tuple(kinds)
        self.sort_col = self.kinds.index("client" if "client" in kinds else "name")
        self.reverse = False
        self.rows_by_key: dict[str, Row] = {}

    def shown(self) -> dict[str, int]:
        """The columns that fit the table's width, and their widths."""
        return layout.fit(
            {k: KINDS[k][1] for k in self.kinds},
            self.size.width or 70,
            drop=DROP,
            shrink=SHRINK,
            flex_min=12,
        )

    def widths(self) -> list[int]:
        return list(self.shown().values())

    def cell(self, kind: str, r: Row, width: int) -> Text:
        s, space = r.s, r.space
        dash = Text(NONE_DASH, style="dim")
        if kind == "watch":
            on = bool(space and space.watched)
            return Text("●", style="bold") if on else Text("○", style="dim")
        if kind == "workspace":
            on = bool(space and space.watched)
            name = fit(space.name if space else "", width)
            return Text(name, style="bold" if on else "")
        if kind == "client":
            return Text(fit(s.title, width), style="dim")
        if kind == "models":
            if r.models is None:
                return Text(" " * width)
            return Text(f"{r.models:>{width}}", style="" if r.models else "dim")
        if kind == "session":
            return s_glyph(s)
        if kind == "name":
            return Text(fit(s.title, width), style="bold")
        if kind == "account":
            if not s.has_profile:
                return dash
            account = truncate_middle(strip_control(s.account), width)
            return Text(account, style="dim")
        if kind == "state":
            style = "" if s.session == IN else S_STYLE[s.session]
            return Text(S_WORD[s.session], style=style)
        if kind == "mode":
            if not s.has_profile:
                return dash
            if s.read_only:
                return Text("read-only", style="dim")
            return Text("writable", style=WARN_AMBER)
        return Text(f"{len(s.spaces):>{width}}", style="dim")

    def fill(self, rows: Sequence[Row], keep: str | None = None) -> None:
        ordered = sorted(rows, key=lambda r: (r.s.i, r.key))
        ordered.sort(key=KINDS[self.kinds[self.sort_col]][2], reverse=self.reverse)
        self.clear(columns=True)
        shown = self.shown()
        for kind, width in shown.items():
            on = self.kinds.index(kind) == self.sort_col
            arrow = (" ▼" if self.reverse else " ▲") if on else ""
            head = Text.assemble(
                (KINDS[kind][0], f"bold {TEAL}" if arrow else ""), (arrow, TEAL)
            )
            self.add_column(head, width=width, key=kind)
        self.rows_by_key = {}
        for r in ordered:
            self.rows_by_key[r.key] = r
            self.add_row(
                *(self.cell(k, r, width) for k, width in shown.items()),
                key=r.key,
            )
        if keep and keep in self.rows_by_key:
            self.move_cursor(row=self.get_row_index(keep))

    def on_resize(self) -> None:
        if self.rows_by_key and self.columns and self.size.width:
            if [c.width for c in self.columns.values()] != self.widths():
                screen = self.screen
                if isinstance(screen, ClientsScreen):
                    screen.refill()

    def current_key(self) -> str | None:
        if not self.row_count:
            return None
        return self.coordinate_to_cell_key(self.cursor_coordinate).row_key.value


# -- the pane -----------------------------------------------------------

#: Every pane shows this many action rows, used or blank: it never reflows.
ACTION_ROWS = 6

#: Seconds the sign-out question ignores `⏎` after it appears. The pick and
#: the confirm are the same key, and a held key repeats.
CONFIRM_DEAD = 0.5

#: The eight pinned rows of the pane, in order (ADR 0003 §7.1).
LABELS = (
    "session",
    "account",
    "tenant",
    "sign-in",
    "mode",
    "watch",
    "repo",
    "active",
)
VALUE_W = 30


def actions_for(r: Row, active: str) -> list[tuple[str, str, str]]:
    """(label, key, kind). Fixed order; labels change, positions do not.

    Sign out is offered only to a profile that is signed in. Every other
    profile gets Sign in, and a row with no profile gets Set up.
    """
    s = r.s
    if not s.has_profile:
        sign = ("Set up", "i", "connect")
    elif s.session == IN:
        sign = ("Sign out", "x", "logout")
    else:
        sign = ("Sign in", "i", "login")
    watch = ("Unwatch" if r.space and r.space.watched else "Watch", "w", "watch")
    use = ("In use" if s.has_profile and active == s.name else "Use", "u", "use")
    return [
        sign,
        watch,
        use,
        ("Self-test", "t", "selftest"),
        ("New client", "n", "connect"),
        ("Back", "esc", "back"),
    ]


def profile_rows(s: Setup, active: str) -> list[tuple[str, Text]]:
    """The eight pinned rows. A row with nothing to say is `—`, and the
    session is blank until it has been read."""
    dash = Text(NONE_DASH, style="dim")
    session = Text.assemble(s_glyph(s), (f" {S_WORD[s.session]}", "bold"))
    if s.session == IN:
        session.append(" · renews silently", style="dim")
    if s.profile is None:
        return [(LABELS[0], session), *((label, dash) for label in LABELS[1:])]
    p = s.profile
    if p.read_only:
        mode = Text("read-only")
    else:
        mode = Text(f"{GLYPH_WARN} writable", style=WARN_AMBER)
    account = truncate_middle(strip_control(p.microsoft_account), VALUE_W)
    repo = truncate_middle(strip_control(s.repo), VALUE_W)
    values = [
        session,
        Text(account) if account else dash,
        Text(short_tenant(strip_control(p.tenant_id)) or NONE_DASH, style="dim"),
        Text(fit(p.auth_flow, VALUE_W) or NONE_DASH),
        mode,
        Text(f"{s.watched} of {len(s.spaces)}"),
        Text(repo, style="dim") if repo else dash,
        Text("yes", style=f"bold {TEAL}") if active == s.name else dash,
    ]
    return list(zip(LABELS, values, strict=True))


class ClientView(Static, can_focus=True):
    """The right pane: the eight rows, then the actions. ↑↓ pick, ⏎ run."""

    BINDINGS = [
        Binding("up,k", "move(-1)", show=False),
        Binding("down,j", "move(1)", show=False),
        Binding("enter", "run", show=False),
        Binding("left,h", "screen.leave_pane", show=False),
        *[Binding(key, f"key('{key}')", show=False) for key in "ixwutn"],
    ]
    DEFAULT_CSS = "ClientView { height: auto; padding: 0 1; }"

    def __init__(self) -> None:
        super().__init__("")
        self.row: Row | None = None
        self.k = 0

    @property
    def hub(self) -> ClientsScreen | None:
        if not self.is_attached:
            return None  # a blur or a paint after the screen closed
        screen = self.screen
        return screen if isinstance(screen, ClientsScreen) else None

    def show(self, row: Row | None) -> None:
        if row is None or self.row is None or row.key != self.row.key:
            self.k = 0
        self.row = row
        self.paint()

    def on_focus(self) -> None:
        self.call_after_refresh(self.paint)

    def on_blur(self) -> None:
        if self.hub is not None:
            self.hub.forget_confirm()
        self.call_after_refresh(self.paint)

    def action_move(self, step: int) -> None:
        hub = self.hub
        if self.row and hub is not None:
            hub.forget_confirm()
            if layout.goes_up(self, step, self.k == 0):
                hub.action_leave_pane()
                return
            self.k = layout.step(
                self, self.k, step, len(actions_for(self.row, hub.active))
            )
            layout.arrived(self, self.k == 0)
            self.paint()

    def action_run(self) -> None:
        hub = self.hub
        if self.row is None or hub is None:
            return
        if hub.confirming is not None:
            hub.confirm()
            return
        hub.act(actions_for(self.row, hub.active)[self.k][2], self.row)

    def action_key(self, key: str) -> None:
        hub = self.hub
        if self.row is None or hub is None:
            return
        hub.forget_confirm()
        for _, k, kind in actions_for(self.row, hub.active):
            if k == key:
                hub.act(kind, self.row)
                return

    def paint(self) -> None:
        hub, r = self.hub, self.row
        if hub is None:
            return
        if r is None:
            self.update(Text(hub.EMPTY, style="dim"))
            return
        title = Text.assemble(
            s_glyph(r.s), " ", (fit(r.s.title, 36), f"bold {TEAL}")
        )
        where = f"workspace {r.space.name}" if r.space else "client profile"
        facts = Table.grid(padding=(0, 2))
        facts.add_column(style="dim", width=7, no_wrap=True)
        facts.add_column(no_wrap=True, overflow="ellipsis", max_width=VALUE_W)
        for label, value in profile_rows(r.s, hub.active):
            facts.add_row(Text(label), value)
        acts = Table.grid(padding=(0, 2))
        acts.add_column(no_wrap=True, min_width=19)
        acts.add_column(no_wrap=True)
        rows = actions_for(r, hub.active)
        for n in range(ACTION_ROWS):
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
                title,
                Text(fit(where, 40), style="dim"),
                Text(),
                facts,
                Text(),
                Text("actions", style="dim"),
                acts,
            )
        )


# -- the screen ---------------------------------------------------------


class ClientsScreen(layout.Reflow):
    """Left: frame + clients. Middle: the workspaces. Right: the profile. A
    narrower terminal folds them by the width rule (`layout`)."""

    TAG, TITLE, NAME = "fs · clients", "C L I E N T S", "Clients"
    COLUMNS = WORKSPACE_COLUMNS
    EMPTY = "no workspace linked to this client"

    DEFAULT_CSS = layout.screen_css("ClientsScreen", "k") + """
    ClientsScreen #k-bar { height: 2; }
    """
    PREFIX = "k"
    KEY_PARTS = KEY_PARTS
    BINDINGS = [
        Binding("escape", "back", show=False),
        Binding("s", "next_sort", show=False),
        Binding("r", "reverse", show=False),
    ]

    def __init__(self, store: ProfileStore | None = None) -> None:
        super().__init__()
        #: The config would not load: the screen says so and lists nothing.
        self.unreadable = False
        self.store = store if store is not None else self._load()
        self.setups = setups_of(self.store)
        #: The row a Sign out is waiting on, until `⏎` or anything else.
        self.confirming: Row | None = None
        #: A command is running behind the screen. One at a time.
        self.busy = False
        #: Each reload starts a new read; an answer to an old one is dropped.
        self._reads = 0
        #: Held while one session is read, and while a command runs.
        self._reading = threading.Lock()
        #: When the hint line was last written, for the confirm's dead time.
        self._asked = 0.0
        self._head_h = 0

    def _load(self) -> ProfileStore:
        try:
            return ProfileStore.load()  # a YAML file; the keychain is not opened
        except Exception:  # noqa: BLE001 - a corrupt file fails in many ways
            self.unreadable = True
            return ProfileStore()

    def _say_unreadable(self) -> None:
        # Never the parser's own message: it can quote a value of the file.
        self.say(
            Text(
                f"› {GLYPH_WARN} the config could not be read · fs selftest says why",
                style=WARN_AMBER,
            )
        )

    @property
    def active(self) -> str:
        return self.store.active or ""

    # -- scopes ---------------------------------------------------------

    def scopes(self) -> list[tuple[str, bool]]:
        """The left list: (label, indented)."""
        return [("All clients", False), *((s.title, True) for s in self.setups)]

    def in_scope(self, n: int | None = None) -> list[Setup]:
        n = self.query_one(ClientList).s if n is None else n
        return list(self.setups) if n == 0 else [self.setups[n - 1]]

    def rows(self) -> list[Row]:
        return [Row(s, space) for s in self.in_scope() for space in s.spaces]

    def mark(self, n: int) -> Text:
        if n == 0:
            k = sum(1 for s in self.setups if s.session in NEEDS)
            return Text(f"{GLYPH_WARN}{k}" if k else "", style=WARN_AMBER)
        return s_glyph(self.setups[n - 1])

    def fallback(self) -> Row | None:
        """The pane's row when the table is empty: the first client in scope,
        so a client with no workspace can still be signed in."""
        scope = self.in_scope()
        return Row(scope[0]) if scope else None

    # -- compose --------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Horizontal(id="k-body"):
            with Vertical(id="k-left"):
                yield Static("", id="k-headbox")
                yield ClientList()
            with Vertical(id="k-mid"):
                yield Static("", id="k-bar")
                yield ClientTable(self.COLUMNS)
            with Vertical(id="k-pane"):
                yield ClientView()
        yield Static("", id="k-hint")
        yield Static(Text(KEYS, style="dim"), id="k-foot")

    def reflowed(self) -> None:
        self._paint_head()
        self._paint_bar()
        self.query_one(ClientList).paint()

    def on_mount(self) -> None:
        self._paint_bar()
        self.repaint()
        table = self.query_one(ClientTable)
        (table if table.row_count else self.query_one(ClientList)).focus()
        if self.unreadable:
            self._say_unreadable()
        self._read_pending()

    # -- the reads ------------------------------------------------------

    def _stop_reads(self) -> None:
        """End the read pass in flight: it asks no further profile.

        The one profile it is asking now cannot be stopped. Whoever needs it
        gone waits for `_reading`.
        """
        self._reads += 1
        self.workers.cancel_group(self, "clients-read")

    def on_unmount(self) -> None:
        self._stop_reads()  # a closed screen renews nobody's session

    def _read_pending(self) -> None:
        """Ask each profile that has no answer yet, off the UI thread.

        One pass at a time: a new pass ends the old one. On open that is every
        profile. After a command it is the profile the command touched, and
        whatever an ended pass left unread.
        """
        self._stop_reads()
        jobs = [
            (
                s.name,
                s.profile,
                None if s.counted else [(sp.name, sp.id) for sp in s.spaces],
                s.session == LOADING,
            )
            for s in self.setups
            if s.profile is not None and (not s.counted or s.session == LOADING)
        ]
        if jobs:
            self.run_worker(
                partial(self._read, self._reads, jobs),
                thread=True,
                group="clients-read",
            )

    def _read(
        self,
        read: int,
        jobs: Sequence[tuple[str, Profile, list[tuple[str, str]] | None, bool]],
    ) -> None:
        worker = get_current_worker()

        def ended() -> bool:
            return worker.is_cancelled or read != self._reads

        # The snapshot first: it is local. A session can wait on a network.
        for name, profile, spaces, _ in jobs:
            if spaces is None:
                continue
            if ended():
                return
            counts = {}
            for space_name, space_id in spaces:
                count = read_models(profile, space_name, space_id)
                if count is not None:
                    counts[space_id] = count
            self._post(self._models_done, read, name, counts)
        for name, profile, _, session in jobs:
            if not session:
                continue
            with self._reading:
                # Asked inside the lock: a command that took the lock first
                # has ended this pass, and its profile is read after it.
                if ended():
                    return
                state = read_session(profile)
            self._post(self._session_done, read, name, state)

    def _post(self, done: Callable[..., None], *args: object) -> None:
        try:
            self.app.call_from_thread(done, *args)
        except RuntimeError:
            pass  # the screen closed while the read ran

    def _setup(self, read: int, name: str) -> Setup | None:
        if read != self._reads or not self.is_attached:
            return None
        return next((s for s in self.setups if s.name == name), None)

    def _models_done(self, read: int, name: str, counts: dict[str, int]) -> None:
        setup = self._setup(read, name)
        if setup is not None:
            changed = counts != setup.models
            setup.models, setup.counted = counts, True
            if changed:
                self.repaint()

    def _session_done(self, read: int, name: str, session: str) -> None:
        setup = self._setup(read, name)
        if setup is not None and session != setup.session:
            setup.session = session
            self.repaint()

    def reload(self, *, blank: Sequence[str] = ()) -> None:
        """Read the config again after a command, then the sessions it changed.

        `blank` names the clients the command signed in or out. Their session,
        and that of every profile on the same account and tenant, is blank
        until it is read again. No other profile is asked again.
        """
        self.confirming = None
        try:
            self.store = ProfileStore.load()
        except Exception:  # noqa: BLE001 - a corrupt file fails in many ways
            self._say_unreadable()  # the rows of the last good read stay
        else:
            self.setups = setups_of(self.store, self.setups)
        shared = {
            s.profile.token_cache_name
            for s in self.setups
            if s.profile is not None and s.name in blank
        }
        for setup in self.setups:
            if setup.profile and setup.profile.token_cache_name in shared:
                setup.session = LOADING
        scopes = self.query_one(ClientList)
        scopes.s = min(scopes.s, len(self.scopes()) - 1)
        self.repaint()
        self._read_pending()

    # -- painting -------------------------------------------------------

    def head(self, n: int) -> Text:
        """The frame for scope `n`. Four pinned slots, blank when empty."""
        setups = self.in_scope(n)
        if n == 0:
            title, sub = self.TITLE, "every client"
            spaces = [space for s in setups for space in s.spaces]
            slots = [
                slot(len(setups), "clients"),
                slot(sum(1 for s in setups if s.session == IN), "signed in"),
                slot(len(spaces), "workspaces"),
                slot(sum(s.watched for s in setups), "watched"),
            ]
        else:
            s = setups[0]
            title = " ".join(s.title.upper()) if s.has_profile else s.title
            # A profile never signed in has no account yet: its session word
            # holds the scope line, so the frame never draws an empty row.
            account = s.account or S_WORD[s.session] or NONE_DASH
            sub = account if s.has_profile else S_WORD[NONE]
            # By id: a workspace linked under two names is one workspace.
            ids = {space.id for space in s.spaces}
            known = ids <= s.models.keys()
            models = sum(s.models[i] for i in ids) if known else ""
            slots = [
                Text(BLANK_SLOT),
                slot(len(s.spaces), "workspaces"),
                slot(s.watched, "watched"),
                slot(models, "models"),
            ]
            crumb = [(s.title, f"bold {TEAL}"), (sub, "dim")]
            return self._box(title, sub, slots, setups, crumb)
        return self._box(title, sub, slots, setups)

    def _box(
        self,
        title: str,
        sub: str,
        slots: Sequence[Text],
        setups: Sequence[Setup],
        crumb: Sequence[tuple[str, str]] | None = None,
    ) -> Text:
        """The frame. A narrow screen draws it as one line (#274), and its
        words get the room of that line: `crumb` in plain letters (#303),
        `every client` when none is given."""
        line = self.line if self.narrow else None
        room = (HEAD_W if line is None else line) - 4
        rows = [
            Text(),
            *screen_mark().split("\n"),
            Text(),
            Text(fit(title, room), style=f"bold {TEAL}"),
            Text(fit(sub, room), style="dim"),
            Text(),
            *slots,
            Text(),
        ]
        return box(
            self.TAG,
            rows,
            bad_share=0.0,
            empty=True,
            floor=floor(setups, line),
            line=line,
            crumb=crumb or [("every client", "bold")],
            tiny=self.tiny,
            # The account (or the group's count) is not a level under the
            # client: a dot joins them, not `›`.
            joint="  ·  ",
        )

    def _paint_head(self) -> None:
        if self.narrow:
            # One line; its height is the width's alone (#274).
            text = self.head(self.query_one(ClientList).s)
            self.query_one("#k-headbox", Static).update(text)
            return
        # Pad the frame to its tallest scope: the list under it then sits on
        # one row all session (ADR 0003 §2).
        tallest = max(len(self.head(n).split("\n")) for n in range(len(self.scopes())))
        self._head_h = max(self._head_h, tallest)
        text = self.head(self.query_one(ClientList).s)
        text.append("\n" * (self._head_h - len(text.split("\n"))))
        self.query_one("#k-headbox", Static).update(text)

    def _paint_bar(self) -> None:
        """Two pinned rows over the table: what it lists, what the marks mean."""
        self.bar(
            Text("every linked workspace", style="dim"),
            Text.assemble(
                ("●", "bold"),
                (" watched  ", "dim"),
                ("○", "dim"),
                (" not watched", "dim"),
            ),
        )

    def bar(self, what: Text, legend: Text) -> None:
        """The bar: the name, what the table lists, then the legend. Wider,
        one row. Narrow, the legend takes the second row, so no phrase is
        broken across two rows (#303)."""
        out = Text.assemble((self.NAME, f"bold {TEAL}"), "   ", what)
        if self.narrow:
            out.truncate(max(self.line, 1), overflow="ellipsis")
            out.append("\n")
        else:
            out.append(" · ", style="dim")
        out.append_text(legend)
        self.query_one("#k-bar", Static).update(out)

    def refill(self) -> None:
        table = self.query_one(ClientTable)
        table.fill(self.rows(), table.current_key())
        key = table.current_key()
        row = table.rows_by_key.get(key) if key else self.fallback()
        self.query_one(ClientView).show(row)

    def repaint(self) -> None:
        """The table, the pane, the frame and the list marks."""
        self.refill()
        self._paint_head()
        self.query_one(ClientList).paint()

    def say(self, text: Text, *, asks: Row | None = None) -> None:
        """Write the hint line.

        The sign-out question lives on this line. `asks` is the row it asks
        about, and any other line ends the question: a `⏎` can only confirm
        what the screen still shows.
        """
        self.confirming = asks
        self._asked = monotonic()
        text.truncate(150, overflow="ellipsis")
        self.query_one("#k-hint", Static).update(text)

    def row_hint(self, r: Row) -> Text:
        """The one line under the view for the row in the pane."""
        s, hi = r.s, f"bold {TEAL}"
        if r.space is None:
            words = [S_WORD[s.session], f"{len(s.spaces)} workspaces", "⏎ actions"]
            return Text.assemble(
                ("› ", TEAL),
                (fit(s.title, 40), hi),
                ("   " + " · ".join(word for word in words if word), "dim"),
            )
        words = ["● watched" if r.space.watched else "○ linked, not watched"]
        if r.models is not None:
            words.append(f"{r.models} models")
        return Text.assemble(
            ("› ", TEAL),
            (fit(f"{s.title}/{r.space.name}", 60), hi),
            ("   " + " · ".join([*words, "⏎ actions"]), "dim"),
        )

    # -- events ---------------------------------------------------------

    def scope_changed(self) -> None:
        self.refill()
        self._paint_head()
        row = self.query_one(ClientView).row
        self.say(self.row_hint(row) if row else Text(f"› {self.EMPTY}", style="dim"))

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        table = self.query_one(ClientTable)
        r = table.rows_by_key.get(event.row_key.value) if event.row_key else None
        if r is None or r.key != table.current_key():
            return  # a fill passes over other rows on its way to the cursor
        self.query_one(ClientView).show(r)
        if table.has_focus:
            self.say(self.row_hint(r))

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.action_to_pane()

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        # By key: a narrow table shows fewer columns than it sorts by (#274).
        kinds = self.query_one(ClientTable).kinds
        self._sort(kinds.index(str(event.column_key.value)))

    # -- the actions ----------------------------------------------------

    def act(self, kind: str, r: Row) -> None:
        """Run one pane action: its command, or a line that says why not."""
        s, hi = r.s, f"bold {TEAL}"
        self.forget_confirm()
        if kind == "back":
            self.action_back()
        elif kind == "login":
            self._start(command("login", s.name), blank=[s.name], shell=True)
        elif kind in ("connect", "selftest"):
            self._start(command(kind), shell=True)
        elif kind == "logout":
            if self.busy:
                self._say_busy()
                return
            self.say(
                Text.assemble(
                    ("› sign out of ", WARN_AMBER),
                    (s.name, hi),
                    (
                        "? every profile on the same account and tenant signs "
                        "out · ⏎ confirm · esc cancel",
                        "dim",
                    ),
                ),
                asks=r,
            )
        elif kind == "use":
            if self.active == s.name:
                self.say(
                    Text.assemble(
                        ("› ", TEAL), (s.name, hi), (" is the active client", "dim")
                    )
                )
            elif not s.has_profile:
                self._no_profile()
            else:
                self._start(command("use", s.name))
        elif kind == "watch":
            if not s.has_profile:
                self._no_profile()
            elif r.space is None:
                self.say(Text(f"› {self.NO_WORKSPACE}", style="dim"))
            elif r.space.watched and board.unwatch_leaves_none(
                board.watch_map(s.profile.watch, s.profile.workspace_map),
                {r.space.id},
            ):
                # An empty set is "all linked": every row would turn to watched.
                self.say(Text(f"› {self.LAST_WATCHED}", style="dim"))
            else:
                word = "unwatch" if r.space.watched else "watch"
                self._start(command(word, s.name, r.space.id))

    #: What Watch says with no workspace under the cursor.
    NO_WORKSPACE = "no linked workspace under the cursor · fs clients link adds one"
    #: What Unwatch says on the last watched workspace of a client.
    LAST_WATCHED = "the last watched workspace stays watched · watch another one first"

    def _no_profile(self) -> None:
        self.say(Text("› no profile yet · i sets one up", style="dim"))

    def confirm(self) -> None:
        """The `⏎` after Sign out: run it.

        A `⏎` in the first `CONFIRM_DEAD` seconds is the pick repeating, so it
        is dropped and the question stays. The drop starts the dead time again:
        a held key repeats faster than that, so it never confirms. Only a `⏎`
        after a full quiet dead time does.
        """
        r = self.confirming
        if r is None:
            return
        now = monotonic()
        if now - self._asked < CONFIRM_DEAD:
            self._asked = now
            return
        self.confirming = None
        self._start(command("logout", r.s.name), blank=[r.s.name])

    def forget_confirm(self) -> None:
        """Anything but `⏎` after Sign out cancels it."""
        if self.confirming is not None:
            self.say(Text("› sign-out cancelled · nothing was removed", style="dim"))

    def on_key(self, event: Key) -> None:
        # A key with no binding still answers the question: it is not `⏎`.
        if event.key != "enter":
            self.forget_confirm()

    def _say_busy(self) -> None:
        self.say(Text("› a command is running · one at a time", style="dim"))

    def _start(
        self, args: Sequence[str], *, blank: Sequence[str] = (), shell: bool = False
    ) -> None:
        """Start one command, after the session read in flight has ended.

        A read that renews a session writes the new credential to the
        keychain. A sign-out that ran beside it would be undone by that write.
        So the reads are stopped first, the command waits for the one read
        that cannot be stopped, and no read starts until the command is over.
        """
        if self.busy:
            self._say_busy()
            return
        self.busy = True
        self._stop_reads()
        self.say(Text(f"› running {spoken(args)} …", style="dim"))
        self.run_worker(
            partial(self._run, list(args), list(blank), shell),
            thread=True,
            group="clients-run",
        )

    def _run(self, args: list[str], blank: list[str], shell: bool) -> None:
        code: int | None = None
        with self._reading:  # held by the read in flight until it has ended
            if not shell:
                try:
                    code = run_fs(args, quiet=True)
                except OSError:
                    pass
        # A shell command runs on the UI thread, which owns the terminal. No
        # read can start before it: only the reload after it starts one.
        self._post(self._shell if shell else self._ran, args, blank, code)

    def _ran(self, args: list[str], blank: list[str], code: int | None) -> None:
        """A command behind the screen ended. Its output was dropped."""
        self.busy = False
        if not self.is_attached:
            return
        self.reload(blank=blank)
        self.say(ended(args, code, quiet=True))

    def _shell(self, args: list[str], blank: list[str], _: int | None = None) -> None:
        """Leave the screen, run the command in the shell, come back."""
        self.busy = False
        if not self.is_attached:
            return
        line, started = run_in_shell(self.app, args, back=self.NAME)
        # A command that never started changed no profile.
        self.reload(blank=blank if started else ())
        self.say(line)

    # -- navigation -----------------------------------------------------

    def _sort(self, col: int) -> None:
        table = self.query_one(ClientTable)
        if col == table.sort_col:
            table.reverse = not table.reverse
        else:
            table.sort_col, table.reverse = col, False
        self.refill()
        kind = table.kinds[col]
        label = KINDS[kind][0] or ("watched" if kind == "watch" else "session")
        self.say(
            Text.assemble(
                ("› sorted by ", TEAL),
                (label, f"bold {TEAL}"),
                (" ▼ descending" if table.reverse else " ▲ ascending", "dim"),
            )
        )

    def action_next_sort(self) -> None:
        table = self.query_one(ClientTable)
        self._sort((table.sort_col + 1) % len(table.kinds))

    def action_reverse(self) -> None:
        self._sort(self.query_one(ClientTable).sort_col)

    def action_to_table(self) -> None:
        table = self.query_one(ClientTable)
        if table.row_count:
            table.focus()
            row = table.rows_by_key.get(table.current_key() or "")
            if row is not None:
                self.say(self.row_hint(row))
        else:
            # Nothing to walk: the pane is the next stop.
            self.action_to_pane()

    def action_to_scope(self) -> None:
        self.query_one(ClientList).focus()

    def action_to_pane(self) -> None:
        pane = self.query_one(ClientView)
        if pane.row is None:
            self.say(Text(f"› {self.EMPTY}", style="dim"))
            return
        pane.focus()
        keys = " · ".join(
            f"{key} {label.lower()}"
            for label, key, _ in actions_for(pane.row, self.active)
            if key != "esc"
        )
        self.say(Text(f"› ↑↓ pick · ⏎ run · {keys} · esc back", style="dim"))

    def action_leave_pane(self) -> None:
        """One step left of the pane: the table, or the list when it is empty."""
        if self.query_one(ClientTable).row_count:
            self.action_to_table()
        else:
            self.action_to_scope()

    def action_back(self) -> None:
        if self.confirming is not None:
            self.forget_confirm()
        elif self.query_one(ClientView).has_focus:
            self.action_leave_pane()
        elif self.query_one(ClientTable).has_focus:
            self.action_to_scope()
        else:
            self.app.pop_screen()
