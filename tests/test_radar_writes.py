"""The v0.5 write actions of the Radar pane, as locked on #146 (2026-10-14).

The real screen on a fake tenant: the writes go through `cli/gate.run_write`
and the real send step, behind the `httpx.MockTransport` of `test_writes.py`.
Nothing here sends a request, and no wait sleeps.

A confirm holds its worker open on purpose while it waits for the typed words,
so the keys typed into it settle with `workers=False`.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import pytest
from rich.cells import cell_len
from rich.console import Console

from conftest import screen_text, settle, tap, until
from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli.screens import radar as screen
from fabricsensei.cli.screens import radar_writes as writes
from fabricsensei.core import board, gate, radar, runs
from fabricsensei.core.profiles import Profile, ProfileStore
from fabricsensei.core.refresh import (
    STATE_FAILED,
    STATE_OK,
    STATE_RUNNING,
    RefreshHealth,
    RefreshRun,
)
from fabricsensei.core.writes.refresh import RefreshModel
from test_gate import REAL_LOOKING
from test_writes import DEV_ID, MODEL_ID, PROD_ID, Tenant, make_profile

WHEN = datetime(2026, 10, 13, 2, 0, tzinfo=UTC)
HEIGHT = 44
#: One width for each shape of the width rule's tests (#274): narrow, medium,
#: wide.
WIDTHS = (80, 120, 160)

#: A failure the corpus knows, and one it does not: with a URL, a host and an
#: email that must never reach the screen.
CAPACITY = '{"error": {"code": "CapacityNotActive", "message": "paused"}}'
SECRET_URL = "https://vault.example.invalid/x?sig=aaaa"
UNKNOWN = f'{{"message": "odd failure at {SECRET_URL} for lee@example.invalid"}}'


def health(state: str, error: str = "", before: tuple[str, ...] = ()) -> RefreshHealth:
    run = RefreshRun(
        id="1", state=state, refresh_type="Scheduled", start_utc=WHEN, end_utc=WHEN,
        error=error,
    )  # fmt: skip
    return RefreshHealth(latest=run, states=(*before, state), runs=1 + len(before))


def item(
    name: str, ws: str, ws_id: str, kind: str = board.TYPE_SEMANTIC_MODEL, **kw: Any
) -> radar.Model:
    row = board.ItemRow(
        name=name,
        type=kind,
        item_id=kw.pop("item_id", MODEL_ID),
        workspace=ws,
        workspace_id=ws_id,
    )
    return radar.Model(client="acme", row=row, reports=(), **kw)


def fleet(read_only: bool = False) -> radar.Estate:
    """`dev` (stage dev) and `prod` (unmarked, so prod): a model that is fine,
    a failed model, a running run item and a failed run item."""
    report = board.ItemRow(
        name="Board", type=board.TYPE_REPORT, item_id="r1", workspace="prod",
        workspace_id=PROD_ID, dataset_id=MODEL_ID,
    )  # fmt: skip
    dev = radar.Space(
        name="dev",
        id=DEV_ID,
        status=radar.LOADED,
        models=(item("Sales", "dev", DEV_ID, health=health(STATE_OK)),),
        runs=(
            item("Nightly Load", "dev", DEV_ID, runs.TYPE_NOTEBOOK,
                 item_id="n1", health=health(STATE_RUNNING)),
        ),
    )  # fmt: skip
    prod = radar.Space(
        name="prod",
        id=PROD_ID,
        status=radar.LOADED,
        models=(
            radar.Model(
                client="acme",
                row=item("Forecast", "prod", PROD_ID).row,
                health=health(STATE_OK),
                reports=(report,),
            ),
            item("Inventory", "prod", PROD_ID, item_id="m2",
                 health=health(STATE_FAILED, CAPACITY, (STATE_OK, STATE_FAILED))),
        ),
        runs=(
            item("Copy Orders", "prod", PROD_ID, runs.TYPE_PIPELINE, item_id="p1",
                 health=health(STATE_FAILED, UNKNOWN)),
        ),
    )  # fmt: skip
    client = radar.Client(
        name="acme", account="op@example.invalid", read_only=read_only,
        spaces=(dev, prod),
    )  # fmt: skip
    return radar.Estate((client,))


def app(profile: Profile, estate: radar.Estate) -> screen.RadarApp:
    """The real Radar on a ready estate: no snapshot, no schedule read."""
    radar_app = screen.RadarApp([profile])
    s = screen.RadarScreen([profile], snapshot=False)
    s.estate = estate
    s.schedules = {m.key: None for m in estate.items}
    radar_app._screen = s
    return radar_app


class Bench:
    def __init__(self) -> None:
        self.tenant = Tenant()


@pytest.fixture
def bench(config_home: Any, monkeypatch: pytest.MonkeyPatch) -> Bench:
    config_home.mkdir(parents=True, exist_ok=True)
    store = ProfileStore()
    store.profiles["acme"] = make_profile()
    store.save()
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    made = Bench()
    monkeypatch.setattr(cli_gate, "open_session", lambda p: made.tenant.session(p))
    return made


async def go_to(pilot: Any, name: str) -> radar.Model:
    """The cursor on the item `name`, the pane focused on its first action."""
    s = pilot.app.screen
    table = s.query_one(screen.ModelTable)
    key = next(k for k, m in table.rows_by_key.items() if m.row.name == name)
    table.focus()
    table.move_cursor(row=table.get_row_index(key))
    await settle(pilot)
    s.action_to_pane()
    await settle(pilot)
    return table.rows_by_key[key]


def pane_lines(pilot: Any) -> list[str]:
    """Each screen row, cut to the pane's text."""
    region = pilot.app.screen.query_one(screen.FocusView).content_region
    lines = screen_text(pilot.app).split("\n")
    return [line[region.x : region.right] for line in lines]


def row_of(lines: list[str], start: str) -> int:
    return next(n for n, line in enumerate(lines) if line.strip().startswith(start))


def pick(pilot: Any, kind: str) -> None:
    pane = pilot.app.screen.query_one(screen.FocusView)
    rows = screen.actions_for(pane.model)
    pane.k = next(n for n, row in enumerate(rows) if row[2] == kind)


async def open_confirm(pilot: Any) -> writes.Confirm:
    """`⏎` on the picked write, then rest until its plan is in the pane. The
    worker stays open: it waits for the typed words."""
    s = pilot.app.screen
    await pilot.press("enter")
    await until(pilot, lambda: s.confirm is not None or not s.writing)
    assert s.confirm is not None, s.results
    return s.confirm


# -- the rows -----------------------------------------------------------------

#: item → the reason on each dim row, `None` on a row with something to do.
#: The last two rows are the v0.6 rows of #149, and `no SQL endpoint` became
#: `no endpoint` there, so it fits the pane.
IDLE_RUN, NO_SQL = "nothing running", "no endpoint"
PARAMS, REBIND = "Change parameters", "Rebind a report"
MODELS_ONLY, NO_REPORT = "models only", "no report"
ROWS = {
    "Inventory": {"Why it failed": None, "Refresh now": None,
                  "Cancel": IDLE_RUN, "Refresh SQL endpoint": NO_SQL,
                  PARAMS: None, REBIND: NO_REPORT},
    "Forecast": {"Why it failed": "no failure", "Refresh now": None,
                 "Cancel": IDLE_RUN, "Refresh SQL endpoint": NO_SQL,
                 PARAMS: None, REBIND: None},
    "Sales": {"Why it failed": "no failure", "Refresh now": None,
              "Cancel": IDLE_RUN, "Refresh SQL endpoint": NO_SQL,
              PARAMS: None, REBIND: NO_REPORT},
    "Nightly Load": {"Why it failed": "no failure", "Run now": None, "Cancel": None,
                     "Refresh SQL endpoint": NO_SQL,
                     PARAMS: MODELS_ONLY, REBIND: NO_REPORT},
    "Copy Orders": {"Why it failed": None, "Run now": None,
                    "Cancel": IDLE_RUN, "Refresh SQL endpoint": NO_SQL,
                    PARAMS: MODELS_ONLY, REBIND: NO_REPORT},
}  # fmt: skip


@pytest.mark.parametrize("width", [60, 80, 120, 140, 160])
async def test_the_four_write_rows_never_move_and_a_dim_row_says_why(
    bench: Bench, width: int
) -> None:
    """The same four rows, and the two rows of v0.6 (#149) under them, in the
    locked order, on one screen row for every item. A row with nothing to do
    is dim, says why, and cannot be picked. A label is never cut, and a
    command is whole or not drawn."""
    async with app(make_profile(), fleet()).run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        placed: set[tuple[int, ...]] = set()
        for name, want in ROWS.items():
            model = await go_to(pilot, name)
            lines = pane_lines(pilot)
            ys = tuple(row_of(lines, label) for label in want)
            placed.add(ys)
            assert list(ys) == sorted(ys) and ys[-1] - ys[0] == len(want) - 1, name
            for label, reason in want.items():
                line = lines[row_of(lines, label)]
                if reason is not None:
                    assert line.split(label, 1)[1].strip() == reason, (name, label)
            commands = {command for _, command, _ in screen.actions_for(model)}
            top = row_of(lines, "actions")
            for line in lines[top + 1 : top + 1 + screen.ACTION_ROWS]:
                tail = line.strip()
                assert "…" not in tail, (name, line)
                if "fs " in tail:
                    assert any(tail.endswith(c) for c in commands if c), (name, line)
            # Moving through the list lands on rows that can be picked only.
            pane = s.query_one(screen.FocusView)
            rows = screen.actions_for(model)
            # The hint line says the picked row's whole command.
            for _ in rows:
                pane.action_move(1)
                assert writes.pickable(rows[pane.k][2]), (name, pane.k)
                hint = str(s.query_one("#r-hint").render())
                assert rows[pane.k][1] in hint, (name, pane.k)
            # A dim row does nothing, called or not.
            for label, reason in want.items():
                kind = next(k for lb, _, k in rows if lb == label)
                assert (reason is None) == writes.pickable(kind), (name, label)
        assert len(placed) == 1, "the six rows sit on one screen row for every item"
    assert bench.tenant.reads == [] and bench.tenant.sent == []


async def test_why_it_failed_explains_the_newest_failure_and_shows_no_secret(
    bench: Bench,
) -> None:
    """A read, no gate. A known failure: title, cause, fix, the command and
    the last-5 pattern. An unknown one: the raw text, redacted, and where to
    add the class. `esc` goes back to the actions. The facts never move."""
    table = [
        ("Inventory", ["capacity paused", "cause", "fix", "fs blip acme/Inventory",
                       "2 of last 3 failed"]),
        ("Copy Orders", ["unknown error", "raw", "odd failure", "1 of last 1 failed"]),
    ]  # fmt: skip
    async with app(make_profile(), fleet()).run_test(size=(160, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for name, want in table:
            await go_to(pilot, name)
            before = pane_lines(pilot)
            owner = row_of(before, "owner")
            pick(pilot, writes.WHY)
            await tap(pilot, "enter")
            assert s.why_for is not None, name
            text = "\n".join(pane_lines(pilot))
            assert "why it failed" in text, name
            for word in want:
                assert word in text, (name, word)
            screen_all = screen_text(pilot.app)
            for secret in (SECRET_URL, "vault.example.invalid", "lee@example.invalid"):
                assert secret not in screen_all, (name, secret)
            assert pane_lines(pilot)[owner] == before[owner], name
            await tap(pilot, "escape")
            assert s.why_for is None and "Why it failed" in "\n".join(pane_lines(pilot))
    assert bench.tenant.reads == [] and bench.tenant.sent == []


#: (item, keys typed into the confirm, sent, what the open confirm says).
#: `⏎` alone, one key and `⏎`, the wrong case, the name with no `prod`, and a
#: key of a binding never send.
BAD = "does not match"
CONFIRMS = [
    ("Forecast", ["enter"], False, BAD),
    ("Forecast", ["p", "enter"], False, BAD),
    ("Forecast", ["P", "r", "o", "d", "enter"], False, BAD),
    ("Forecast", ["q", "s", "R", "enter"], False, BAD),
    ("Forecast", [*"prod", "enter"], False, "prod  matches"),
    ("Forecast", [*"prod", "enter", *"Prod", "enter"], False, BAD),
    ("Forecast", [*"prod", "enter", *"prod", "enter"], True, ""),
    ("Sales", [*"dev", "enter"], True, ""),
]


# 40 too: the typed-field lines are cut to the width of the pane on a phone.
@pytest.mark.parametrize("width", (40, *WIDTHS))
async def test_the_pane_never_sends_without_every_typed_field_matching(
    bench: Bench, width: int
) -> None:
    """The confirm takes the place of the actions, under the facts, with the
    plan above the fields. Field 2 asks for `prod` on a prod workspace only.
    Nothing reaches the tenant until every field matched on `⏎`; then the
    pane shows the result line with the journal row. At every width of the
    width rule (#274): the pane opens over the table, or the whole screen."""
    async with app(make_profile(), fleet()).run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for name, keys, sent, says in CONFIRMS:
            bench.tenant = Tenant()
            await go_to(pilot, name)
            before = pane_lines(pilot)
            owner = row_of(before, "owner")
            pick(pilot, writes.REFRESH)
            confirm = await open_confirm(pilot)
            text = "\n".join(pane_lines(pilot))
            prod = name == "Forecast"
            assert confirm.words == (("prod", "prod") if prod else ("dev",)), name
            assert f"plan · stage {'prod' if prod else 'dev'}" in text, name
            assert f"does   start a refresh of {name}" in text, name
            assert "  Completed · 2026-10-13 02:00 UTC" in text, name
            assert "→ a refresh starts" in text and "type the workspace name" in text
            assert ("type prod" in text) is prod, name
            assert "Refresh now" not in text, "the confirm takes the place of the list"
            assert pane_lines(pilot)[owner] == before[owner], "the facts stay"
            for key in keys:
                await pilot.press(key)
                await settle(pilot, workers=False)
                if not sent:
                    assert bench.tenant.sent == [], (name, keys)
            assert pilot.app.is_running, (name, keys)
            # No match: the confirm stays open, says so, and only `esc` leaves.
            assert (s.confirm is None) is sent, (name, keys)
            if not sent:
                assert says in "\n".join(pane_lines(pilot)), keys
                await pilot.press("escape")
            await settle(pilot)
            result = "\n".join(pane_lines(pilot))
            key = next(m.key for m in s.estate.items if m.row.name == name)
            assert s.results[key].plain in result, "the whole line fits the pane"
            if sent:
                group = {"Forecast": PROD_ID, "Sales": DEV_ID}[name]
                path = f"/v1.0/myorg/groups/{group}/datasets/{MODEL_ID}/refreshes"
                assert [(m, p) for m, p, _ in bench.tenant.sent] == [("POST", path)]
                assert "✓ done and verified · journal row" in result, (name, keys)
            else:
                assert bench.tenant.sent == [], (name, keys)
                assert "nothing was sent" in result, (name, keys)
            assert s.confirm is None and not s.writing, (name, keys)


@pytest.mark.parametrize("width", WIDTHS)
async def test_a_refused_tenant_or_a_read_only_client_gets_no_plan(
    bench: Bench, width: int
) -> None:
    """The write opt-in, then the profile flag, before any read, in the
    gate's order: no plan in the pane, no worker, no call to the tenant. A
    client with no profile says so in its own words."""
    allow = "writes are not allowed for this client"
    table = [
        # (profile, the estate's flag, words of the refusal)
        (make_profile(tenant_id=REAL_LOOKING), False, allow),
        (make_profile(writes_allowed_tenant=""), False, allow),
        (make_profile(tenant_id=REAL_LOOKING, read_only=True), True, allow),
        (make_profile(read_only=True), True, "is read-only"),
        (make_profile(read_only=True), False, "is read-only"),
        (make_profile(), True, "is read-only"),
        (make_profile(name="other"), False, "acme has no profile on this machine"),
    ]
    for profile, flag, words in table:
        async with app(profile, fleet(flag)).run_test(size=(width, HEIGHT)) as pilot:
            await settle(pilot)
            s = pilot.app.screen
            for name, kind in (("Sales", writes.REFRESH), ("Nightly Load", writes.RUN),
                               ("Nightly Load", writes.CANCEL)):  # fmt: skip
                await go_to(pilot, name)
                pick(pilot, kind)
                await tap(pilot, "enter")
                text = "\n".join(pane_lines(pilot))
                assert s.confirm is None and not s.writing, (words, name, kind)
                assert "plan ·" not in text and "does " not in text, (words, kind)
                assert words in text or words in str(s.query_one("#r-hint").render())
        assert bench.tenant.reads == [] and bench.tenant.sent == [], words


# -- the gate's side of the pane ---------------------------------------------


def pane_confirm(words: Any) -> writes.PaneConfirm:
    """A pane confirm with no pane: it answers `words(plan)` at once."""
    return writes.PaneConfirm(
        show=lambda plan, answer: answer.put_nowait(words(plan)),
        forget=lambda answer: None,
        wait=1.0,
    )


def refresh_dev(profile: Profile | None = None) -> tuple[Any, gate.Target]:
    write = RefreshModel(dataset_id=MODEL_ID, model="Sales", scope="acme/Sales")
    return write, gate.Target(profile or make_profile(), "dev")


def test_run_write_takes_only_the_pane_confirm(bench: Bench) -> None:
    """A screen confirm of any other type, or the pane's with a plan hash or
    `--json`, is refused before the tenant is read: no caller makes up its
    own typed words (the Codex attack: `screen=lambda plan:
    gate.confirm_words(plan)`)."""
    typed = list[str]
    attacks: list[tuple[Any, dict[str, Any]]] = [
        (lambda plan: list(gate.confirm_words(plan)), {}),
        (lambda plan: typed(gate.confirm_words(plan)), {"say": print}),
        (pane_confirm(lambda plan: list(gate.confirm_words(plan))),
         {"plan_hash": "aaaaaaaaaaaaaaaa"}),
        (pane_confirm(lambda plan: list(gate.confirm_words(plan))),
         {"json_mode": True}),
    ]  # fmt: skip
    for screen_confirm, extra in attacks:
        said: list[str] = []
        write, target = refresh_dev()
        kwargs = {"json_mode": False, "say": said.append, **extra}
        code = cli_gate.run_write(write, target, screen=screen_confirm, **kwargs)
        assert code == 2, extra
        assert bench.tenant.reads == [] and bench.tenant.sent == [], extra
        if kwargs["say"] is said.append:
            assert said == [f"✗ {cli_gate.NOT_A_PANE}"], extra
    # The pane's own confirm, with the words typed, runs the whole gate.
    write, target = refresh_dev()
    confirm = pane_confirm(lambda plan: list(gate.confirm_words(plan)))
    code = cli_gate.run_write(write, target, json_mode=False, screen=confirm)
    assert code == 0 and len(bench.tenant.sent) == 1


def test_a_write_from_the_pane_prints_nothing(
    bench: Bench, capsys: pytest.CaptureFixture[str]
) -> None:
    """With `say=`, every line goes to the pane: nothing on stdout or stderr,
    whatever the end."""
    table = [
        # (profile, the words typed, the last line said)
        (make_profile(), lambda plan: list(gate.confirm_words(plan)),
         "✓ done and verified · journal row"),
        (make_profile(), lambda plan: None, f"✗ {cli_gate.LEFT}"),
        (make_profile(), lambda plan: ["Dev"], "✗ the confirm did not match"),
        (make_profile(tenant_id=REAL_LOOKING), lambda plan: None,
         "✗ acme: writes are not allowed for this client"),
    ]  # fmt: skip
    for profile, words, last in table:
        bench.tenant = Tenant()
        said: list[str] = []
        write, target = refresh_dev(profile)
        cli_gate.run_write(
            write, target, json_mode=False, screen=pane_confirm(words), say=said.append
        )
        assert said and said[-1].startswith(last), said
        assert capsys.readouterr() == ("", ""), last


@pytest.mark.parametrize("on", [False, True])
def test_a_command_starts_at_its_column_or_is_not_drawn(on: bool) -> None:
    """On every row the command column starts at `COMMAND_AT`. A pill that
    reaches into it (`Refresh SQL endpoint`, picked) draws no command."""
    table = [
        # (label, command, kind, width, drawn)
        ("Open in portal", "o", "open", 38, True),
        ("Refresh now", "fs refresh run a/b", writes.REFRESH, 38, False),
        ("Refresh now", "fs refresh run a/b", writes.REFRESH, 60, True),
        ("Cancel", writes.NOTHING_RUNNING, writes.IDLE, 38, True),
        (writes.LABEL_SQL, writes.NO_SQL_ENDPOINT, writes.IDLE, 38, True),
        (writes.LABEL_SQL, "fs sql-sync a/b", writes.SQL, 38, not on),
    ]
    for label, command, kind, width, drawn in table:
        line = writes.action_line(label, command, kind, on and kind != "", width)
        plain = line.plain
        assert label in plain, label
        assert (plain[writes.COMMAND_AT :] == command) is drawn, (label, plain)
        assert command not in plain[len(label) + 2 : writes.COMMAND_AT], label
        assert cell_len(plain.rstrip()) <= width, label


async def test_a_confirm_nobody_answers_times_out_and_sends_nothing(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After `CONFIRM_WAIT` the confirm closes, the pane says it timed out,
    and words typed after it go nowhere."""
    monkeypatch.setattr(screen, "CONFIRM_WAIT", 0.0)
    async with app(make_profile(), fleet()).run_test(size=(120, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        model = await go_to(pilot, "Sales")
        pick(pilot, writes.REFRESH)
        await pilot.press("enter")
        await settle(pilot)
        assert s.confirm is None and s._answer is None and not s.writing
        assert s.results[model.key].plain == f"✗ {writes.TIMED_OUT}"
        for key in "dev":
            await pilot.press(key)
        await settle(pilot)
        assert s.confirm is None and bench.tenant.sent == []


async def test_a_write_that_raises_frees_the_one_write_slot(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception in the worker ends the write with `✗ the write stopped:
    <type>`, and the next write can start."""
    real = cli_gate.run_write
    calls: list[int] = []

    def flaky(*args: Any, **kwargs: Any) -> int:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr(cli_gate, "run_write", flaky)
    async with app(make_profile(), fleet()).run_test(size=(120, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        model = await go_to(pilot, "Sales")
        pick(pilot, writes.REFRESH)
        await pilot.press("enter")
        await settle(pilot)
        assert s.results[model.key].plain == "✗ the write stopped: RuntimeError"
        assert not s.writing and bench.tenant.sent == []
        await open_confirm(pilot)
        await pilot.press("escape")
        await settle(pilot)
        assert len(calls) == 2


async def test_one_write_at_a_time_and_the_confirm_closes_on_a_move(
    bench: Bench,
) -> None:
    """While a confirm is open no second write starts. Moving to another item
    or another scope closes the confirm: nothing is sent."""
    async with app(make_profile(), fleet()).run_test(size=(120, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        table = s.query_one(screen.ModelTable)
        for move in ("item", "scope"):
            forecast = await go_to(pilot, "Forecast")
            pick(pilot, writes.REFRESH)
            await open_confirm(pilot)
            other = next(m for m in s.estate.items if m.row.name == "Sales")
            s.act(other, writes.REFRESH)
            assert screen.ONE_WRITE in str(s.query_one("#r-hint").render())
            assert len([w for w in pilot.app.workers if not w.is_finished]) == 1
            if move == "item":
                table.move_cursor(row=table.get_row_index(other.key))
            else:
                s.query_one(screen.ScopeList).action_move(1)
            await settle(pilot)
            assert s.confirm is None and not s.writing, move
            assert s.results[forecast.key].plain == f"✗ {cli_gate.LEFT}", move
            assert bench.tenant.sent == [], move
            s.action_to_scope()
            s.query_one(screen.ScopeList).s = 0
            s.scope_changed()
            await settle(pilot)


async def test_a_dim_row_never_holds_the_cursor(bench: Bench) -> None:
    """A row that goes dim under the cursor (the run ended) hands the cursor
    to the next row that can be picked."""
    async with app(make_profile(), fleet()).run_test(size=(120, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        model = await go_to(pilot, "Nightly Load")
        pick(pilot, writes.CANCEL)
        pane = s.query_one(screen.FocusView)
        ended = s.estate.with_health(model.key, health(STATE_OK))
        pane.show(next(m for m in ended.items if m.key == model.key))
        await settle(pilot)
        rows = screen.actions_for(pane.model)
        assert pane.model.state == radar.OK
        # The next row that can be picked: the first v0.7 row (#154).
        assert writes.pickable(rows[pane.k][2])
        assert rows[pane.k][0] == "Change schedule"


#: The smallest terminal that shows the whole pane: the confirm keeps to it.
#: Two rows more since v0.6 (#149), and two more since v0.7 (#154): the
#: action list grew by two each time.
SHORT = 32


def long_plan(changes: int) -> gate.Plan:
    """A plan of `changes` before → after rows on `prod`, made by hand: the
    pane draws it, nothing reads or sends it."""
    profile = make_profile()
    draft = gate.Draft(
        does="change many values",
        changes=tuple(gate.Change(f"value {n}", "a", "b") for n in range(changes)),
        requests=(gate.WriteRequest("POST", f"/workspaces/{PROD_ID}/x"),),
    )
    return gate.Plan("x.y", gate.Target(profile, "prod"), {}, draft, "d")


@pytest.mark.parametrize("width", [60, 80, 120])
async def test_on_a_short_terminal_the_plan_scrolls_and_the_fields_stay(
    bench: Bench, width: int
) -> None:
    """The confirm takes the rows of the block it replaces, not one more: a
    plan longer than its rows scrolls with `↑↓`, and the fields and the key
    line are never cut off. Short and narrow together too (#274): the footer
    wraps to more rows there."""
    bench.tenant = Tenant(capacity=False)  # a Pro warning: one more plan row
    async with app(make_profile(), fleet()).run_test(size=(width, SHORT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        await go_to(pilot, "Forecast")
        before = pane_lines(pilot)
        title = row_of(before, "actions")
        owner = row_of(before, "owner")
        assert row_of(before, "Back") < len(before) - 1, "the pane fits"
        pick(pilot, writes.REFRESH)
        await open_confirm(pilot)
        lines = pane_lines(pilot)
        assert lines[owner] == before[owner], "the facts stay"
        assert row_of(lines, "confirm") == title
        keys = row_of(lines, writes.CONFIRM_KEYS)
        assert keys == title + writes.BLOCK_ROWS, "the block keeps its rows"
        assert "type prod" in "\n".join(lines)
        await pilot.press("escape")
        await settle(pilot)
        assert s.confirm is None and bench.tenant.sent == []
    # A plan longer than its rows: the head line says so, `↓` shows the
    # rest, and the block keeps its rows with the fields at its foot.
    confirm = writes.Confirm("k", long_plan(4))
    rows = confirm_rows(confirm)
    assert len(rows) == writes.BLOCK_ROWS and "↑↓ more" in rows[0]
    assert "value 3" not in "\n".join(rows) and rows[-1] == writes.CONFIRM_KEYS
    for _ in range(20):
        confirm.key("down", None)
    rows = confirm_rows(confirm)
    assert "value 3" in "\n".join(rows) and rows[-1] == writes.CONFIRM_KEYS
    assert len(rows) == writes.BLOCK_ROWS


def confirm_rows(confirm: writes.Confirm) -> list[str]:
    """The confirm block as plain rows, at the pane's width."""
    console = Console(width=38, record=True, color_system=None)
    console.print(writes.confirm_view(confirm, 38))
    return console.export_text().rstrip("\n").split("\n")


async def test_an_open_confirm_survives_a_resize_and_a_lost_terminal_focus(
    bench: Bench,
) -> None:
    """The width rule moves no widget (#274): a confirm open on an item that
    is not the first row stays open, on that item, through wide → narrow →
    medium → wide. The terminal losing its focus (another tmux pane) and
    getting it back leaves the pane open with the keys. Then the typed words
    send, once."""
    from textual import events

    from fabricsensei.cli.screens import layout

    async with app(make_profile(), fleet()).run_test(size=(160, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        table = s.query_one(screen.ModelTable)
        model = await go_to(pilot, "Sales")
        assert table.get_row_index(model.key) > 0, "the control: not the first row"
        pick(pilot, writes.REFRESH)
        confirm = await open_confirm(pilot)
        pane = s.query_one(screen.FocusView)
        for width in (60, 120, 160, 80):
            await pilot.resize_terminal(width, HEIGHT)
            await settle(pilot, workers=False)
            assert s.confirm is confirm and pane.model is model, width
            assert pane.has_focus and pane.display, width
            assert s.has_class(layout.OPEN_CLASS), width
        for width in (80, 120):
            await pilot.resize_terminal(width, HEIGHT)
            await settle(pilot, workers=False)
            pilot.app.post_message(events.AppBlur())
            await settle(pilot, workers=False)
            assert s.has_class(layout.OPEN_CLASS), "a lost focus keeps the pane"
            pilot.app.post_message(events.AppFocus())
            await settle(pilot, workers=False)
            assert pane.has_focus and s.confirm is confirm, width
        assert bench.tenant.sent == []
        for key in [*"dev", "enter"]:
            await pilot.press(key)
            await settle(pilot, workers=False)
        await settle(pilot)
        assert s.confirm is None
        assert len(bench.tenant.sent) == 1, "the typed words send, once"
