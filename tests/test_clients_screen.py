"""Clients and Auth on real data (#136, ADR 0003 §7.1 and §7.2).

Every test opens the real screen with Textual's headless pilot, on a temporary
config, the in-memory keychain and a recorded session backend. No test signs
in, starts `fs`, or reads a tenant: `subprocess.run` is a recorder.

The one that matters most is the secret walk at the end. It plants a marker in
the fake token, the fake cache entry, the fake keychain value and the text of a
failed renewal, walks every state of both screens, and reads the whole screen
after every key.
"""

from __future__ import annotations

import builtins
import contextlib
import re
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from html import unescape
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.text import Text
from textual.binding import Binding

from conftest import (
    FakeAuthProvider,
    FakeKeyring,
    KeyringBoom,
    screen_text,
    settle,
    tap,
)
from fabricsensei.cli.screens import auth as auth_screen
from fabricsensei.cli.screens import clients, host
from fabricsensei.cli.screens import radar as radar_screen
from fabricsensei.core import auth as auth_port
from fabricsensei.core import secrets
from fabricsensei.core.auth import SignInError
from fabricsensei.core.profiles import Profile, ProfileStore

SIZE = (160, 44)
BOTH = ("clients", "auth")
NAMES = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"]

#: The real dead time of the sign-out question, read before a fixture zeroes it.
DEAD = clients.CONFIRM_DEAD

#: Made-up ids. No tenant and no workspace has them.
TENANT = "0a0a0a0a-1111-4222-8333-{:012d}"
WS_SALES = "5a1e5000-0000-4000-8000-000000000001"
WS_STOCK = "5a1e5000-0000-4000-8000-000000000002"
WS_PLANS = "5a1e5000-0000-4000-8000-000000000003"

#: The old command names, hidden through v0.3 (ADR 0004 §7).
OLD_NAMES = {"watch", "status", "activity", "profile", "init", "doctor"}

MARK_TOKEN = "TKN7f3c-PLANTED-TOKEN"
MARK_CACHE = "CCH2a9e-PLANTED-CACHE"
MARK_KEYCHAIN = "KCH5d1b-PLANTED-KEYCHAIN"
MARK_ERROR = "ERR8c4d-PLANTED-DETAIL"
MARK_OUTPUT = "OUT3e6f-PLANTED-OUTPUT"
MARK_KEYERROR = "KER6b2a-PLANTED-KEYCHAIN-ERROR"
MARK_BROKEN = "BRK9d4c-PLANTED-BACKEND-ERROR"
#: The start of each marker too: a value cut by a narrow cell is still a leak.
STEMS = (
    "TKN7f3c",
    "CCH2a9e",
    "KCH5d1b",
    "ERR8c4d",
    "OUT3e6f",
    "KER6b2a",
    "BRK9d4c",
    "PLANTED",
)


# -- the fakes ----------------------------------------------------------


class Backend(FakeAuthProvider):
    """The recorded backend. One account's renewal is refused, one account
    breaks the backend, and a test can hold a renewal open with `hold`."""

    refused = "ops@echo.example"
    broken = "ops@foxtrot.example"

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        #: Renewal number → the gate it waits on, counted from 1.
        self.hold: dict[int, threading.Event] = {}
        self.entered = threading.Event()

    def acquire_silent(self, **kw):
        if kw["microsoft_account"] == self.refused:
            raise SignInError(f"invalid_grant {MARK_ERROR}", error_code="invalid_grant")
        if kw["microsoft_account"] == self.broken:
            raise RuntimeError(f"backend broke {MARK_BROKEN}")
        gate = self.hold.get(len(self.silent_calls) + 1)
        if gate is not None:
            self.entered.set()
            gate.wait(10)
        return super().acquire_silent(**kw)


def profile(n: int, name: str, **kw) -> Profile:
    return Profile(
        name=name,
        tenant_id=TENANT.format(n),
        client_id="c1c1c1c1-0000-4000-8000-000000000000",
        microsoft_account=f"ops@{name}.example",
        **kw,
    )


@pytest.fixture
def fleet(
    config_home: Path,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> SimpleNamespace:
    """Six profiles, one per way a session reads, with the markers planted.

    - `alpha` signed in: a cache entry that renews. Writable, a repo linked,
      two workspaces linked and one of them watched.
    - `bravo` expired: a token with no cache entry.
    - `charlie` signed out: nothing in the keychain, no workspace.
    - `delta` unknown: the keychain refuses the read, a marker in its error.
    - `echo` expired: the backend refuses the renewal, a marker in its message.
    - `foxtrot` unknown: the backend breaks with an error that is not a
      sign-in error, with a marker in it.
    """
    backend = Backend(token=MARK_TOKEN)
    backend.cache_blob = MARK_CACHE
    monkeypatch.setattr(auth_port, "resolve_provider", lambda: backend)

    store = ProfileStore()
    alpha = profile(
        1,
        "alpha",
        workspace_map={"Sales": WS_SALES, "Stock": WS_STOCK},
        watch={"Sales": WS_SALES},
        read_only=False,
        auth_flow="browser",
    )
    bravo = profile(2, "bravo", workspace_map={"Plans": WS_PLANS})
    charlie = profile(3, "charlie")
    delta = profile(4, "delta", workspace_map={"Plans": WS_PLANS})
    echo = profile(5, "echo")
    foxtrot = profile(6, "foxtrot")
    for p in (alpha, bravo, charlie, delta, echo, foxtrot):
        store.add(p)
    repo = tmp_path / "alpha-repo"
    repo.mkdir()
    store.link_repo(repo, "alpha")
    store.use("alpha")
    store.save()

    secrets.store_cache(alpha.token_cache_name, MARK_CACHE)
    secrets.store_token(alpha.token_cache_name, MARK_TOKEN)
    secrets.store_token(bravo.token_cache_name, MARK_KEYCHAIN)
    secrets.store_cache(delta.token_cache_name, MARK_CACHE)
    secrets.store_token(delta.token_cache_name, MARK_KEYCHAIN)
    secrets.store_cache(echo.token_cache_name, MARK_CACHE)
    secrets.store_cache(foxtrot.token_cache_name, MARK_CACHE)

    locked = secrets.cache_key(delta.token_cache_name)
    read = fake_keyring.get_password

    def get_password(service: str, username: str) -> str | None:
        if username == locked:
            fake_keyring.calls["get"] = fake_keyring.calls.get("get", 0) + 1
            raise KeyringBoom(f"keychain is locked {MARK_KEYERROR}")
        return read(service, username)

    monkeypatch.setattr(fake_keyring, "get_password", get_password)
    return SimpleNamespace(backend=backend, keyring=fake_keyring, store=store)


#: The commands that run behind the screen.
QUIET = {("auth", "logout"), ("clients", "edit"), ("clients", "use")}


class Ran(list):
    """The `fs` commands the screen started, and how each was started."""

    def __init__(self) -> None:
        super().__init__()
        self.how: list[dict] = []

    def quiet(self) -> list[dict]:
        """How each command behind the screen was started."""
        return [
            kw
            for argv, kw in zip(self, self.how, strict=True)
            if tuple(argv[1:3]) in QUIET
        ]


def child(argv, **kw) -> SimpleNamespace:
    """A fake `fs` that prints a marker on both of its streams.

    The marker goes wherever the screen pointed the stream: into the result
    when it asked for a pipe, to the terminal when it left the stream alone
    (the shell, with the screen away). Only `DEVNULL` drops it.
    """
    out = {}
    for stream in ("stdout", "stderr"):
        target = kw.get(stream)
        if kw.get("capture_output") or target == subprocess.PIPE:
            out[stream] = MARK_OUTPUT
        elif target is None:
            print(MARK_OUTPUT, file=getattr(sys, stream))
        elif target != subprocess.DEVNULL:
            target.write(MARK_OUTPUT)
    return SimpleNamespace(returncode=0, **out)


def runs(monkeypatch: pytest.MonkeyPatch, run) -> None:
    """Put `run` where the screen starts `fs`. The confirm's dead time is off."""
    monkeypatch.setattr(radar_screen, "fs_command", lambda: ["fs"])
    monkeypatch.setattr(clients.subprocess, "run", run)
    monkeypatch.setattr(clients, "CONFIRM_DEAD", 0.0)
    monkeypatch.setattr(builtins, "input", lambda *_: "")


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> Ran:
    """Every `fs` the screen starts, recorded instead of started."""
    seen = Ran()

    def record(argv, **kw):
        seen.append(list(argv))
        seen.how.append(kw)
        return child(argv, **kw)

    runs(monkeypatch, record)
    return seen


@contextlib.asynccontextmanager
async def opened(
    name: str, size: tuple[int, int] = SIZE, *, rest: bool = True
) -> Iterator:
    """The screen of command `name`, as `fs <name>` opens it.

    `rest=False` is for a test that holds a read open: it settles nothing.
    """
    app = host.ScreenApp(host.SCREENS[name])
    app.suspend = contextlib.nullcontext  # type: ignore[method-assign]
    async with app.run_test(size=size) as pilot:
        if rest:
            await settle(pilot)
        yield pilot


async def to_scope(push, screen, n: int) -> None:
    """Put the focus on entry `n` of the left list."""
    scopes = screen.query_one(clients.ClientList)
    await push("left", "left")
    assert scopes.has_focus, "left, left reaches the list from anywhere"
    for _ in screen.scopes():
        if scopes.s == n:
            return
        # Up or down to it: a narrow list stops at its ends (#303).
        await push("up" if scopes.s > n else "down")
    raise AssertionError(f"the list never reached entry {n}")


async def to_client(pilot, name: str) -> None:
    """Clients: the pane of client `name`, on its first workspace if any."""
    screen = pilot.app.screen
    names = [label for label, _ in screen.scopes()]

    async def push(*keys: str) -> None:
        await tap(pilot, *keys)

    await to_scope(push, screen, names.index(name))
    await tap(pilot, "right")
    if screen.query_one(clients.ClientTable).has_focus:
        await tap(pilot, "enter")
    assert screen.query_one(clients.ClientView).has_focus


def watches(client: str, **spaces: str) -> None:
    """Make `spaces` the watch set of `client` on disk, before a screen opens."""
    store = ProfileStore.load()
    store.profiles[client].watch = dict(spaces)
    store.save()


def pane(pilot) -> clients.ClientView:
    return pilot.app.screen.query_one(clients.ClientView)


def hint(pilot) -> str:
    """The hint line over the footer, as drawn. On a narrow screen the hint
    and the footer wrap to more rows (#274): the hint's rows are joined."""
    lines = screen_text(pilot.app).splitlines()
    n = len(lines) - 1
    while n > 0 and any(part in lines[n] for part in clients.KEY_PARTS):
        n -= 1
    rows = pilot.app.screen.query_one("#k-hint").size.height or 1
    return " ".join(line.strip() for line in lines[n - rows + 1 : n + 1])


def pane_labels(pilot) -> list[str]:
    """The first word of each of the eight lines under the pane's title."""
    text = screen_text(pilot.app)
    lines = [line.rpartition("│")[2].strip() for line in text.splitlines()]
    start = next(n for n, line in enumerate(lines) if line.startswith("session"))
    return [
        next(label for label in clients.LABELS if line.startswith(label))
        for line in lines[start : start + 8]
    ]


_SVG_TEXT = re.compile(r"<text [^>]*clip-path[^>]*>(.*?)</text>")


async def test_the_screen_text_is_the_screenshot(fleet, ran) -> None:
    """Every run of text in Textual's own screenshot is in `screen_text`."""
    async with opened("clients") as pilot:
        await tap(pilot, "enter", "x")
        text = "".join(screen_text(pilot.app).split())
        runs_of_text = _SVG_TEXT.findall(pilot.app.export_screenshot())
        assert len(runs_of_text) > 50
        for run in runs_of_text:
            assert "".join(unescape(run).split()) in text, run
        assert "signoutofalpha?" in text


# -- the eight pinned rows ----------------------------------------------


async def test_the_pane_says_what_each_profile_and_its_session_are(fleet, ran) -> None:
    """The eight rows for every profile, and Sign out only for a signed-in one."""
    async with opened("clients") as pilot:
        await to_client(pilot, "alpha")
        rows = dict(clients.profile_rows(pane(pilot).row.s, "alpha"))
        assert rows["session"].plain == "✓ signed in · renews silently"
        assert rows["account"].plain == "ops@alpha.example"
        assert rows["tenant"].plain == "0a0a0a0a…0001"  # short, not the whole id
        assert rows["sign-in"].plain == "browser"
        assert rows["mode"].plain == "⚠ writable"
        assert rows["watch"].plain == "1 of 2"
        assert rows["repo"].plain.endswith("alpha-repo")
        assert rows["active"].plain == "yes"
        assert pane_labels(pilot) == list(clients.LABELS)
        text = screen_text(pilot.app)
        for value in ("signed in", "ops@alpha.example", "browser", "1 of 2"):
            assert value in text

        states = {}
        for name in NAMES[1:]:
            await to_client(pilot, name)
            assert pane_labels(pilot) == list(clients.LABELS), name
            found = clients.profile_rows(pane(pilot).row.s, "alpha")
            assert [label for label, _ in found] == list(clients.LABELS)
            row = dict(found)
            states[name] = row["session"].plain
            assert row["mode"].plain == "read-only"
            assert row["active"].plain == "—"
            labels = [label for label, _, _ in clients.actions_for(pane(pilot).row, "")]
            assert labels[0] == "Sign in", name
            assert "Sign out" not in screen_text(pilot.app)
            await tap(pilot, "x")
            assert pilot.app.screen.confirming is None
        assert states == {
            "bravo": "⚠ expired",
            "charlie": "⚠ signed out",
            "delta": "⚠ unknown",
            "echo": "⚠ expired",
            "foxtrot": "⚠ unknown",
        }
        assert ran == []


async def test_a_config_with_no_profile_is_one_row_to_set_up(ran) -> None:
    async with opened("clients") as pilot:
        await to_client(pilot, clients.NO_CLIENT)
        assert pane_labels(pilot) == list(clients.LABELS)
        rows = dict(clients.profile_rows(pane(pilot).row.s, ""))
        assert rows["session"].plain == "○ no profile"
        assert {rows[label].plain for label in clients.LABELS[1:]} == {"—"}
        assert "Set up" in screen_text(pilot.app)
        labels = [label for label, _, _ in clients.actions_for(pane(pilot).row, "")]
        assert labels[0] == "Set up"
        await tap(pilot, "i")
        assert ran == [["fs", "connect", "--no-screen"]], "never bare fs connect"
        await tap(pilot, "x", "w", "u")
        assert len(ran) == 1, "a row with no profile has nothing else to run"


def test_the_pass_state_is_the_ansi_name_and_teal_is_not_a_state() -> None:
    from fabricsensei.cli import tokens

    assert clients.S_STYLE[clients.IN] == tokens.OK_GREEN == "green"
    for state, style in clients.S_STYLE.items():
        assert "#" not in style, state
    source = Path(clients.__file__).read_text(encoding="utf-8") + Path(
        auth_screen.__file__
    ).read_text(encoding="utf-8")
    assert not re.search(r"#[0-9A-Fa-f]{6}\b", source), "no colour outside tokens.py"


def test_the_host_opens_the_real_screens_and_auth_sorts_as_the_prototype() -> None:
    assert isinstance(host.SCREENS["clients"](), clients.ClientsScreen)
    assert isinstance(host.SCREENS["auth"](), auth_screen.AuthScreen)
    assert clients.ClientsScreen.__module__ == "fabricsensei.cli.screens.clients"
    assert auth_screen.AuthScreen.__module__ == "fabricsensei.cli.screens.auth"
    writable = clients.Row(clients.Setup(0, "a", profile(1, "a", read_only=False)))
    read_only = clients.Row(clients.Setup(1, "b", profile(2, "b")))
    mode = clients.KINDS["mode"][2]
    assert sorted([writable, read_only], key=mode) == [read_only, writable]
    assert clients.KINDS["ws"][:2] == ("ws", 2)


# -- the session loads in a worker --------------------------------------


async def test_the_first_frame_has_the_rows_before_the_session_is_read(
    fleet, ran, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    asked: list[str] = []

    def slow(profile: Profile) -> str:
        asked.append(profile.name)
        gate.wait(10)
        return clients.IN

    monkeypatch.setattr(clients, "read_session", slow)
    try:
        async with opened("clients", rest=False) as pilot:
            await settle(pilot, workers=False)
            view = pane(pilot)
            assert view.row is not None and view.row.s.name == "alpha"
            assert view.row.s.session == clients.LOADING
            assert pane_labels(pilot) == list(clients.LABELS)
            rows = dict(clients.profile_rows(view.row.s, "alpha"))
            assert rows["session"].plain.strip() == ""
            assert rows["account"].plain == "ops@alpha.example"
            text = screen_text(pilot.app)
            assert "ops@alpha.example" in text and "0a0a0a0a…0001" in text
            for word in ("signed in", "signed out", "expired", "unknown"):
                assert word not in text.replace("0  signed in", "")
            assert not gate.is_set(), "the read has not ended"

            gate.set()
            await settle(pilot)
            assert asked == NAMES
            assert view.row.s.session == clients.IN
            assert "✓ signed in · renews silently" in screen_text(pilot.app)
    finally:
        gate.set()


async def test_the_model_count_is_the_snapshot_and_blank_without_one(
    fleet, ran, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`no_socket` fails this test if the count asks a tenant."""
    assert clients.read_models(fleet.store.profiles["alpha"], "Sales", WS_SALES) is None

    def count(profile: Profile, name: str, workspace_id: str) -> int | None:
        return 3 if workspace_id == WS_SALES else None

    monkeypatch.setattr(clients, "read_models", count)
    async with opened("clients") as pilot:
        table = pilot.app.screen.query_one(clients.ClientTable)
        cells = {
            row.space.name: table.get_row(key)[3].plain.strip()
            for key, row in table.rows_by_key.items()
            if row.s.name == "alpha"
        }
        assert cells == {"Sales": "3", "Stock": ""}


# -- each action runs its command ---------------------------------------


@pytest.mark.parametrize("width", [60, 80, 120, 160])
async def test_each_action_runs_its_command(fleet, ran, width: int) -> None:
    """By key and by pick. The table offers linked workspaces only, a sign-out
    waits for one confirm, and no command is a hidden old name."""
    # A second watched workspace, so that Sales is not the last one.
    watches("alpha", Sales=WS_SALES, Plans=WS_PLANS)
    async with opened("clients", (width, 44)) as pilot:
        table = pilot.app.screen.query_one(clients.ClientTable)
        offered = {(row.s.name, row.space.id) for row in table.rows_by_key.values()}
        linked = {
            (name, workspace_id)
            for name, p in fleet.store.profiles.items()
            for workspace_id in p.workspace_map.values()
        }
        assert offered == linked

        await to_client(pilot, "alpha")
        view = pane(pilot)
        assert view.row.space.name == "Sales" and view.row.space.watched
        assert "Unwatch" in screen_text(pilot.app)
        await tap(pilot, "u")
        assert ran == [], "alpha is in use"
        await tap(pilot, "w")
        assert ran == [["fs", "clients", "edit", "alpha", "--unwatch", WS_SALES]]
        await tap(pilot, "left", "down", "enter")
        assert view.row.space.name == "Stock" and not view.row.space.watched
        await tap(pilot, "w")
        assert ran[1:] == [["fs", "clients", "edit", "alpha", "--watch", WS_STOCK]]
        await tap(pilot, "x")
        assert len(ran) == 2, "no call before the ⏎"
        assert "sign out of alpha?" in hint(pilot) and "⏎ confirm" in hint(pilot)
        await tap(pilot, "enter")
        assert ran[2:] == [["fs", "auth", "logout", "alpha"]]
        assert "ran fs auth logout alpha" in hint(pilot)

        await to_client(pilot, "charlie")
        await tap(pilot, "w")
        assert len(ran) == 3 and "no linked workspace" in hint(pilot)

        await to_client(pilot, "bravo")
        left: list[bool] = []

        @contextlib.contextmanager
        def suspend():
            left.append(True)
            yield

        pilot.app.suspend = suspend
        await tap(pilot, "i")
        assert ran[3:] == [["fs", "auth", "login", "bravo"]]
        assert left == [True], "the sign-in prompt belongs in the shell"
        assert "ran fs auth login bravo" in hint(pilot)
        await tap(pilot, "u", "t", "n")
        assert ran[4:] == [
            ["fs", "clients", "use", "bravo"],
            ["fs", "selftest"],
            ["fs", "connect", "--no-screen"],  # never bare `fs connect`
        ]
        await tap(pilot, "down", "down", "down", "enter")  # the pick: Self-test
        await tap(pilot, "down", "enter")  # the pick: New client
        assert ran[7:] == [["fs", "selftest"], ["fs", "connect", "--no-screen"]]

    listed = [*ran, *(["fs", *words] for words in clients.COMMANDS.values())]
    for argv in listed:
        assert argv[0] == "fs"
        assert not OLD_NAMES & set(argv), argv
        assert argv[1:] != ["connect"], "bare fs connect is the screen"


async def test_unwatch_on_the_last_watched_workspace_is_refused_on_the_hint_line(
    fleet, ran
) -> None:
    """An empty watch set means all linked: the unwatch of the last watched
    workspace would turn every row to watched. No command starts."""
    refusal = f"› {clients.ClientsScreen.LAST_WATCHED}"
    assert refusal == (
        "› the last watched workspace stays watched · watch another one first"
    )
    both = {"Sales": WS_SALES, "Stock": WS_STOCK}
    #: client, its watch set → the workspace under the cursor, refused.
    for name, watch, space, refused in [
        ("alpha", {"Sales": WS_SALES}, "Sales", True),
        # bravo never chose: its one linked workspace is watched.
        ("bravo", {}, "Plans", True),
        ("bravo", {"Plans": WS_PLANS}, "Plans", True),
        ("alpha", both, "Sales", False),
        # Watched and not linked counts: the set does not go empty.
        ("alpha", {"Sales": WS_SALES, "Plans": WS_PLANS}, "Sales", False),
    ]:
        row = (name, watch)
        watches(name, **watch)
        ran.clear()
        async with opened("clients") as pilot:
            await to_client(pilot, name)
            view = pane(pilot)
            assert view.row.space.name == space and view.row.space.watched, row
            await tap(pilot, "w")
            if refused:
                assert ran == [] and not pilot.app.screen.busy, row
                assert hint(pilot).strip() == refusal, row
                assert view.row.space.watched, row
            else:
                ws = view.row.space.id
                assert ran == [["fs", "clients", "edit", name, "--unwatch", ws]], row
                assert clients.ClientsScreen.LAST_WATCHED not in hint(pilot), row


# -- the sign-out question ----------------------------------------------


def bound_keys() -> list[str]:
    """Every key a binding of the screen, its widgets or its app names."""
    keys: set[str] = set()
    owners = (
        host.ScreenApp,
        clients.ClientsScreen,
        clients.ClientList,
        clients.ClientTable,
        clients.ClientView,
    )
    for owner in owners:
        for cls in owner.__mro__:
            for binding in vars(cls).get("BINDINGS", ()):
                key = binding.key if isinstance(binding, Binding) else binding[0]
                keys.update(part.strip() for part in key.split(","))
    return sorted(keys)


async def test_anything_but_the_confirm_cancels_the_sign_out(fleet, ran) -> None:
    """Every bound key, and a few with no binding. After any of them the
    question is gone from the screen, and the next `⏎` signs nobody out."""
    keys = bound_keys()
    assert {"s", "r", "escape", "left", "down", "w", "u", "tab"} <= set(keys)
    assert len(keys) > 30, "the bindings of DataTable, Screen and App are in"
    # `⏎` is the confirm. `x` asks again. The quit keys are the next test.
    keys = [k for k in keys if k not in ("enter", "x", "q", "ctrl+q")]
    async with opened("clients") as pilot:
        screen = pilot.app.screen
        view = screen.query_one(clients.ClientView)
        for key in [*keys, "z", "space", "1", "f5"]:
            at_alpha = view.has_focus and view.row and view.row.s.name == "alpha"
            if not at_alpha:
                await to_client(pilot, "alpha")
            await tap(pilot, "x")
            assert screen.confirming is not None, key
            assert "sign out of alpha?" in hint(pilot), key
            await tap(pilot, key)
            assert screen.confirming is None, key
            assert "sign out of" not in hint(pilot), key
            await tap(pilot, "enter")
            assert not [argv for argv in ran if "logout" in argv], key
            if screen.confirming is not None:
                await tap(pilot, "escape")  # that `⏎` picked Sign out again

        # Whatever writes the hint line ends the question: a `⏎` confirms only
        # what the screen still shows.
        await to_client(pilot, "alpha")
        await tap(pilot, "x")
        assert screen.confirming is not None
        screen.say(Text("› any other line"))
        assert screen.confirming is None
        await tap(pilot, "x")
        screen.reload()
        assert screen.confirming is None


@pytest.mark.parametrize("key", ["q", "ctrl+q"])
async def test_quit_at_the_question_signs_nobody_out(fleet, ran, key: str) -> None:
    async with opened("clients") as pilot:
        await to_client(pilot, "alpha")
        await tap(pilot, "x")
        assert pilot.app.screen.confirming is not None
        await pilot.press(key)
        await pilot.pause()
        assert pilot.app.return_code == 0
    assert ran == []


async def test_sign_out_is_refused_while_a_command_runs(
    fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    started: list[list[str]] = []

    def slow(argv, **_):
        started.append(list(argv))
        gate.wait(10)
        return SimpleNamespace(returncode=0)

    runs(monkeypatch, slow)
    watches("alpha", Sales=WS_SALES, Stock=WS_STOCK)
    try:
        async with opened("clients") as pilot:
            screen = pilot.app.screen
            await to_client(pilot, "alpha")
            await pilot.press("w")
            await pilot.pause(0.2)
            assert screen.busy and len(started) == 1
            for key in ("x", "t", "n"):
                await tap(pilot, key, workers=False)
                assert screen.confirming is None
                assert "a command is running · one at a time" in hint(pilot), key
            gate.set()
            await settle(pilot)
            assert "ran fs clients edit alpha" in hint(pilot)
            assert screen.confirming is None and not screen.busy
            assert len(started) == 1
    finally:
        gate.set()


# -- a command and what the screen shows after it -----------------------


async def test_the_screen_shows_what_the_command_wrote(
    fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a command the config is read again: the screen never keeps its
    own copy of a watch set or of the active client."""

    def write(argv, **_):
        store = ProfileStore.load()
        if argv[1:3] == ["clients", "use"]:
            store.use(argv[3])
        else:
            store.profiles["alpha"].watch = {"Sales": WS_SALES, "Stock": WS_STOCK}
        store.save()
        return SimpleNamespace(returncode=0)

    runs(monkeypatch, write)
    async with opened("clients") as pilot:
        await to_client(pilot, "bravo")
        await tap(pilot, "u")
        assert pilot.app.screen.active == "bravo"
        assert "In use" in screen_text(pilot.app)
        await to_client(pilot, "alpha")
        await tap(pilot, "left", "down", "enter", "w")
        rows = dict(clients.profile_rows(pane(pilot).row.s, "bravo"))
        assert rows["watch"].plain == "2 of 2"


async def test_a_command_that_does_not_end_well_says_so(
    fleet, config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed command, one that cannot start, a ctrl-c in the shell, a
    terminal that cannot leave the screen, and a config a command broke. The
    screen stays up, says which, and shows none of the command's output."""
    how = ["fail"]
    started: list[list[str]] = []

    def run(argv, **kw):
        started.append(list(argv))
        if how[0] == "fail":
            assert kw["stdout"] == kw["stderr"] == clients.subprocess.DEVNULL
            return SimpleNamespace(returncode=2, stdout=MARK_OUTPUT, stderr=MARK_OUTPUT)
        if how[0] == "missing":
            raise FileNotFoundError(f"no such file {MARK_OUTPUT}")
        if how[0] == "ctrl-c":
            raise KeyboardInterrupt
        (config_home / "profiles.yml").write_text("profiles: [broken]\n")
        return SimpleNamespace(returncode=0)

    runs(monkeypatch, run)
    async with opened("clients") as pilot:
        screen = pilot.app.screen
        await to_client(pilot, "bravo")
        await tap(pilot, "u")
        assert "fs clients use bravo ended with exit code 2" in hint(pilot)
        assert "PLANTED" not in screen_text(pilot.app)

        how[0] = "missing"
        await tap(pilot, "u")
        assert "fs clients use bravo could not start" in hint(pilot)
        await tap(pilot, "t")
        assert "fs selftest could not start" in hint(pilot)
        assert "PLANTED" not in screen_text(pilot.app)
        assert not screen.busy

        how[0] = "ctrl-c"
        await tap(pilot, "i")
        assert pilot.app.return_code is None, "the screen is still up"
        assert "fs auth login bravo was stopped" in hint(pilot)
        assert not screen.busy

        # The headless driver cannot leave the screen, like a few terminals.
        del pilot.app.suspend
        started.clear()
        await tap(pilot, "i")
        assert started == [], "a command that cannot have the terminal never starts"
        line = hint(pilot)
        assert "this terminal cannot leave the screen" in line
        assert "run fs auth login bravo in the shell" in line
        assert not screen.busy
        await tap(pilot, "left")
        assert screen.query_one(clients.ClientTable).has_focus

        how[0] = "corrupt"
        await tap(pilot, "enter", "u")
        assert len(screen.setups) == 6, "the rows of the last good read stay"
        assert "ops@bravo.example" in screen_text(pilot.app)


# -- a command and the session reads ------------------------------------


async def test_a_sign_out_waits_for_the_session_read_in_flight(
    config_home: Path, fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that is renewing a session writes the credential back. A
    sign-out beside it would be undone by that write, so the sign-out waits.

    Two profiles share one account and tenant, so one keychain entry. The
    first is read and shows signed in. The renewal of the second is held
    open, then the operator signs the first one out.
    """
    backend = Backend(token=MARK_TOKEN)
    backend.cache_blob = MARK_CACHE
    gate = backend.hold[2] = threading.Event()
    monkeypatch.setattr(auth_port, "resolve_provider", lambda: backend)
    alpha = profile(1, "alpha")
    twin = Profile(
        name="twin",
        tenant_id=alpha.tenant_id,
        client_id=alpha.client_id,
        microsoft_account=alpha.microsoft_account,
    )
    assert twin.token_cache_name == alpha.token_cache_name
    store = ProfileStore()
    store.add(alpha)
    store.add(twin)
    store.save()
    secrets.store_cache(alpha.token_cache_name, MARK_CACHE)

    started: list[list[str]] = []

    def sign_out(argv, **_):
        started.append(list(argv))
        secrets.purge(alpha.token_cache_name)  # what `fs auth logout` does
        return SimpleNamespace(returncode=0)

    runs(monkeypatch, sign_out)
    try:
        async with opened("auth", rest=False) as pilot:
            app = pilot.app
            for _ in range(100):
                await pilot.pause(0.02)
                if backend.entered.is_set():
                    break
            assert backend.entered.is_set(), "the second renewal is in flight"
            sessions = {s.name: s.session for s in app.screen.setups}
            assert sessions == {"alpha": clients.IN, "twin": clients.LOADING}

            await tap(pilot, "enter", "x", "enter", workers=False)
            await pilot.pause(0.3)
            assert started == [], "the sign-out waits for the read"
            assert "running fs auth logout alpha" in hint(pilot)
            assert fake_keyring.store, "nothing is removed yet"

            gate.set()
            await settle(pilot)
            assert started == [["fs", "auth", "logout", "alpha"]]
            assert len(backend.silent_calls) == 2, "the held renewal did end"
            assert fake_keyring.store == {}, "no read wrote the credential back"
            sessions = {s.name: s.session for s in app.screen.setups}
            assert sessions == {"alpha": clients.OUT, "twin": clients.OUT}
    finally:
        gate.set()


async def first_read(pilot, asked: list[str]) -> None:
    """Wait for the read pass to ask its first profile, on a slow runner too.

    The read is held by a gate, so the list cannot grow past one while we wait.
    """
    for _ in range(250):
        if asked:
            return
        await pilot.pause(0.02)


async def test_a_command_ends_the_read_pass_and_one_session_is_read_at_a_time(
    fleet, ran, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    asked: list[str] = []
    inside = [0, 0]  # now, and the most at once

    def slow(profile: Profile) -> str:
        inside[0] += 1
        inside[1] = max(inside)
        asked.append(profile.name)
        if len(asked) == 1:
            gate.wait(10)
        inside[0] -= 1
        return clients.OUT

    monkeypatch.setattr(clients, "read_session", slow)
    try:
        async with opened("clients", rest=False) as pilot:
            await first_read(pilot, asked)
            assert asked == ["alpha"]
            await tap(pilot, "enter", "t", workers=False)
            await pilot.pause(0.3)
            assert ran == [], "the command waits for the read in flight"
            assert asked == ["alpha"], "the pass asked nobody else"
            gate.set()
            await settle(pilot)
            assert ran == [["fs", "selftest"]]
            # The ended pass left every answer open: all six are read now.
            assert asked == ["alpha", *NAMES]
            assert inside[1] == 1, "never two session reads at once"
            assert {s.session for s in pilot.app.screen.setups} == {clients.OUT}
    finally:
        gate.set()


async def test_a_command_reads_again_only_the_profile_it_touched(
    fleet, ran, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    counted: list[str] = []

    def session(profile: Profile) -> str:
        asked.append(profile.name)
        return clients.OUT

    def count(profile: Profile, name: str, workspace_id: str) -> int | None:
        counted.append(profile.name)
        return 1

    monkeypatch.setattr(clients, "read_session", session)
    monkeypatch.setattr(clients, "read_models", count)
    # Plans of bravo is not watched, so `w` is a Watch and it runs.
    watches("bravo", Sales=WS_SALES)
    async with opened("clients") as pilot:
        assert len(asked) == 6 and len(counted) == 4
        asked.clear()
        counted.clear()
        await to_client(pilot, "bravo")
        await tap(pilot, "u", "w", "t")
        assert len(ran) == 3
        assert asked == [], "Use, Watch and Self-test change no session"
        await tap(pilot, "i")
        assert asked == ["bravo"]
        assert counted == [], "the snapshot is counted once"


async def test_quit_during_a_read_asks_no_further_profile(
    fleet, ran, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    asked: list[str] = []
    done = threading.Event()

    def slow(profile: Profile) -> str:
        asked.append(profile.name)
        gate.wait(10)
        done.set()
        return clients.IN

    monkeypatch.setattr(clients, "read_session", slow)
    try:
        async with opened("clients", rest=False) as pilot:
            await first_read(pilot, asked)
            assert asked == ["alpha"]
            await pilot.press("q")
            await pilot.pause()
            assert pilot.app.return_code == 0
    finally:
        gate.set()
    assert done.wait(5)
    for _ in range(50):
        time.sleep(0.02)  # room for a pass that did not stop to ask again
    assert asked == ["alpha"]


# -- Auth ---------------------------------------------------------------


async def test_auth_lists_the_clients_by_sign_in_group(fleet, ran) -> None:
    async with opened("auth") as pilot:
        screen = pilot.app.screen
        assert isinstance(screen, auth_screen.AuthScreen)
        assert [label for label, _ in screen.scopes()] == [
            "All clients",
            "Signed in",
            "Sign-in needed",
            "No profile",
        ]
        table = screen.query_one(clients.ClientTable)
        groups = {}
        await tap(pilot, "left")
        for label, _ in screen.scopes():
            groups[label] = sorted(row.s.name for row in table.rows_by_key.values())
            await tap(pilot, "down")
        assert groups == {
            "All clients": NAMES,
            "Signed in": ["alpha"],
            "Sign-in needed": NAMES[1:],
            "No profile": [],
        }
        heads = [column.label.plain.strip(" ▲▼") for column in table.columns.values()]
        assert heads == ["", "client", "account", "session", "mode", "ws"]
        text = screen_text(pilot.app)
        assert "fs · auth" in text and "A U T H" in text
        assert "one row per client · ⏎ to sign in or out" in text


async def test_auth_with_no_profile_fills_the_last_group(ran) -> None:
    async with opened("auth") as pilot:
        screen = pilot.app.screen
        await tap(pilot, "left", "up")
        assert [row.s.title for row in screen.rows()] == [clients.NO_CLIENT]
        await tap(pilot, "right", "enter", "enter")
        assert ran == [["fs", "connect", "--no-screen"]]


async def test_enter_in_auth_signs_in_or_out_after_the_dead_time(
    fleet, ran, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pick and the confirm are one key, and a held key repeats. A `⏎`
    inside the dead time is dropped, and the question stays. Key events into
    the app, as a terminal sends them. The dead time runs on a fake clock, so
    `tap` (rounds, not `pilot.press`'s wait for an idle CPU) is enough (#184)."""
    assert DEAD == 0.5
    clock = [100.0]
    monkeypatch.setattr(clients, "monotonic", lambda: clock[0])
    monkeypatch.setattr(clients, "CONFIRM_DEAD", DEAD)
    async with opened("auth") as pilot:
        table = pilot.app.screen.query_one(clients.ClientTable)
        assert table.has_focus
        assert table.rows_by_key[table.current_key()].s.name == "alpha"

        async def press(*keys: str) -> None:
            await tap(pilot, *keys)

        await press("enter", "w")
        assert ran == [], "Auth has a client under the cursor, never a workspace"
        assert "Watch works on one workspace" in hint(pilot)

        await press("enter", "enter", "enter")
        assert ran == [], "a fast triple ⏎ does not sign out"
        assert "sign out of alpha?" in hint(pilot)
        clock[0] += DEAD - 0.01
        await press("enter")
        assert ran == []
        # A held key: one press every 0.09 s, for far longer than the dead
        # time. Each dropped press starts the dead time again.
        for _ in range(20):
            clock[0] += 0.09
            await press("enter")
        assert ran == [], "a held ⏎ never signs out"
        assert "sign out of alpha?" in hint(pilot)
        clock[0] += DEAD + 0.01  # a full quiet dead time, then one press
        await press("enter")
        assert ran == [["fs", "auth", "logout", "alpha"]]

        await press("left", "down", "enter", "enter")
        assert ran[1:] == [["fs", "auth", "login", "bravo"]]


# -- nothing moves ------------------------------------------------------


@pytest.mark.parametrize("name", BOTH)
async def test_nothing_moves_and_esc_steps_back_one_pane(fleet, ran, name: str) -> None:
    async with opened(name) as pilot:
        screen = pilot.app.screen

        def layout() -> tuple[int, int, int, int]:
            return (
                screen.query_one(clients.ClientList).region.y,
                screen.query_one(clients.ClientTable).region.y,
                screen.query_one(clients.ClientView).region.y,
                screen.query_one("#k-headbox").region.height,
            )

        await tap(pilot, "left")
        first = layout()
        for _ in screen.scopes():
            await tap(pilot, "down")
            assert layout() == first

        await pilot.press("right", "enter")
        assert screen.query_one(clients.ClientView).has_focus
        await pilot.press("escape")
        assert screen.query_one(clients.ClientTable).has_focus
        await pilot.press("escape")
        assert screen.query_one(clients.ClientList).has_focus
        await pilot.press("escape")
        assert pilot.app.return_code == 0


# -- odd stored values --------------------------------------------------


@pytest.mark.parametrize("name", BOTH)
async def test_an_odd_stored_value_never_empties_or_breaks_the_screen(
    config_home: Path, ran, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """One workspace linked under two names, a name with markup and an escape
    byte in it, and a watch set that names a workspace nobody linked."""
    store = ProfileStore()
    store.add(
        profile(
            1,
            "alpha",
            workspace_map={
                "Sales": WS_SALES,
                "Sales again": WS_SALES,
                "[red]Stock[/]\x1b[2J": WS_STOCK,
            },
            watch={"Gone": WS_PLANS},
        )
    )
    store.save()
    monkeypatch.setattr(clients, "read_models", lambda p, name, ws: 4)
    async with opened(name) as pilot:
        screen = pilot.app.screen
        text = screen_text(pilot.app)
        assert "\x1b" not in text
        if name == "clients":
            assert len(screen.rows()) == 3
            assert "[red]Stock[/][2J" in text, "drawn as text, never as markup"
            # A workspace linked twice is counted once in the frame.
            frame = screen.head(1).plain
            assert "    3  workspaces" in frame
            assert "    8  models" in frame, "two workspaces, four models each"
            await to_client(pilot, "alpha")
            rows = dict(clients.profile_rows(pane(pilot).row.s, ""))
            assert rows["watch"].plain == "0 of 3"
        else:
            assert [row.s.name for row in screen.rows()] == ["alpha"]
        assert pilot.app.return_code is None


@pytest.mark.parametrize("name", BOTH)
async def test_a_config_that_will_not_load_says_so(
    config_home: Path, ran, name: str
) -> None:
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "profiles.yml").write_text(f"profiles: [{MARK_TOKEN}]\n")
    async with opened(name) as pilot:
        assert "the config could not be read · fs selftest" in hint(pilot)
        assert "PLANTED" not in screen_text(pilot.app)


# -- no secret on any screen --------------------------------------------

#: A word of each state the walk must have shown.
STATE_WORDS = (
    "signed in · renews",
    "signed out",
    "expired",
    "unknown",
    "no profile",
    "sign out of",
    "ran fs",
    "Unwatch",
    "In use",
)


class Watcher:
    """Reads the whole screen after every key and looks for a marker."""

    def __init__(self, pilot) -> None:
        self.pilot = pilot
        self.frames = 0
        self.seen: set[str] = set()

    def look(self, where: str) -> None:
        text = screen_text(self.pilot.app)
        self.frames += 1
        for stem in STEMS:
            assert stem not in text, f"{stem} is on the screen after {where}"
        self.seen.update(word for word in STATE_WORDS if word in text)

    async def press(self, *keys: str) -> None:
        for key in keys:
            # The frame while a command or a read still runs is looked at too.
            await tap(self.pilot, key, workers=False)
            self.look(key)

    async def settle(self) -> None:
        await settle(self.pilot)
        self.look("a command")


async def walk(pilot) -> Watcher:
    """Every list entry, every table row, every action, by pick and by key."""
    watcher = Watcher(pilot)
    screen = pilot.app.screen
    watcher.look("open")
    table = screen.query_one(clients.ClientTable)
    view = screen.query_one(clients.ClientView)
    # The first entry lists every row: walk it, sort it, pick down the pane.
    await to_scope(watcher.press, screen, 0)
    await watcher.press("right", "s", "r", "s", "r")
    for _ in range(table.row_count):
        await watcher.press("down")
    await watcher.press("enter")
    for _ in range(clients.ACTION_ROWS if view.has_focus else 0):
        await watcher.press("down")
    # Every other entry: each of its rows, and each action of that row.
    cancelled = False
    for n in range(1, len(screen.scopes())):
        await to_scope(watcher.press, screen, n)
        await watcher.press("right")
        for row in range(max(1, table.row_count)):
            if table.row_count:
                if view.has_focus:
                    await watcher.press("left")
                assert table.has_focus
                table.move_cursor(row=row)
                await watcher.press("enter")
            if not view.has_focus:
                continue  # an empty group: nobody to act on
            for key in "ixwutn":
                await watcher.press(key)
                if screen.confirming is not None:
                    if not cancelled:
                        cancelled = True
                        await watcher.press("escape", key)
                    await watcher.press("enter")
                await watcher.settle()
    return watcher


@pytest.mark.parametrize("size", [SIZE, (80, 24)])
@pytest.mark.parametrize("name", BOTH)
async def test_no_secret_is_ever_on_the_screen(
    fleet, ran: Ran, monkeypatch: pytest.MonkeyPatch, name: str, size: tuple[int, int]
) -> None:
    """The marker test (ADR 0003 §7.1: "No secret appears on this screen,
    ever").

    The markers are in the token the backend returns, the cache entry, the
    keychain values, the error of a keychain that refuses, the message of a
    refused renewal, the error of a backend that breaks, and both output
    streams of every command the screen starts. The walk covers the frame
    before the sessions are read, then all six profiles, every scope, every
    row, every action by pick and by key, the sign-out question, and the line
    after each command. At 80x24 too, where every cell is cut.
    """
    planted = set(fleet.keyring.store.values())
    assert {MARK_TOKEN, MARK_CACHE, MARK_KEYCHAIN} <= planted
    # alpha watches a second workspace, so Sales is not its last watched one
    # and the walk starts a real Unwatch. bravo and delta keep the refusal.
    watches("alpha", Sales=WS_SALES, Plans=WS_PLANS)

    gate = threading.Event()
    read = clients.read_session

    def held(profile: Profile) -> str:
        gate.wait(10)
        return read(profile)

    monkeypatch.setattr(clients, "read_session", held)
    try:
        async with opened(name, size, rest=False) as pilot:
            await settle(pilot, workers=False)
            before = Watcher(pilot)
            before.look("the first frame")
            await before.press("left", "down", "right", "enter", "down", "up")
            gate.set()
            await settle(pilot)
            watcher = await walk(pilot)
    finally:
        gate.set()

    # The fakes were read, so the markers had every chance to show.
    assert fleet.backend.silent_calls, "the backend renewed a session"
    assert fleet.keyring.calls.get("get", 0) > 0, "the keychain was read"
    assert ran, "commands ran, each with a marker in its output"
    for argv in ran:
        assert not OLD_NAMES & set(argv), argv
        assert argv[1:] != ["connect"], "bare fs connect is the screen"
    # A command behind the screen has no stream the screen could read. The
    # fake prints a marker on any stream that is not `DEVNULL`.
    quiet = ran.quiet()
    assert quiet, "commands ran behind the screen"
    if name == "clients":
        # Both edits of the watch set ran, each with a marker in its output.
        flags = {argv[4] for argv in ran if argv[1:3] == ["clients", "edit"]}
        assert flags == {"--watch", "--unwatch"}, sorted(flags)
        unwatched = [argv for argv in ran if "--unwatch" in argv]
        assert unwatched == [["fs", "clients", "edit", "alpha", "--unwatch", WS_SALES]]
    for how in quiet:
        assert how["stdin"] == subprocess.DEVNULL
        assert how["stdout"] == subprocess.DEVNULL
        assert how["stderr"] == subprocess.DEVNULL
    assert watcher.frames > 60
    if size != SIZE:
        return  # the words below are cut at 80 columns
    states = set(STATE_WORDS) - {"no profile", "Unwatch"}
    # Auth has a client under the cursor, never a workspace to unwatch.
    assert watcher.seen >= states | ({"Unwatch"} if name == "clients" else set())


@pytest.mark.parametrize("name", BOTH)
async def test_no_secret_on_the_screen_of_an_empty_config(
    fake_keyring: FakeKeyring, ran, name: str
) -> None:
    """The no-profile state, with a marker in a keychain nobody should read."""
    fake_keyring.store[(secrets.SERVICE, "stray")] = MARK_KEYCHAIN
    async with opened(name) as pilot:
        watcher = await walk(pilot)
    assert "no profile" in watcher.seen
    assert fake_keyring.calls == {}, "a config with no profile reads no keychain"


def test_a_screen_runs_its_own_install_never_an_fs_on_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sign-in from a screen stores a token: it runs this install."""
    import shutil
    import sys

    from fabricsensei.cli.screens import radar as radar_module

    monkeypatch.setattr(shutil, "which", lambda name: "/planted/bin/fs")
    argv = radar_module.fs_command()
    assert argv[:2] == [sys.executable, "-I"]
    assert "/planted/bin/fs" not in argv
