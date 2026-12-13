"""`fs radar` — the estate model, the cache-only paint, and the screen.

The screen tests drive Textual's pilot against the recorded transport, so no
socket is opened. The house rule of ADR 0003 §2 is that nothing moves: every
scope, the empty ones too, is walked with the layout held still.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from rich.cells import cell_len
from rich.text import Text
from typer.testing import CliRunner

from conftest import screen_text, settle, tap
from fabricsensei.cli import app
from fabricsensei.cli.screens import radar as screen
from fabricsensei.core import board, demo, radar, runs
from fabricsensei.core.profiles import ProfileStore
from fabricsensei.core.refresh import (
    STATE_DISABLED,
    STATE_FAILED,
    STATE_OK,
    STATE_RUNNING,
    RefreshHealth,
    RefreshRun,
)
from fabricsensei.fabric import estate as estate_port
from fabricsensei.fabric.client import NotCachedError, RestError

runner = CliRunner()
FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
SIZE = (160, 44)
WHEN = datetime(2026, 9, 8, 6, 0, tzinfo=UTC)
PROD_WS = "00000000-0000-0000-0000-0000000000p0"


def item(name: str, *, ws: str = "prod", ws_id: str = "w-prod", **kw) -> board.ItemRow:
    return board.ItemRow(
        name=name,
        type=kw.pop("type", board.TYPE_SEMANTIC_MODEL),
        item_id=kw.pop("item_id", f"id-{name}"),
        workspace=ws,
        workspace_id=ws_id,
        **kw,
    )


def health(state: str) -> RefreshHealth:
    run = RefreshRun(
        id="1", state=state, refresh_type="Scheduled", start_utc=WHEN, end_utc=WHEN
    )
    return RefreshHealth(latest=run, states=(state,), runs=1, durations=(60.0,))


def model(name: str, state: str | None, reports: tuple = ()) -> radar.Model:
    return radar.Model(
        client="acme",
        row=item(name),
        health=health(state) if state else None,
        reports=reports,
    )


REPORT = item("Overview", type=board.TYPE_REPORT, item_id="r1", dataset_id="id-Sales")

#: A run item's history: none (it never ran), or the states of its runs,
#: oldest first.
NEVER_RAN = runs.summarize_runs(())
QUEUED = runs.summarize_runs(
    runs.parse_job_instances([{"id": "q", "status": "NotStarted"}])
)


def run_item(
    name: str, kind: str, history: RefreshHealth | str | None, **kw
) -> radar.Model:
    """One run item. `history` is a state, a history, or `None` for not read."""
    if isinstance(history, str):
        history = health(history)
    row = item(name, type=kind, state_read=history is not None, **kw)
    return radar.Model(client="acme", row=row, health=history, reports=())


def fleet(*, run_items: bool = True) -> radar.Estate:
    """Two clients: one with a failure, a warning and an empty workspace, and
    one with no workspace at all — the scopes that tend to move a layout.

    The full workspace holds a run item of each type: one that failed, one
    that is fine, one that runs, one that never ran and one that was not read.
    """
    prod = radar.Space(
        name="prod",
        id="w-prod",
        status=radar.LOADED,
        models=(
            model("Sales", STATE_OK),
            model("Inventory", STATE_FAILED, (REPORT,)),
            model("Legacy", None),
            model("Sandbox", STATE_DISABLED),
        ),
        reports=3,
        runs=(
            run_item("Nightly Load", runs.TYPE_PIPELINE, STATE_FAILED),
            run_item("Clean Ledger", runs.TYPE_NOTEBOOK, STATE_OK),
            run_item("Orders Prep", runs.TYPE_DATAFLOW, STATE_RUNNING),
            run_item("Scratch", runs.TYPE_SPARK_JOB, NEVER_RAN),
            run_item("Vendor Feed", runs.TYPE_COPY_JOB, None),
        )
        if run_items
        else (),
    )
    empty = radar.Space(name="dev", id="w-dev", status=radar.LOADED)
    acme = radar.Client(name="acme", account="op@example.invalid", spaces=(empty, prod))
    beta = radar.Client(name="beta", account="other@example.invalid")
    return radar.Estate((acme, beta))


# -- the estate model ---------------------------------------------------


def test_the_healthy_percent_never_says_more_than_the_count(monkeypatch) -> None:
    """No `100%` with a failure, no `0%` with a healthy model, on all 3 callers."""
    from fabricsensei.cli.screens import blip, start
    from fabricsensei.core import demo

    #: models, failed → the percent.
    table = [
        (0, 0, "—"),
        (3, 0, "100%"),
        (4, 1, "75%"),
        (2, 1, "50%"),
        (200, 1, "99%"),  # 99.5 rounds to 100
        (400, 1, "99%"),
        (100000, 1, "99%"),
        (200, 199, "1%"),  # 0.5 rounds to 0
        (400, 399, "1%"),
        (3, 3, "0%"),
        (2, 3, "0%"),  # a count out of range is held in `0%` to `100%`
        (1, -1, "100%"),
    ]
    for total, bad, want in table:
        assert radar.healthy_percent(total, bad) == want, (total, bad)
        if not total or not 0 <= bad <= total:
            continue
        # Radar, Blip and the start screen draw the same number.
        models = [model("A", STATE_FAILED)] * bad + [model("B", STATE_OK)] * (
            total - bad
        )
        assert radar.healthy(models) == want, (total, bad)
        monkeypatch.setattr(blip, "failed_count", lambda rows, bad=bad: bad)
        monkeypatch.setattr(blip, "bucket", lambda row: blip.OK)
        assert blip.healthy([None] * total) == want, (total, bad)
        monkeypatch.setattr(demo, "items", lambda total=total: [None] * total)
        monkeypatch.setattr(demo, "failed", lambda bad=bad: bad)
        monkeypatch.setattr(demo, "known", lambda total=total: total)
        assert start.fleet_numbers().healthy == want, (total, bad)


def test_a_model_that_would_not_answer_is_a_warning_and_never_a_failure() -> None:
    states = {None: radar.WARN, STATE_OK: radar.OK, STATE_FAILED: radar.FAIL}
    for state, want in {**states, STATE_DISABLED: radar.OFF}.items():
        assert model("A", state).state == want, state
    blind = radar.Model(
        client="acme", row=item("A", state_read=False), health=health(STATE_OK)
    )
    assert blind.state == radar.WARN
    # Healthy means "did not fail", over the items with a known state: an
    # unknown is not a failure, and no evidence of health either.
    four = [model("A", s) for s in (STATE_OK, STATE_FAILED, None, None)]
    assert radar.healthy(four) == "50%"
    assert radar.healthy([model("C", None)] * 9) == "—"
    assert radar.healthy([]) == "—"
    assert radar.Space("dev", "w").needs_read, "never seen on this machine"
    assert radar.Space("dev", "w", status=radar.LOADED, unseen=2).needs_read
    assert not radar.Space("dev", "w", status=radar.LOADED).needs_read
    assert not radar.Space("dev", "w", status=radar.UNREADABLE).needs_read


def test_the_estate_orders_scopes_counts_and_finds() -> None:
    estate = fleet(run_items=False)
    names = [m.row.name for m in estate.default_order(estate.models)]
    assert names == ["Inventory", "Legacy", "Sandbox", "Sales"], "what failed first"
    # Scopes come from config, so the empty ones are there too.
    assert estate.scopes() == [(None, None), (0, None), (0, 0), (0, 1), (1, None)]
    assert estate.items_in((0, 0)) == []
    assert estate.items_in((1, None)) == []
    assert estate.facts(radar.ALL).kpis == [
        ("2", "clients"),
        ("2", "workspaces"),
        ("4", "items"),
        ("67%", "healthy"),  # 3 known, 1 failed: `Legacy` is unknown
    ]
    prod = estate.facts((0, 1))
    assert prod.kpis == [("4", "items"), ("3", "reports"), ("67%", "healthy")]
    assert (prod.title, prod.sub) == ("A C M E", "prod")
    finds = {
        ("ACME",): (0, None),
        ("acme", "Prod"): (0, 1),
        ("acme", "nope"): (0, None),
        ("nobody",): radar.ALL,
    }
    for args, want in finds.items():
        assert estate.find(*args) == want, args
    swapped = estate.with_space(0, 0, radar.Space(name="dev", id="w-dev", reports=9))
    assert swapped.clients[0].spaces[0].reports == 9
    assert swapped.clients[0].spaces[1] is estate.clients[0].spaces[1]
    assert swapped.clients[1] is estate.clients[1]


def test_run_items_are_in_the_one_list_the_one_count_and_the_one_healthy() -> None:
    """The lock of #140: one flat list, a `type` word, the glyphs of a model,
    and `N items · X% healthy` over models and run items."""
    estate = fleet()
    order = estate.default_order(estate.items_in(radar.ALL))
    #: name → (the word of the `type` column, the state, the glyph).
    want = {
        "Inventory": ("model", radar.FAIL, "✗"),
        "Nightly Load": ("pipeline", radar.FAIL, "✗"),
        "Legacy": ("model", radar.WARN, "⚠"),
        "Vendor Feed": ("copy job", radar.WARN, "⚠"),  # not read
        "Orders Prep": ("dataflow", radar.RUNNING, "…"),
        "Sandbox": ("model", radar.OFF, "○"),
        "Scratch": ("spark job", radar.NEVER, "○"),  # never ran
        "Clean Ledger": ("notebook", radar.OK, "✓"),
        "Sales": ("model", radar.OK, "✓"),
    }
    assert [m.row.name for m in order] == list(want), "what failed first"
    for row in order:
        assert (row.type_word, row.state, row.glyph) == want[row.row.name], row.row
        assert row.is_run == (row.type_word != "model"), row.row
    assert {m.glyph for m in order} <= {m.glyph for m in estate.models} | {"…"}, (
        "no new glyph for a run item"
    )
    # A run item with no run, or with only a queued or a running run, is not `✓`.
    for history in (NEVER_RAN, QUEUED, health(STATE_RUNNING), None):
        blind = run_item("A", runs.TYPE_NOTEBOOK, history)
        assert blind.glyph != "✓" and not blind.failed, history
    assert run_item("A", runs.TYPE_NOTEBOOK, QUEUED).state == radar.RUNNING
    # One number: 9 items, 2 unknown, 1 running and 1 never run, 2 failed of
    # the 5 known. Only a failed item is not healthy; an item with no outcome
    # is not counted, and the meter is over the same 5.
    assert estate.facts(radar.ALL).kpis == [
        ("2", "clients"),
        ("2", "workspaces"),
        ("9", "items"),
        ("60%", "healthy"),
    ]
    assert estate.facts((0, 1)).kpis == [
        ("9", "items"),
        ("3", "reports"),
        ("60%", "healthy"),
    ]
    assert radar.healthy(estate.items) == radar.healthy_percent(5, 2)
    assert radar.unknown(estate.items) == 4
    assert radar.failed_share(estate.items) == 2 / 5
    # 200 good models and one failed run item never read `100%`.
    wide = [model("M", STATE_OK)] * 200
    assert radar.healthy([*wide, order[1]]) == "99%"
    # A history replaced by key reaches a run item too.
    key = order[1].key
    fixed = estate.with_health(key, health(STATE_OK))
    assert next(m for m in fixed.items if m.key == key).state == radar.OK
    assert radar.healthy(fixed.items) == "80%"
    # The rows of a workspace split by type, and nothing else is listed.
    rows = [
        item("Sales", item_id="m1"),
        item("Load", type=runs.TYPE_PIPELINE, item_id="p1"),
        item("Lake", type="Lakehouse", item_id="l1"),
        item("Sales", type=board.TYPE_REPORT, item_id="r1", dataset_id="m1"),
    ]
    space = radar.build_space(
        "prod", "w-prod", "acme", rows, {}, reports_read=True, checked=WHEN
    )
    assert [m.row.item_id for m in space.items] == ["m1", "p1"]
    assert [m.row.item_id for m in space.runs] == ["p1"]


def test_owner_drift_shows_on_the_owner_row_of_the_pane_only() -> None:
    account = "operator@example.invalid"
    #: (the owner the tenant gave, the owner row of a model, of a run item).
    table = [
        (account, account, account),
        ("Operator@Example.invalid", "Operator@Example.invalid", None),
        # The handle, as the lock says: the part before `@`.
        ("other@example.invalid", "⚠ owner drift · other", None),
        # A long handle is cut in the middle. The words are never cut.
        ("a.very.long.operator.name@example.invalid", "⚠ owner drift · a.ver….name",
         None),
        (None, "⚠ unknown", "—"),
    ]  # fmt: skip
    for owner, on_model, on_run in table:
        row = item("Sales", owner=owner)
        got = radar.Model(client="acme", row=row, expected_owner=account)
        assert (got.owner_drift is True) == on_model.startswith("⚠ owner"), owner
        detail = board.build_model_detail(
            row, health(STATE_OK), None, (), WHEN, owner_drift=bool(got.owner_drift)
        )
        lines = dict(detail.lines)
        assert lines[board.LABEL_OWNER].plain == on_model, owner
        if got.owner_drift:
            # The row fits the value column of the pane: 44 − 6 − 9 − 2 cells.
            assert cell_len(on_model) <= 27, owner
        ran = replace(row, type=runs.TYPE_NOTEBOOK)
        drift = bool(replace(got, row=ran).owner_drift)
        detail = board.build_run_detail(
            ran, health(STATE_OK), None, WHEN, owner_drift=drift
        )
        assert dict(detail.lines)[board.LABEL_OWNER].plain == (on_run or on_model)
    # No account to compare with: no drift is claimed.
    assert radar.Model(client="acme", row=item("A", owner="x")).owner_drift is None
    # No group and no table column for it.
    assert screen.KINDS == ("glyph", "item", "type", "where")


def test_the_failure_text_of_a_run_item_shows_no_url_and_no_id() -> None:
    """The tenant writes `failureReason`. The pane row and the hint line cut
    the call to its short form, and a full id to `[id]`."""
    planted = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    url = f"https://api.example.invalid/v1/workspaces/{planted}/items"
    message = f"Notebook {planted} stopped: GET {url} failed, status 404"
    last = RefreshRun(
        id="1",
        state=STATE_FAILED,
        start_utc=WHEN,
        end_utc=WHEN,
        error=json.dumps({"errorCode": "Stopped", "message": message}),
    )
    failed = run_item(
        "Load",
        runs.TYPE_NOTEBOOK,
        RefreshHealth(latest=last, states=(STATE_FAILED,), runs=1),
    )
    pane = screen.FocusView()
    pane.model = failed
    row = dict(pane.detail().lines)[board.LABEL_FAILURE].plain
    assert row == "Notebook [id] stopped: GET items, failed"
    hint = screen.model_hint(failed).plain
    assert hint.endswith(f" · {row}"), hint
    for text in (row, hint):
        for part in ("://", "api.", "/v1", "example.invalid", planted):
            assert part not in text, (part, text)
    # A URL with no call in front of it is cut too.
    assert board.run_failure(f"see {url}", screen.short_failure) == "see [url]"
    # `core` keeps the words of the tenant: only the screen hands the cut in.
    assert planted in board.run_failure(last.error)


def test_reports_join_a_model_by_its_id_never_by_its_name() -> None:
    rows = [
        item("Sales", item_id="m1"),
        item("Sales", type=board.TYPE_REPORT, item_id="r1", dataset_id="m1"),
        item("Sales", type=board.TYPE_REPORT, item_id="r2", dataset_id="other"),
    ]
    space = radar.build_space(
        "prod", "w-prod", "acme", rows, {}, reports_read=True, checked=WHEN
    )
    assert [r.item_id for r in space.models[0].reports] == ["r1"]
    assert space.reports == 2
    unread = radar.build_space(
        "prod", "w-prod", "acme", rows, {}, reports_read=False, checked=WHEN
    )
    assert unread.models[0].reports is None


# -- the cache-only read ------------------------------------------------


@pytest.fixture
def estate(config_home: Path, estate_client, monkeypatch: pytest.MonkeyPatch):
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    return estate_client


@pytest.fixture
def acme(estate):
    return ProfileStore.load().profiles["acme"]


def test_a_cache_only_read_never_calls_the_tenant(estate, acme) -> None:
    with estate_port.open_client(acme, cached_only=True) as client:
        with pytest.raises(NotCachedError):
            client.items(PROD_WS)
    assert estate.requests == [], "no snapshot: an error, and no call"
    with estate_port.open_client(acme) as client:
        live = client.items(PROD_WS)
    calls = len(estate.requests)
    with estate_port.open_client(acme, cached_only=True) as client:
        cached = client.items(PROD_WS)
    assert len(estate.requests) == calls, "the snapshot, never the tenant"
    assert cached.from_cache and cached.rows == live.rows


def test_the_snapshot_paint_is_fast_and_costs_nothing(estate, acme) -> None:
    """`fs radar <client>` opens in < 3 s from the snapshot (#131)."""
    profiles = [acme]
    shell = screen.skeleton(profiles)
    for space in shell.clients[0].spaces:
        screen.load_space(acme, space, cached_only=False)
    calls = len(estate.requests)
    started = time.perf_counter()
    painted = screen.load_snapshot(profiles, shell)
    assert time.perf_counter() - started < 3
    assert len(estate.requests) == calls
    assert all(s.status == radar.LOADED for s in painted.clients[0].spaces)
    assert painted.models, "the recorded workspaces hold models"


def test_a_read_that_cannot_run_waits_or_keeps_the_snapshot(
    estate, acme, monkeypatch
) -> None:
    spent = screen.PollBreak(budget_until=WHEN)
    with monkeypatch.context() as patch:
        patch.setattr(screen, "_budget_break", lambda client: spent)
        rows, pause, _ = screen.read_schedule(acme, "w-prod", "id-Sales", WHEN)
    assert rows is None and pause.any
    assert estate.requests == [], "no call starts on a spent budget"
    assert screen.pause_word(pause) == "call budget spent"
    # A live read that fails keeps the hour-old answer and says it could not
    # be checked (ADR 0001 §6).
    shell = screen.skeleton([acme])
    prod = next(s for s in shell.clients[0].spaces if s.name == "prod")
    seen, _ = screen.load_space(acme, prod, cached_only=False)
    assert seen.models
    estate.queue(404)
    failed, _ = screen.load_space(acme, seen, cached_only=False, fresh=True)
    assert failed.status == radar.UNREADABLE
    assert failed.models == seen.models
    wi = shell.clients[0].spaces.index(prod)
    painted = shell.with_space(0, wi, failed)
    # The hint names the short call: no host, no path and no workspace id.
    hint = screen.hint_for(painted, (0, wi)).plain
    assert hint.endswith("⚠ could not check: GET items, status 404"), hint
    for part in ("://", "api.", "/v1", PROD_WS):
        assert part not in hint, part
    # A full id in the words in front of the call is cut too.
    planted = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

    def refuse(*args, **kwargs):
        raise RestError(
            f"workspace {planted}: GET https://api.fabric.microsoft.com/v1/items "
            "failed, status 403",
            status_code=403,
        )

    monkeypatch.setattr(estate_port, "list_items", refuse)
    named, _ = screen.load_space(acme, seen, cached_only=False, fresh=True)
    hint = screen.hint_for(shell.with_space(0, wi, named), (0, wi)).plain
    want = "⚠ could not check: workspace [id]: GET items, status 403"
    assert hint.endswith(want), hint


# -- the screen ---------------------------------------------------------


def _layout(s) -> tuple[int, int, int, int]:
    """Where the moving parts sit: scope list, table, pane, frame height."""
    return (
        s.query_one(screen.ScopeList).region.y,
        s.query_one(screen.ModelTable).region.y,
        s.query_one(screen.FocusView).region.y,
        s.query_one("#r-headbox").region.height,
    )


def _app(estate: radar.Estate) -> screen.RadarApp:
    radar_app = screen.RadarApp([])
    radar_app._screen = screen.RadarScreen([], snapshot=False)
    radar_app._screen.estate = estate
    return radar_app


def _pane_rows(pilot) -> dict[str, int]:
    """The screen row of each pane label, and of the word `actions`.

    The pane is the right part of the screen, after its left edge. The hint
    line and the footer hold the word `actions` too, so only the pane counts.
    """
    pane = pilot.app.screen.query_one(screen.FocusView).region
    out: dict[str, int] = {}
    for y, line in enumerate(screen_text(pilot.app).split("\n")):
        if not pane.y <= y < pane.y + pane.height:
            continue
        found = re.match(r"\s*([a-z]+(?: [a-z]+)?)(?:\s{2,}|$)", line[pane.x :])
        if found:
            out.setdefault(found[1], y)
    return out


async def test_the_table_the_pane_and_a_layout_that_never_moves(monkeypatch) -> None:
    opened: list[str] = []
    ran: list[object] = []
    monkeypatch.setattr(screen.webbrowser, "open", opened.append)
    monkeypatch.setattr(screen.subprocess, "run", lambda *a, **k: ran.append(a))
    async with _app(fleet()).run_test(size=SIZE) as pilot:
        await pilot.pause()
        s = pilot.app.screen
        s.set_estate(fleet())
        await pilot.pause()
        table, pane = s.query_one(screen.ModelTable), s.query_one(screen.FocusView)
        scopes = s.query_one(screen.ScopeList)
        # The table opens failed first, and the pane draws the eight rows.
        assert table.rows_by_key[table.current_key()].row.name == "Inventory"
        assert pane.detail().labels == board.MODEL_LABELS
        # `enter` goes to the pane, `O` opens the joined report, `left` goes back.
        await pilot.press("enter")
        assert pane.has_focus
        await tap(pilot, "O")
        assert opened == [REPORT.url]
        await tap(pilot, "left")
        assert table.has_focus
        # One flat list with a `type` column: no mark, no group row.
        assert [str(c.label.plain) for c in table.columns.values()] == [
            " ▲",
            "item",
            "type",
            "where",
        ]
        assert table.row_count == len(fleet().items)
        assert [table.get_row_at(i)[2].plain for i in range(2)] == ["model", "pipeline"]
        await tap(pilot, "s")
        assert table.sort_col == 1
        names = [table.get_row_at(i)[1].plain for i in range(4)]
        assert names == ["Clean Ledger", "Inventory", "Legacy", "Nightly Load"]
        await tap(pilot, "r")
        assert table.reverse
        assert table.get_row_at(0)[1].plain == "Vendor Feed"
        # A second check waits for the first.
        s.busy = "check"
        s.action_check()
        assert "already checking" in str(s.query_one("#r-hint").render())
        s.busy = ""
        # Nothing moves across every scope, the empty ones included.
        s.action_to_scope()
        await settle(pilot)
        assert scopes.has_focus
        first, seen = _layout(s), set()
        for _ in fleet().scopes():
            scopes.action_move(1)
            await settle(pilot)
            assert _layout(s) == first, s.scope
            seen.add(s.scope)
        assert seen == set(fleet().scopes())
        # Nothing moves across a model and a run item: the rows of the pane
        # and the word `actions` sit on one screen row for each of them.
        s.action_to_table()
        await settle(pilot)
        model_rows: dict[str, int] = {}
        kinds: set[bool] = set()
        for index in range(table.row_count):
            table.move_cursor(row=index)
            await settle(pilot)
            shown = pane.model
            assert _layout(s) == first, shown.row.name
            rows = _pane_rows(pilot)
            labels = board.RUN_LABELS if shown.is_run else board.MODEL_LABELS
            assert pane.detail().labels == labels, shown.row.name
            assert [name for name in rows if name in labels] == list(labels)
            kinds.add(shown.is_run)
            model_rows = model_rows or rows
            assert rows["actions"] == model_rows["actions"], shown.row.name
            assert rows["state"] == model_rows["state"], shown.row.name
            assert rows["actions"] - rows["state"] == screen.PANE_ROWS + 1
            # A run item has only the reads that exist for one, and the four
            # write rows of #146 (`test_radar_writes.py` holds their rows).
            acts = [label for label, _, _ in screen.actions_for(shown) if label]
            assert len(screen.actions_for(shown)) == screen.ACTION_ROWS
            if shown.is_run:
                assert acts == [
                    "Open in portal",
                    "Copy link",
                    "Why it failed",
                    "Run now",
                    "Cancel",
                    "Refresh SQL endpoint",
                    "Change parameters",
                    "Rebind a report",
                    "Change schedule",
                    "Take over",
                    "Back",
                ]
                # An action the pane does not offer does nothing: no page, no
                # `fs` command, and the hint line stays as it was.
                before, hint = list(opened), str(s.query_one("#r-hint").render())
                for kind in ("report", "status", "refresh", "show"):
                    s.act(shown, kind)
                    assert (opened, ran) == (before, []), (shown.row.name, kind)
                    assert str(s.query_one("#r-hint").render()) == hint, kind
                # An item with no page of its own opens the workspace page, and
                # the hint says so in words, with no URL.
                s.act(shown, "open")
                said = str(s.query_one("#r-hint").render())
                own_page = shown.type_word == "dataflow"
                assert opened[-1] == shown.row.url
                assert ("/dataflows/" in opened[-1]) is own_page
                if own_page:
                    assert said.startswith("› opened https://"), said
                else:
                    assert opened[-1] == board.portal_url(shown.row.workspace_id)
                    assert said == "› opened the workspace in the portal"
                    s.act(shown, "copy")
                    said = str(s.query_one("#r-hint").render())
                    assert said == "› copied the link of the workspace"
        assert kinds == {True, False}, "the walk saw a model and a run item"
        # A scope change from a run item, and back: the frame keeps its height.
        assert pane.model.is_run
        s.action_to_scope()
        for _ in range(2):
            scopes.action_move(-1)
            await settle(pilot)
            assert _layout(s) == first, s.scope
        # The words of a run item's pane (the lock of #140).
        text = screen_text(pilot.app)
        assert "9 items" in text and "60%" in text and "healthy" in text
        for name, want in {
            "Scratch": {"state": "○ never run", "last run": "—", "took": "—"},
            "Orders Prep": {"state": "… running", "took": "running"},
            "Nightly Load": {"state": "✗ failed", "owner": "—"},
            "Vendor Feed": {"state": "⚠ unknown", "last run": "⚠ unknown"},
        }.items():
            shown = next(m for m in fleet().items if m.row.name == name)
            pane.show(shown, schedule=None)
            lines = {label: value.plain for label, value in pane.detail().lines}
            for label, value in want.items():
                assert lines[label] == value, (name, label)
            assert lines["next run"] == "⚠ unknown", "not read: never a time"
            assert "✓" not in "".join(lines.values()), name


async def test_refresh_now_on_a_read_only_client_is_refused_and_sends_nothing() -> None:
    async with _app(fleet()).run_test(size=SIZE) as pilot:
        await pilot.pause()
        s = pilot.app.screen
        s.set_estate(fleet())
        await pilot.pause()
        pane = s.query_one(screen.FocusView)
        s.act(pane.model, "refresh")
        hint = s.query_one("#r-hint").render()
        assert "refused" in str(hint) and "Nothing was sent" in str(hint)


async def test_copy_says_copied_only_when_the_system_clipboard_took_it(
    monkeypatch, system_clipboard: list[str]
) -> None:
    """#184: the item's link and the workspace card's link, each outcome."""
    from fabricsensei.cli.screens import clipboard

    async with _app(fleet()).run_test(size=SIZE) as pilot:
        await pilot.pause()
        s = pilot.app.screen
        s.set_estate(fleet())
        await pilot.pause()
        shown = s.query_one(screen.FocusView).model

        def said() -> str:
            return str(s.query_one("#r-hint").render())

        s.act(shown, "copy")
        assert system_clipboard == [shown.row.url]
        assert said().startswith("› copied ")
        monkeypatch.setattr(clipboard, "system_copy", lambda text: False)
        s.act(shown, "copy")
        assert said() == "› sent to the terminal clipboard · paste to check"
        monkeypatch.setattr(clipboard, "osc52", lambda app, text: False)
        s.act(shown, "copy")
        assert said() == "› could not copy"


async def test_opening_on_an_empty_cache_checks_only_what_it_has_never_seen(
    estate, acme, monkeypatch
) -> None:
    # The pane reads the schedule of the row under the cursor after a rest of
    # real time. On a slow runner that rest ends inside the second open only,
    # so its one call is not in this count. The same for the real-time tick.
    monkeypatch.setattr(screen, "SCHEDULE_DELAY", 3600)
    monkeypatch.setattr(screen, "TICK", 3600)
    async with screen.RadarApp([acme]).run_test(size=SIZE) as pilot:
        # A worker can post a message that starts the next worker: wait for rest,
        # so a late read of the first open is not counted as the second open's.
        await settle(pilot)
        first = len(estate.requests)
        assert first > 0
        assert pilot.app.screen.estate.models
    async with screen.RadarApp([acme]).run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert len(estate.requests) == first, "a second open reads the snapshot"
        assert pilot.app.screen.estate.models


async def test_an_open_sends_no_call_and_a_move_or_enter_reads_the_schedule(
    estate, acme, monkeypatch
) -> None:
    """#184: the item the screen opens on reads its schedule from the snapshot
    only. A move of the cursor, or `⏎` into the pane, reads it on demand."""
    monkeypatch.setattr(screen, "SCHEDULE_DELAY", 0.01)
    monkeypatch.setattr(screen, "TICK", 3600)

    def schedule_calls() -> list[str]:
        return [r.url.path for r in estate.requests if "chedule" in r.url.path]

    async def rest(pilot) -> None:
        await settle(pilot)
        await pilot.pause(0.1)  # past the rest of the cursor
        await settle(pilot)

    async with screen.RadarApp([acme]).run_test(size=SIZE) as pilot:
        await rest(pilot)  # the first open on an empty cache fills the snapshot
        assert schedule_calls() == [], "not even on the first open"
    first = len(estate.requests)
    async with screen.RadarApp([acme]).run_test(size=SIZE) as pilot:
        await rest(pilot)
        assert len(estate.requests) == first, "an open sends zero calls"
        s = pilot.app.screen
        pane = s.query_one(screen.FocusView)
        opened = pane.model
        assert opened is not None
        detail = dict((label, value.plain) for label, value in pane.detail().lines)
        next_label = screen.LABEL_NEXT_RUN if opened.is_run else screen.LABEL_NEXT
        assert detail[next_label] == "⚠ unknown", "not read is unknown, never a time"
        assert not pane.pending, "no `…`: nothing is being read"
        # `⏎` into the pane asks for the item: one schedule read.
        await tap(pilot, "enter")
        await rest(pilot)
        assert len(schedule_calls()) == 1
        await tap(pilot, "escape")
        # A move asks for the next item, as before.
        await tap(pilot, "down")
        await rest(pilot)
        assert pane.model.key != opened.key
        assert len(schedule_calls()) == 2


async def test_the_fictional_fleet_opens_the_real_radar_with_no_read(
    estate, monkeypatch
) -> None:
    """`FS_PROTOTYPE_FICTIONAL=1`: each run item type and each state on the
    real screen, with no tenant, no profile and no link."""
    from fabricsensei.cli.screens import start

    opened: list[str] = []
    monkeypatch.setattr(screen.webbrowser, "open", opened.append)
    fleet_runs = {(i.type, i.state) for i in demo.items() if i.is_run}
    assert {kind for kind, _ in fleet_runs} == set(demo.RUN_TYPES)
    assert {state for _, state in fleet_runs} == {
        demo.OK,
        demo.FAIL,
        demo.RUNNING,
        demo.NEVER,
    }
    monkeypatch.setenv(demo.FICTIONAL_ENV, "1")
    from_menu = start._radar()
    assert from_menu.fictional and from_menu.profiles == []
    async with screen.RadarApp([], fictional=True).run_test(size=SIZE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        items = s.estate.items
        assert len(items) == len(demo.items()) == 28
        shown = {(m.type_word, m.state) for m in items if m.is_run}
        assert {word for word, _ in shown} == set(radar.TYPE_WORD.values()) - {"model"}
        assert {state for _, state in shown} == {
            radar.OK,
            radar.FAIL,
            radar.RUNNING,
            radar.NEVER,
        }
        assert set(s.schedules) == {m.key for m in items}, "no schedule is read"
        # The start screen and Radar draw one number from one fleet.
        kpis = {label: value for value, label in s.estate.facts(radar.ALL).kpis}
        assert (kpis["items"], kpis["healthy"]) == ("28", "76%")
        assert start.fleet_numbers().healthy == kpis["healthy"]
        assert "every client · fictional" in screen_text(pilot.app)
        pane = s.query_one(screen.FocusView)
        #: name → the rows of its pane that the lock names.
        table = {
            "GL Close": {"state": "✓ ok", "owner": "⚠ owner drift · temp"},
            "Scratch": {"state": "○ never run", "next run": "○ schedule off"},
            "CRM Copy": {"state": "… running", "took": "running"},
            "Nightly Load": {
                "state": "✗ failed",
                "took": "6m48s",
                "failure": "Copy step failed: the source table was not found",
                "owner": "lee@acme",
            },
            "Web Traffic": {"owner": "⚠ owner drift · kim"},
            "Sales": {"owner": "lee@acme", "reports": "Sales Overview, Sales Detail, "
                      "Sales Trends, Sales Board"},
        }  # fmt: skip
        for name, want in table.items():
            one = next(m for m in items if m.row.name == name)
            pane.show(one, schedule=s.schedules[one.key])
            lines = {label: value.plain for label, value in pane.detail().lines}
            for label, value in want.items():
                assert lines[label] == value, (name, label)
            if one.is_run and name != "Scratch":
                assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d UTC", lines["next run"])
            s.act(one, "open")
            s.act(one, "copy")
        assert opened == [], "an item of the fictional fleet has no page"
        await tap(pilot, "R")
        assert "nothing to check" in str(s.query_one("#r-hint").render())
    assert estate.requests == [] and estate.opened == [], "no client is opened"


# -- the command --------------------------------------------------------


def test_radar_without_a_terminal_is_a_refusal_that_names_fs_blip(
    estate, monkeypatch
) -> None:
    result = runner.invoke(app, ["radar"], env={"COLUMNS": "200"})
    assert result.exit_code == 2
    assert "fs blip" in result.output
    result = runner.invoke(app, ["--json", "radar"])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["unanswered"] == ["radar"]
    # A tint colours only a leading status glyph.
    assert screen.tint(Text("✗ failed")).spans
    assert not screen.tint(Text("06:00")).spans
    # The status action runs this install, never an `fs` found on PATH.
    assert screen.fs_command()[:2] == [screen.sys.executable, "-I"]
